"""Bounded lexical discovery of published internal-link targets."""

from datetime import datetime, timezone
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pythoncontent.content_schema import ContentKind, Slug


class Identity(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: ContentKind
    slug: Slug


class Target(Identity):
    url: str | None = Field(default=None, strict=True, max_length=4096)


class CandidateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    queries: list[str] = Field(min_length=1, max_length=10)
    types: list[ContentKind] = Field(default_factory=lambda: ['biography', 'article'], min_length=1, max_length=3)
    limit: int = Field(default=10, strict=True, ge=1, le=50)
    source: Identity | None = None

    @field_validator('queries', mode='before')
    @classmethod
    def trim_queries(cls, value):
        return [item.strip() if isinstance(item, str) else item for item in value] if isinstance(value, list) else value

    @field_validator('queries')
    @classmethod
    def valid_queries(cls, value):
        if any(not 1 <= len(item) <= 256 for item in value):
            raise ValueError('Each query must contain 1 to 256 characters')
        return list(dict.fromkeys(value))

    @field_validator('types')
    @classmethod
    def unique_types(cls, value):
        return list(dict.fromkeys(value))


class ValidationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    targets: list[Target] = Field(max_length=100)
    source: Identity | None = None


class Candidate(Identity):
    title: str = Field(max_length=500)
    path: str
    url: str
    summary: str = Field(max_length=500)
    snippet: str = Field(max_length=300)
    suggested_anchor: str = Field(max_length=500)
    matched_on: list[str]
    matched_queries: list[str]
    published_at: str | None
    updated_at: str | None
    keywords: list[str]
    categories: list[str]


class CandidateResponse(BaseModel):
    count: int
    results: list[Candidate]
    unmatched_queries: list[str]


class ValidatedTarget(Identity):
    valid: bool
    path: str | None = None
    url: str | None = None
    url_changed: bool | None = None
    reason: str | None = None


class ValidationResponse(BaseModel):
    all_valid: bool
    results: list[ValidatedTarget]


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'template', 'noscript'}:
            self.hidden.append(tag)
        self.parts.append(' ')

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value):
    text = str(value or '')
    if '<' in text or '&' in text:
        parser = _PlainText()
        parser.feed(text)
        parser.close()
        text = ''.join(parser.parts)
    return unicodedata.normalize('NFC', ' '.join(text.split()))


def _values(fact):
    return fact.get('values') or [fact.get('value', '')]


def _body(document):
    return plain_text(' '.join(p for section in document.get('sections', []) for p in section['paragraphs']))


def _keyword_list(keywords):
    remaining, result = 1000, []
    for keyword in dict.fromkeys(plain_text(value) for value in keywords if value):
        if remaining <= 0:
            break
        result.append(keyword[:remaining])
        remaining -= len(result[-1]) + 2
    return result


def _date(value):
    return value.isoformat() if hasattr(value, 'isoformat') else str(value) if value else None


def _published_order(value):
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return instant.replace(tzinfo=timezone.utc).timestamp() if instant.tzinfo is None else instant.timestamp()
    except (ValueError, AttributeError, OverflowError):
        return 0


def _match(text, query, tokens):
    if not query:
        return None
    if text == query:
        return 0
    if query in text:
        return 1
    if tokens and all(token in text for token in tokens):
        return 2
    return None


def _snippet(body, queries):
    folded = body.casefold()
    for query in queries:
        for needle in [query.casefold(), *re.findall(r'[^\W_]+', query.casefold())]:
            offset = folded.find(needle)
            if offset < 0:
                continue
            # Casefolding can expand characters such as ß. Map back to the
            # original text before selecting a bounded Unicode snippet.
            count = 0
            position = 0
            for position, character in enumerate(body):
                if count >= offset:
                    break
                count += len(character.casefold())
            start = max(0, position - 70)
            prefix = '…' if start else ''
            return prefix + body[start:start + 300 - len(prefix)]
    return body[:300]


