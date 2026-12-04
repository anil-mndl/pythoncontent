"""Read-only, bounded Wikidata quick facts; never accesses site content or credentials."""

import calendar as calendar_module
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
import json
import re
import socket
import time
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field

from pythoncontent.content_schema import Fact


ENDPOINT = 'https://www.wikidata.org/w/api.php'
USER_AGENT = 'pythoncontent/0.1 (+https://github.com/anil-mndl/pythoncontent; Wikidata quick facts)'
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
ROOT_PROPS = 'labels|descriptions|claims|sitelinks'
GREGORIAN = 'Q1985727'
PROPERTY_MAP = {
    'birth_name': 'P1477', 'occupations': 'P106', 'birth_date': 'P569', 'gender': 'P21',
    'fathers_name': 'P22', 'mothers_name': 'P25', 'spouse': 'P26', 'children': 'P1971',
    'siblings': 'P3373', 'awards': 'P166', 'positions': 'P39', 'relatives': 'P1038',
    'citizenship': 'P27', 'birth_place': 'P19', 'language_spoken': 'P1412', 'employer': 'P108',
    'pseudonym': 'P742', 'hair_color': 'P1884', 'eye_color': 'P1340', 'blood_type': 'P1853',
    'imdb_id': 'P345', 'facebook_id': 'P2013', 'twitter_id': 'P2002', 'rotten_tomatoes': 'P1258',
    'google_news': 'P5337', 'reddit_username': 'P4265', 'internet_archive_id': 'P724',
    'instagram_id': 'P2003', 'image': 'P18', 'work_location': 'P937', 'residence': 'P551',
    'religion': 'P140', 'handedness': 'P552', 'notable_work': 'P800', 'owner_of': 'P1830',
    'height': 'P2048', 'education': 'P69', 'academic_degree': 'P512', 'ethnic_group': 'P172',
    'genre': 'P136', 'work_period_start': 'P2031', 'work_period_end': 'P2032',
    'medical_conditions': 'P1050', 'voice_type': 'P412', 'instruments': 'P1303', 'death_date': 'P570',
}
ARRAY_KEYS = {'occupations', 'siblings', 'awards', 'positions', 'relatives', 'citizenship',
              'language_spoken', 'employer', 'pseudonym', 'work_location', 'residence',
              'religion', 'notable_work', 'owner_of', 'education', 'academic_degree',
              'ethnic_group', 'genre', 'medical_conditions', 'voice_type', 'instruments'}
QUALIFIER_MAP = {'P580': 'start_date', 'P582': 'end_date', 'P585': 'point_in_time'}
FACT_LABELS = {'birth_date': 'Date of birth', 'death_date': 'Date of death',
               'children': 'Number of children', 'fathers_name': "Father's name",
               'mothers_name': "Mother's name", 'imdb_id': 'IMDb ID'}


class WikidataNotFound(Exception):
    pass


class WikidataTimeout(Exception):
    pass


class WikidataUnavailable(Exception):
    pass


class WikidataUpstreamError(Exception):
    pass


class ContextModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class TimeContext(ContextModel):
    raw: str
    precision: int
    calendar: str
    display: str | None = None
    before: int | None = None
    after: int | None = None
    timezone: int | None = None


class QuantityContext(ContextModel):
    amount: str
    unit: str
    unit_id: str | None = None
    unit_label: str | None = None
    lower_bound: str | None = None
    upper_bound: str | None = None


class QualifierContext(ContextModel):
    property_id: str
    snaktype: str
    display: str | None = None
    time: TimeContext | None = None


class ReferenceContext(ContextModel):
    urls: list[str] = Field(default_factory=list)
    stated_in: list[str] = Field(default_factory=list)


class StatementContext(ContextModel):
    key: str
    property_id: str
    statement_id: str | None = None
    rank: Literal['preferred', 'normal']
    snaktype: str
    display: str | None = None
    entity_id: str | None = None
    time: TimeContext | None = None
    quantity: QuantityContext | None = None
    qualifiers: dict[str, list[QualifierContext]] = Field(default_factory=dict)
    references: list[ReferenceContext] = Field(default_factory=list)


class WikidataResponse(ContextModel):
    qid: str
    requested_qid: str
    name: str
    description: str
    source_url: str
    fetched_at: str
    values: dict[str, str | int | list[str]]
    facts: list[Fact]
    statements: dict[str, list[StatementContext]]
    warnings: list[str]
    complete: bool