class LinkDiscovery:
    """Reference published records; retain only the best bounded response rows."""

    weights = {'title': (1000, 600, 400), 'alias': (900, 500, 350),
               'ticker': (900, 900, 900), 'keywords': (350, 350, 350),
               'summary': (250, 250, 250), 'body': (100, 100, 100)}

    def __init__(self, documents, *, aliases=(), metadata=None):
        metadata = metadata or {}
        legacy_aliases = {}
        for alias in aliases:
            legacy_aliases.setdefault((alias['kind'], alias['slug']), []).append(
                unquote(alias['path'].rstrip('/').rsplit('/', 1)[-1]).replace('-', ' ').replace('_', ' '))
        self.records = {}
        for document in documents:
            identity = (document['kind'], document['slug'])
            extra = metadata.get(identity, {})
            title = plain_text(document.get('name', document.get('title')))
            names = [title] if document['kind'] == 'biography' else []
            aliases = [document.get('seo', {}).get('title', ''), document['slug'].replace('-', ' '),
                       *legacy_aliases.get(identity, []), *extra.get('aliases', [])]
            keywords = list(extra.get('keywords', []))
            tickers = list(extra.get('tickers', []))
            for tag in document.get('tags', []):
                keywords.extend([tag['label'], tag['slug'].replace('-', ' ')])
            for fact in document.get('facts', document.get('specifications', [])):
                key = (fact.get('key') or fact.get('label', '')).casefold().replace(' ', '_').replace('-', '_')
                if key in {'full_name', 'birth_name', 'real_name', 'aliases', 'alias', 'also_known_as', 'nickname', 'known_as'}:
                    aliases.extend(_values(fact))
                    names.extend(_values(fact))
                if key in {'ticker', 'tickers', 'stock_ticker', 'symbol', 'stock_symbol'}:
                    tickers.extend(_values(fact))
            for name in names:
                parts = plain_text(name).split()
                if len(parts) > 2:
                    aliases.append(parts[0] + ' ' + parts[-1])
            fields = {'title': [title], 'alias': aliases, 'ticker': tickers,
                      'keywords': [', '.join(keywords)], 'summary': [document.get('summary', '')]}
            fields = {key: tuple(dict.fromkeys(plain_text(value).casefold() for value in values if value)) for key, values in fields.items()}
            self.records[identity] = (document, extra, title, fields, keywords)

    def _ranked_candidates(self, queries, *, types=('biography', 'article'), source=None, limit=10, origin=''):
        request = CandidateRequest(queries=queries, types=list(types), source=source, limit=limit)
        source = (request.source.kind, request.source.slug) if request.source else None
        prepared = [(query, plain_text(query).casefold(),
                     [] if '%' in query or '_' in query else re.findall(r'[^\W_]+', plain_text(query).casefold())) for query in request.queries]
        best = []
        for identity, (document, extra, title, fields, keywords) in self.records.items():
            if identity == source or identity[0] not in request.types or extra.get('linkable') is False:
                continue
            body = _body(document)
            if not body:
                continue
            score, matched_on, matched_queries = 0, [], []
            search_body = ' '.join(filter(None, [plain_text(document.get('intro')), body]))
            search_fields = {**fields, 'body': (search_body.casefold(),)}
            for original, query, tokens in prepared:
                highest = 0
                for field, texts in search_fields.items():
                    for text in texts:
                        match = _match(text, query, tokens)
                        if match is not None:
                            highest = max(highest, self.weights[field][match])
                            matched_on.append('full_name' if field == 'title' and identity[0] == 'biography' else field)
                if highest:
                    score += highest
                    matched_queries.append(original)
            if not score:
                continue
            published = _date(extra.get('published_at') or document.get('published'))
            rank = (-score, -_published_order(published), *identity)
            if len(best) == request.limit and rank >= best[-1][0]:
                continue
            path = '/' + identity[0] + '/' + identity[1]
            result = {'kind': identity[0], 'slug': identity[1], 'title': title[:500], 'path': path,
                      'url': origin.rstrip('/') + path, 'summary': plain_text(document.get('summary'))[:500],
                      'snippet': _snippet(search_body, matched_queries), 'suggested_anchor': title[:500],
                      'matched_on': list(dict.fromkeys(matched_on)), 'matched_queries': matched_queries,
                      'published_at': published, 'updated_at': _date(extra.get('updated_at') or (document.get('updated') or {}).get('date')),
                      'keywords': _keyword_list(keywords),
                      'categories': [plain_text(document['category'])[:500]]}
            best.append((rank, result))
            best.sort(key=lambda pair: pair[0])
            del best[request.limit:]
        return best

    def candidates(self, queries, *, types=('biography', 'article'), source=None, limit=10, origin=''):
        request = CandidateRequest(queries=queries, types=list(types), source=source, limit=limit)
        best = self._ranked_candidates(**request.model_dump(), origin=origin)
        results = [result for _, result in best]
        represented = {query for result in results for query in result['matched_queries']}
        return {'count': len(results), 'results': results,
                'unmatched_queries': [query for query in request.queries if query not in represented]}

    def validate(self, targets, *, source=None, origin=''):
        request = ValidationRequest(targets=targets, source=source)
        source = (request.source.kind, request.source.slug) if request.source else None
        results = []
        for target in request.targets:
            identity = (target.kind, target.slug)
            record = self.records.get(identity)
            result = {'kind': target.kind, 'slug': target.slug, 'valid': False}
            if identity == source:
                result['reason'] = 'self_link'
            elif record is None:
                result['reason'] = 'not_found'
            elif record[1].get('linkable') is False or not _body(record[0]):
                result['reason'] = 'not_linkable'
            else:
                path = '/' + target.kind + '/' + target.slug
                url = origin.rstrip('/') + path
                result.update(valid=True, path=path, url=url,
                              url_changed=target.url is not None and target.url not in {path, url})
            results.append(result)
        return {'all_valid': all(result['valid'] for result in results), 'results': results}