def normalize_qid(qid: str) -> str:
    if not isinstance(qid, str) or not re.fullmatch(r'[Qq][1-9][0-9]{0,14}', qid):
        raise ValueError('Expected a Wikidata Q-ID')
    return qid.upper()


def _entity_id(value):
    if isinstance(value, dict):
        candidate = value.get('id')
        if isinstance(candidate, str) and re.fullmatch(r'Q[1-9][0-9]{0,14}', candidate):
            return candidate
    return None


def _unit_id(unit):
    if isinstance(unit, str):
        match = re.fullmatch(r'https?://www\.wikidata\.org/entity/(Q[1-9][0-9]{0,14})', unit)
        return match.group(1) if match else None
    return None


def _safe_destination(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and parsed.hostname == 'www.wikidata.org'
                and parsed.port in (None, 443) and not parsed.username and not parsed.password)
    except ValueError:
        return False


class SafeWikidataRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _safe_destination(newurl):
            raise WikidataUpstreamError('Unsafe Wikidata redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _entities(payload):
    if not isinstance(payload, dict):
        raise WikidataUpstreamError('Invalid Wikidata payload')
    if 'error' in payload:
        error = payload['error']
        code = error.get('code', '') if isinstance(error, dict) else ''
        if code in {'maxlag', 'ratelimited', 'readonly', 'internal_api_error_DBConnectionError'}:
            raise WikidataUnavailable('Wikidata is temporarily unavailable')
        raise WikidataUpstreamError('Wikidata rejected the request')
    entities = payload.get('entities')
    if not isinstance(entities, dict) or any(not isinstance(v, dict) for v in entities.values()):
        raise WikidataUpstreamError('Invalid Wikidata entities')
    return entities


class WikidataClient:
    """Fixed-origin Action API client with no credential or arbitrary URL inputs."""

    def __init__(self, *, opener=None, clock=time.monotonic):
        self.opener = opener if opener is not None else build_opener(SafeWikidataRedirect())
        self.clock = clock

    def fetch_entities(self, qids, *, props, deadline=None):
        qids = [normalize_qid(qid) for qid in qids]
        if not 1 <= len(qids) <= 50 or props not in {ROOT_PROPS, 'labels'}:
            raise ValueError('Invalid Wikidata batch')
        deadline = self.clock() + 20 if deadline is None else deadline
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise WikidataTimeout('Wikidata lookup timed out')
        request = Request(ENDPOINT + '?' + urlencode({'action': 'wbgetentities', 'ids': '|'.join(qids),
            'props': props, 'languages': 'en', 'languagefallback': '1', 'maxlag': '5',
            'format': 'json', 'redirects': 'yes'}), headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
        call_deadline = min(deadline, self.clock() + 10)
        try:
            with self.opener.open(request, timeout=min(10, remaining)) as response:
                if not _safe_destination(response.geturl()):
                    raise WikidataUpstreamError('Unsafe Wikidata redirect')
                chunks, size = [], 0
                # HTTPResponse.read1 performs at most one raw read, allowing clock checks
                # between packets even when an upstream trickles data without a timeout.
                read_chunk = getattr(response, 'read1', response.read)
                while True:
                    read_remaining = call_deadline - self.clock()
                    if read_remaining <= 0:
                        raise WikidataTimeout('Wikidata lookup timed out')
                    # urllib exposes its HTTPResponse socket here. Shrink the socket's
                    # blocking timeout as well as checking the clock between reads.
                    raw = getattr(getattr(response, 'fp', None), 'raw', None)
                    sock = getattr(raw, '_sock', None)
                    if sock is not None:
                        sock.settimeout(read_remaining)
                    chunk = read_chunk(min(65536, MAX_RESPONSE_BYTES + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise WikidataUpstreamError('Wikidata response exceeded size limit')
                if self.clock() >= call_deadline:
                    raise WikidataTimeout('Wikidata lookup timed out')
                payload = json.loads(b''.join(chunks))
        except HTTPError as exc:
            if exc.code in {429, 500, 502, 503, 504}:
                raise WikidataUnavailable('Wikidata is temporarily unavailable') from exc
            raise WikidataUpstreamError('Invalid Wikidata HTTP response') from exc
        except (TimeoutError, socket.timeout) as exc:
            raise WikidataTimeout('Wikidata lookup timed out') from exc
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise WikidataTimeout('Wikidata lookup timed out') from exc
            raise WikidataUnavailable('Wikidata is temporarily unavailable') from exc
        except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
            raise WikidataUpstreamError('Invalid Wikidata JSON') from exc
        except HTTPException as exc:
            raise WikidataUpstreamError('Invalid Wikidata HTTP response') from exc
        except OSError as exc:
            raise WikidataUnavailable('Wikidata is temporarily unavailable') from exc
        _entities(payload)
        return payload


def _english_label(entity, field):
    labels = entity.get(field, {})
    if not isinstance(labels, dict):
        raise WikidataUpstreamError('Invalid Wikidata labels')
    # languagefallback=1 returns the multilingual label under "en", language="mul".
    label = labels.get('en', {})
    if not isinstance(label, dict):
        raise WikidataUpstreamError('Invalid Wikidata label')
    text = label.get('value')
    return text.strip() if isinstance(text, str) else ''


class WikidataService:
    def __init__(self, client=None, *, clock=time.monotonic):
        self.client = client if client is not None else WikidataClient(clock=clock)
        self.clock = clock

    def lookup(self, qid):
        requested = normalize_qid(qid)
        try:
            return self._lookup(requested)
        except (ValueError, TypeError, OverflowError) as exc:
            # Malformed upstream fields include Pydantic validation errors (ValueError).
            raise WikidataUpstreamError('Invalid Wikidata entity data') from exc

    def _lookup(self, requested):
        deadline = self.clock() + 20
        entities = _entities(self.client.fetch_entities([requested], props=ROOT_PROPS, deadline=deadline))
        root = entities.get(requested)
        if root is None and len(entities) == 1:
            root = next(iter(entities.values()))
        if root is None or 'missing' in root:
            raise WikidataNotFound('Wikidata entity not found')
        try:
            resolved = normalize_qid(root.get('id'))
        except ValueError as exc:
            raise WikidataUpstreamError('Invalid Wikidata entity ID') from exc
        warnings = []

        def warn(message):
            if message not in warnings:
                warnings.append(message)

        name, description = _english_label(root, 'labels'), _english_label(root, 'descriptions')
        if not name:
            warn(f'No English or fallback name available for {resolved}')
        claims = root.get('claims', {})
        if not isinstance(claims, dict):
            raise WikidataUpstreamError('Invalid Wikidata claims')
        selected, linked_ids, count = {}, {}, 0
        for key, prop in PROPERTY_MAP.items():
            rows = claims.get(prop, [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise WikidataUpstreamError('Invalid Wikidata statements')
            if any(row.get('rank', 'normal') not in {'preferred', 'normal', 'deprecated'} for row in rows):
                raise WikidataUpstreamError('Invalid Wikidata statement rank')
            preferred = any(row.get('rank') == 'preferred' for row in rows)
            rank = 'preferred' if preferred else 'normal'
            eligible = [row for row in rows if row.get('rank', 'normal') == rank]
            limit = min(50, 500 - count)
            if len(eligible) > limit:
                warn(f'{prop}: statements truncated by lookup limits')
            rows = eligible[:limit]
            count += len(rows)
            if rows:
                selected[key] = rows
            for row in rows:
                snak = row.get('mainsnak', {})
                if not isinstance(snak, dict):
                    raise WikidataUpstreamError('Invalid Wikidata snak')
                value = _snak_value(snak)
                entity_id = _entity_id(value)
                unit_id = _unit_id(value.get('unit')) if isinstance(value, dict) else None
                for label_id in (entity_id, unit_id):
                    if label_id:
                        linked_ids[label_id] = None
        ids = list(linked_ids)
        if len(ids) > 200:
            warn('Linked labels truncated at 200 entities')
        labels = {}
        for offset in range(0, min(len(ids), 200), 50):
            if self.clock() >= deadline:
                raise WikidataTimeout('Wikidata lookup timed out')
            batch = ids[offset:offset + 50]
            payload = self.client.fetch_entities(batch, props='labels', deadline=deadline)
            linked = _entities(payload)
            redirects = payload.get('redirects', [])
            if not isinstance(redirects, list) or any(not isinstance(row, dict) for row in redirects):
                raise WikidataUpstreamError('Invalid Wikidata redirects')
            aliases = {normalize_qid(row.get('from')): normalize_qid(row.get('to')) for row in redirects}
            for label_id in batch:
                canonical, seen = label_id, set()
                while canonical in aliases and canonical not in seen:
                    seen.add(canonical)
                    canonical = aliases[canonical]
                linked_entity = linked.get(canonical, {})
                if 'missing' not in linked_entity:
                    labels[label_id] = _english_label(linked_entity, 'labels')
                if not labels.get(label_id):
                    warn(f'No English or fallback label available for {label_id}')
        values = {}
        if name:
            values['name'] = name
        if description:
            values['description'] = description
        statements, facts = {}, []
        for key, rows in selected.items():
            contexts, displays = [], []
            for row in rows:
                prop = PROPERTY_MAP[key]
                snak = row.get('mainsnak', {})
                display, metadata = _display(snak, labels, prop, warn, integer=key == 'children')
                qualifiers = _qualifiers(row.get('qualifiers', {}), warn)
                if display is not None and key != 'image':
                    parts = []
                    for qkey, label in [('start_date', 'start'), ('end_date', 'end'), ('point_in_time', 'as of')]:
                        for qualifier in qualifiers.get(qkey, []):
                            parts.append(label + ': ' + (qualifier.display or 'unresolved; see statement context'))
                    if parts:
                        display = str(display) + ' (' + '; '.join(parts) + ')'
                contexts.append(StatementContext(key=key, property_id=prop, statement_id=row.get('id'),
                    rank=row.get('rank', 'normal'), snaktype=snak.get('snaktype', 'value'),
                    display=None if display is None else str(display), qualifiers=qualifiers,
                    references=_references(row.get('references', []), warn), **metadata))
                if display is not None and display not in displays:
                    displays.append(display)
            statements[key] = contexts
            if not displays:
                continue
            if len(displays) == 1 and key not in ARRAY_KEYS:
                values[key] = displays[0]
            else:
                values[key] = [str(value) for value in displays]
            if key != 'image':
                label = FACT_LABELS.get(key, key.replace('_', ' ').capitalize())
                value = values[key]
                facts.append(Fact(key=key, label=label, **({'values': value} if isinstance(value, list)
                                                          else {'value': str(value)})))
        if self.clock() >= deadline:
            raise WikidataTimeout('Wikidata lookup timed out')
        response = WikidataResponse(qid=resolved, requested_qid=requested, name=name, description=description,
            source_url=f'https://www.wikidata.org/wiki/{resolved}',
            fetched_at=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'), values=values,
            facts=facts, statements=statements, warnings=warnings, complete=not warnings
        ).model_dump(mode='json')
        response['facts'] = [fact.model_dump(mode='json', exclude_none=True) for fact in facts]
        return response


def _snak_value(snak):
    if snak.get('snaktype', 'value') != 'value':
        return None
    datavalue = snak.get('datavalue', {})
    if not isinstance(datavalue, dict):
        raise WikidataUpstreamError('Invalid Wikidata data value')
    return datavalue.get('value')


def _time(value, prop, warn):
    raw, precision, calendar = value.get('time'), value.get('precision'), value.get('calendarmodel')
    if not isinstance(raw, str) or not isinstance(precision, int) or not isinstance(calendar, str):
        warn(f'{prop}: malformed time omitted')
        return None
    result = TimeContext(raw=raw, precision=precision, calendar=calendar,
                         **{key: value[key] for key in ['before', 'after', 'timezone'] if isinstance(value.get(key), int)})
    match = re.fullmatch(r'([+-])(\d+)-(\d{2})-(\d{2})T\d{2}:\d{2}:\d{2}Z', raw)
    if not match or precision not in (9, 10, 11) or _unit_id(calendar) != GREGORIAN:
        warn(f'{prop}: unsupported time precision or calendar; raw time retained')
        return result
    sign, year, month, day = match.groups()
    if sign == '-' or int(year) == 0:
        warn(f'{prop}: BCE or year-zero chronology requires review; raw time retained')
        return result
    if (precision >= 10 and not 1 <= int(month) <= 12) or (precision == 11 and
            not 1 <= int(day) <= calendar_module.monthrange(int(year), int(month))[1]):
        warn(f'{prop}: malformed time omitted')
        return result
    display = year
    if precision >= 10:
        display += '-' + month
    if precision == 11:
        display += '-' + day
    result.display = display
    return result


def _display(snak, labels, prop, warn, *, integer=False):
    value = _snak_value(snak)
    if value is None:
        warn(f'{prop}: {snak.get("snaktype", "missing value")} omitted')
        return None, {}
    entity_id = _entity_id(value)
    if entity_id:
        display = labels.get(entity_id)
        if not display:
            warn(f'No English or fallback label available for {entity_id}')
        return display or None, {'entity_id': entity_id}
    if isinstance(value, str):
        return value.strip() or None, {}
    if isinstance(value, dict) and isinstance(value.get('text'), str):
        return value['text'].strip() or None, {}
    if isinstance(value, dict) and 'time' in value:
        context = _time(value, prop, warn)
        return (context.display if context else None), {'time': context}
    if isinstance(value, dict) and 'amount' in value:
        amount, unit = value.get('amount'), value.get('unit')
        if not isinstance(amount, str) or not isinstance(unit, str):
            warn(f'{prop}: malformed quantity omitted')
            return None, {}
        unit_id = _unit_id(unit)
        context = QuantityContext(amount=amount, unit=unit, unit_id=unit_id, unit_label=labels.get(unit_id),
            lower_bound=value.get('lowerBound'), upper_bound=value.get('upperBound'))
        if len(amount) > 100 or not re.fullmatch(r'[+-]?[0-9]+(?:\.[0-9]+)?', amount):
            warn(f'{prop}: unsupported quantity amount; raw amount retained')
            return None, {'quantity': context}
        try:
            number = Decimal(amount)
            if not number.is_finite():
                raise InvalidOperation
            if integer and unit == '1' and number >= 0 and number == number.to_integral_value():
                return int(number), {'quantity': context}
        except InvalidOperation:
            warn(f'{prop}: malformed quantity omitted')
            return None, {'quantity': context}
        if unit != '1' and not context.unit_label:
            warn(f'{prop}: unresolved quantity unit {unit_id or unit}')
            return None, {'quantity': context}
        if integer:
            warn(f'{prop}: children count is not a nonnegative unitless integer')
            return None, {'quantity': context}
        return amount.removeprefix('+') + (f' {context.unit_label}' if unit != '1' else ''), {'quantity': context}
    warn(f'{prop}: unsupported value omitted')
    return None, {}


def _qualifiers(qualifiers, warn):
    if not isinstance(qualifiers, dict):
        raise WikidataUpstreamError('Invalid Wikidata qualifiers')
    result = {}
    for prop, key in QUALIFIER_MAP.items():
        rows = qualifiers.get(prop, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise WikidataUpstreamError('Invalid Wikidata qualifier snaks')
        if len(rows) > 50:
            warn(f'{prop}: qualifiers truncated at 50')
        for row in rows[:50]:
            value = _snak_value(row)
            context = _time(value, prop, warn) if isinstance(value, dict) and 'time' in value else None
            if context is None:
                warn(f'{prop}: unknown or unsupported temporal qualifier')
            result.setdefault(key, []).append(QualifierContext(property_id=prop,
                snaktype=row.get('snaktype', 'value'), display=context.display if context else None, time=context))
    return result


def _references(references, warn):
    if not isinstance(references, list):
        raise WikidataUpstreamError('Invalid Wikidata references')
    if len(references) > 50:
        warn('References truncated at 50 per statement')
    result = []
    for reference in references[:50]:
        if not isinstance(reference, dict) or not isinstance(reference.get('snaks', {}), dict):
            raise WikidataUpstreamError('Invalid Wikidata reference snaks')
        snaks, urls, stated_in = reference.get('snaks', {}), [], []
        for prop, destination in [('P854', urls), ('P248', stated_in)]:
            rows = snaks.get(prop, [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise WikidataUpstreamError('Invalid Wikidata reference values')
            if len(rows) > 50:
                warn(f'{prop}: reference values truncated at 50')
            for row in rows[:50]:
                value = _snak_value(row)
                if prop == 'P248':
                    value = _entity_id(value)
                elif not isinstance(value, str) or urlsplit(value).scheme not in {'https', 'http'}:
                    value = None
                if value and value not in destination:
                    destination.append(value)
        if urls or stated_in:
            result.append(ReferenceContext(urls=urls, stated_in=stated_in))
    return result
