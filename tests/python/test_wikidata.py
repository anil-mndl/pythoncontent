from copy import deepcopy
import io
import json
import socket
from http.client import IncompleteRead
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest


GREGORIAN = 'http://www.wikidata.org/entity/Q1985727'


def snak(value, datatype='string', **fields):
    return {'snaktype': 'value', 'datatype': datatype,
            'datavalue': {'value': value}, **fields}


def row(value, datatype='string', rank='normal', **fields):
    return {'id': 'Q42$example', 'rank': rank, 'mainsnak': snak(value, datatype), **fields}


def linked(qid):
    return {'id': qid, 'entity-type': 'item'}


def time_value(raw='+1960-00-00T00:00:00Z', precision=9, calendar=GREGORIAN):
    return {'time': raw, 'precision': precision, 'calendarmodel': calendar}


def entity(claims=None, **fields):
    return {'id': 'Q42', 'labels': {'en': {'language': 'mul', 'value': 'Example Person'}},
            'descriptions': {'en': {'language': 'en', 'value': 'Fixture subject'}},
            'claims': claims or {}, **fields}


class Client:
    def __init__(self, root, labels=None):
        self.root, self.labels, self.calls = root, labels or {}, []

    def fetch_entities(self, qids, *, props, deadline):
        self.calls.append((list(qids), props, deadline))
        if props != 'labels':
            return {'entities': {'Q42': deepcopy(self.root)}}
        return {'entities': {qid: {'id': qid, 'labels': {'en': {'value': self.labels[qid]}}}
                             if qid in self.labels else {'id': qid, 'missing': ''} for qid in qids}}


def lookup(claims=None, labels=None, **fields):
    from pythoncontent.wikidata import WikidataService
    client = Client(entity(claims, **fields), labels)
    return WikidataService(client=client).lookup('q42'), client


def test_mapping_families_multiword_values_conflicts_zero_and_metadata():
    from pythoncontent.wikidata import PROPERTY_MAP, WikidataResponse
    data, client = lookup({'P106': [row(linked('Q1'), 'wikibase-item'), row(linked('Q2'), 'wikibase-item')],
        'P569': [row(time_value(), 'time'), row(time_value('+1961-05-00T00:00:00Z', 10), 'time')],
        'P1971': [row({'amount': '+0', 'unit': '1'}, 'quantity')],
        'P1477': [row({'text': 'Example Birth Name', 'language': 'en'}, 'monolingualtext')],
        'P18': [row('Example.jpg', 'commonsMedia')], 'P345': [row('nm123')],
        'P22': [row(linked('Q3'), 'wikibase-item')], 'P25': [row(linked('Q4'), 'wikibase-item')],
        'P1340': [row(linked('Q5'), 'wikibase-item')], 'P570': [row(time_value('+2020-07-14T00:00:00Z', 11), 'time')]},
        {'Q1': 'actor', 'Q2': 'television actor', 'Q3': 'Father', 'Q4': 'Mother', 'Q5': 'blue'})
    assert len(PROPERTY_MAP) == 46
    assert data['values']['occupations'] == ['actor', 'television actor']
    assert data['values']['birth_date'] == ['1960', '1961-05']
    assert data['values']['death_date'] == '2020-07-14'
    assert data['values']['children'] == 0
    assert data['values']['fathers_name'] == 'Father'
    assert data['values']['mothers_name'] == 'Mother'
    assert data['values']['eye_color'] == 'blue'
    assert data['values']['birth_name'] == 'Example Birth Name'
    assert data['values']['name'] == data['name'] == 'Example Person'
    assert data['requested_qid'] == data['qid'] == 'Q42'
    facts = {fact['key']: fact for fact in data['facts']}
    assert facts['children']['value'] == '0'
    assert facts['occupations']['values'] == ['actor', 'television actor']
    assert not {'name', 'description', 'image'} & facts.keys()
    assert client.calls[0][1] == 'labels|descriptions|claims|sitelinks'
    assert data['complete'] is True
    WikidataResponse.model_validate(data)


def test_all_legacy_properties_including_previous_updater_omissions():
    from pythoncontent.wikidata import PROPERTY_MAP
    expected = {'birth_name': 'P1477', 'occupations': 'P106', 'birth_date': 'P569', 'gender': 'P21',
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
        'medical_conditions': 'P1050', 'voice_type': 'P412', 'instruments': 'P1303', 'death_date': 'P570'}
    assert PROPERTY_MAP == expected
    data, _ = lookup({prop: [row('Fixture ' + key)] for key, prop in expected.items()})
    assert set(expected) <= data['values'].keys()


def test_ranks_chosen_before_unknown_values_and_deprecated_are_ignored():
    unknown = {'rank': 'preferred', 'mainsnak': {'snaktype': 'somevalue'}}
    data, _ = lookup({'P106': [row(linked('Q1'), 'wikibase-item'), unknown],
        'P742': [row('Normal'), row('Preferred', rank='preferred'), row('Old', rank='deprecated')],
        'P345': [row('Old', rank='deprecated')]}, {'Q1': 'actor'})
    assert 'occupations' not in data['values'] and 'imdb_id' not in data['values']
    assert data['values']['pseudonym'] == ['Preferred']
    assert data['statements']['occupations'][0]['snaktype'] == 'somevalue'
    assert data['warnings'] and data['complete'] is False


def test_missing_label_is_not_a_ready_fact_and_duplicates_keep_context():
    data, _ = lookup({'P106': [row(linked('Q1'), 'wikibase-item'), row(linked('Q2'), 'wikibase-item')],
                      'P742': [row('One'), row('One')]}, {'Q1': 'actor'})
    assert data['values']['occupations'] == ['actor']
    assert data['statements']['occupations'][1]['entity_id'] == 'Q2'
    assert data['statements']['occupations'][1]['display'] is None
    assert len(data['statements']['pseudonym']) == 2
    assert 'Q2' in ' '.join(data['warnings']) and data['complete'] is False


def test_units_bounds_dates_bce_non_gregorian_and_coarse_precision_are_preserved():
    quantity = {'amount': '+180', 'unit': 'http://www.wikidata.org/entity/Q174728',
                'lowerBound': '+179', 'upperBound': '+181'}
    data, _ = lookup({'P2048': [row(quantity, 'quantity')],
        'P569': [row(time_value('-0044-03-15T00:00:00Z', 11), 'time')],
        'P570': [row(time_value('+1500-03-15T00:00:00Z', 11, 'http://www.wikidata.org/entity/Q1985786'), 'time')],
        'P2031': [row(time_value('+1900-00-00T00:00:00Z', 8), 'time')]}, {'Q174728': 'centimetre'})
    assert data['values']['height'] == '180 centimetre'
    assert data['statements']['height'][0]['quantity']['lower_bound'] == '+179'
    assert data['statements']['height'][0]['quantity']['unit_id'] == 'Q174728'
    assert 'birth_date' not in data['values']
    assert data['statements']['birth_date'][0]['time']['raw'] == '-0044-03-15T00:00:00Z'
    assert 'death_date' not in data['values'] and 'work_period_start' not in data['values']
    assert data['statements']['death_date'][0]['time']['calendar'] .endswith('Q1985786')
    assert data['statements']['work_period_start'][0]['time']['precision'] == 8
    assert data['complete'] is False


def test_temporal_associations_include_qualifiers_and_reference_metadata():
    qualifiers = {'P580': [snak(time_value('+1990-00-00T00:00:00Z'), 'time')],
                  'P582': [snak(time_value('+2000-00-00T00:00:00Z'), 'time')],
                  'P585': [snak(time_value('+1995-00-00T00:00:00Z'), 'time')]}
    refs = [{'snaks': {'P854': [snak('https://source.example/document', 'url')],
                       'P248': [snak(linked('Q99'), 'wikibase-item')]}}]
    data, client = lookup({p: [row(linked('Q1'), 'wikibase-item', qualifiers=qualifiers, references=refs)]
                           for p in ['P26', 'P108', 'P39', 'P551']}, {'Q1': 'Association'})
    for key in ['spouse', 'employer', 'positions', 'residence']:
        assert '2000' in str(data['values'][key]) and '1990' in str(data['values'][key])
        context = data['statements'][key][0]
        assert context['qualifiers']['point_in_time'][0]['display'] == '1995'
        assert context['references'][0] == {'urls': ['https://source.example/document'], 'stated_in': ['Q99']}
    assert len(client.calls) == 2  # References are metadata; never fetch their URLs.


def test_all_claims_preserve_temporal_context_including_past_citizenship_and_occupation():
    qualifiers = {'P580': [snak(time_value('+1980-00-00T00:00:00Z'), 'time')],
                  'P582': [snak(time_value('+1990-00-00T00:00:00Z'), 'time')]}
    data, _ = lookup({'P27': [row(linked('Q1'), 'wikibase-item', qualifiers=qualifiers)],
                      'P106': [row(linked('Q2'), 'wikibase-item', qualifiers=qualifiers)]},
                     {'Q1': 'Example citizenship', 'Q2': 'television actor'})
    for key, label in [('citizenship', 'Example citizenship'), ('occupations', 'television actor')]:
        assert data['values'][key] == [label + ' (start: 1980; end: 1990)']
        fact = next(fact for fact in data['facts'] if fact['key'] == key)
        assert fact['values'] == data['values'][key]
        assert data['statements'][key][0]['qualifiers']['end_date'][0]['time']['raw'] == '+1990-00-00T00:00:00Z'
    assert data['complete'] is True


def test_point_in_time_counts_and_quantities_keep_zero_units_and_raw_metadata():
    qualifiers = {'P585': [snak(time_value('+2010-00-00T00:00:00Z'), 'time')]}
    data, _ = lookup({'P1971': [row({'amount': '+0', 'unit': '1'}, 'quantity', qualifiers=qualifiers)],
                      'P2048': [row({'amount': '+180', 'unit': 'http://www.wikidata.org/entity/Q1',
                                     'lowerBound': '+179'}, 'quantity', qualifiers=qualifiers)]},
                     {'Q1': 'centimetre'})
    assert data['values']['children'] == '0 (as of: 2010)'
    assert data['values']['height'] == '180 centimetre (as of: 2010)'
    children = data['statements']['children'][0]
    assert children['quantity']['amount'] == '+0' and children['quantity']['unit'] == '1'
    assert children['qualifiers']['point_in_time'][0]['time']['precision'] == 9
    assert data['statements']['height'][0]['quantity']['lower_bound'] == '+179'
    assert next(fact for fact in data['facts'] if fact['key'] == 'children')['value'] == '0 (as of: 2010)'
    assert data['complete'] is True


def test_image_keeps_commons_filename_with_temporal_context_only_in_statements():
    qualifiers = {'P585': [snak(time_value('+1990-00-00T00:00:00Z'), 'time')]}
    data, _ = lookup({'P18': [row('Example.jpg', 'commonsMedia', qualifiers=qualifiers)]})
    assert data['values']['image'] == 'Example.jpg'
    assert data['statements']['image'][0]['display'] == 'Example.jpg'
    assert data['statements']['image'][0]['qualifiers']['point_in_time'][0]['display'] == '1990'
    assert not any(fact['key'] == 'image' for fact in data['facts'])


def test_caps_label_batching_and_ordinary_absence():
    from pythoncontent.wikidata import PROPERTY_MAP
    claims = {prop: [row(linked(f'Q{i * 50 + j + 1}'), 'wikibase-item') for j in range(51)]
              for i, prop in enumerate(list(PROPERTY_MAP.values())[:12])}
    data, client = lookup(claims, {f'Q{i}': f'Label {i}' for i in range(1, 601)})
    assert sum(map(len, data['statements'].values())) == 500
    assert max(map(len, data['statements'].values())) <= 50
    label_calls = client.calls[1:]
    assert len(label_calls) == 4 and all(len(call[0]) <= 50 for call in label_calls)
    assert len({qid for call in label_calls for qid in call[0]}) == 200
    assert data['complete'] is False and 'truncat' in ' '.join(data['warnings']).lower()
    empty, _ = lookup()
    assert empty['complete'] is True and empty['warnings'] == []


@pytest.mark.parametrize('qid', ['Q0', 'Q01', 'Q-1', '42', 'Q1|Q2', 'https://evil.test/Q1', 'Q' + '1' * 16])
def test_service_validates_before_network(qid):
    from pythoncontent.wikidata import WikidataService
    client = Client(entity())
    with pytest.raises(ValueError):
        WikidataService(client=client).lookup(qid)
    assert client.calls == []


class Response(io.BytesIO):
    def __init__(self, payload, url='https://www.wikidata.org/w/api.php'):
        super().__init__(payload)
        self.url, self.read_sizes = url, []

    def geturl(self):
        return self.url

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)

    def read1(self, size=-1):
        return self.read(size)


class Opener:
    def __init__(self, response):
        self.response, self.calls = response, []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def client_fetch(payload=None, response=None, **kwargs):
    from pythoncontent.wikidata import WikidataClient
    opener = Opener(response if response is not None else Response(json.dumps(payload).encode()))
    client = WikidataClient(opener=opener, **kwargs)
    return client, opener


def test_http_contract_fixed_host_fallback_bounded_read_and_no_credentials(monkeypatch):
    monkeypatch.setenv('API_KEY_ALPHA', 'secret-content-key')
    client, opener = client_fetch({'entities': {'Q42': entity()}})
    client.fetch_entities(['q42'], props='labels|descriptions|claims|sitelinks')
    request, timeout = opener.calls[0]
    parsed = urlsplit(request.full_url)
    assert parsed.scheme == 'https' and parsed.netloc == 'www.wikidata.org' and parsed.path == '/w/api.php'
    params = parse_qs(parsed.query)
    assert params['action'] == ['wbgetentities'] and params['languagefallback'] == ['1']
    assert params['languages'] == ['en'] and params['maxlag'] == ['5'] and params['ids'] == ['Q42']
    assert 'pythoncontent/0.1' in request.get_header('User-agent')
    assert 'secret-content-key' not in repr(request.headers) and 'Authorization' not in request.headers
    assert 0 < timeout <= 10 and all(0 < size <= 8 * 1024 * 1024 + 1 for size in opener.response.read_sizes)


@pytest.mark.parametrize('error,expected', [(socket.timeout(), 'WikidataTimeout'),
    (URLError(socket.timeout()), 'WikidataTimeout'), (URLError('failed'), 'WikidataUnavailable'),
    (HTTPError('https://www.wikidata.org', 429, 'limited', {}, None), 'WikidataUnavailable'),
    (HTTPError('https://www.wikidata.org', 503, 'down', {}, None), 'WikidataUnavailable'),
    (HTTPError('https://www.wikidata.org', 400, 'bad', {}, None), 'WikidataUpstreamError')])
def test_transport_errors_are_typed(error, expected):
    import pythoncontent.wikidata as wikidata
    client, _ = client_fetch(response=error)
    with pytest.raises(getattr(wikidata, expected)):
        client.fetch_entities(['Q42'], props='labels')


@pytest.mark.parametrize('payload,expected', [({'error': {'code': 'maxlag'}}, 'WikidataUnavailable'),
    ({'error': {'code': 'ratelimited'}}, 'WikidataUnavailable'), ({'error': {'code': 'other'}}, 'WikidataUpstreamError'),
    ({}, 'WikidataUpstreamError'), ({'entities': []}, 'WikidataUpstreamError')])
def test_invalid_or_error_payloads_fail(payload, expected):
    import pythoncontent.wikidata as wikidata
    client, _ = client_fetch(payload)
    with pytest.raises(getattr(wikidata, expected)):
        client.fetch_entities(['Q42'], props='labels')


@pytest.mark.parametrize('response', [Response(b'not json'), Response(b'x' * (8 * 1024 * 1024 + 1)),
    Response(b'{}', 'https://evil.example/'), Response(b'{}', 'http://www.wikidata.org/w/api.php')])
def test_malformed_oversized_and_unsafe_redirect_responses_fail(response):
    from pythoncontent.wikidata import WikidataUpstreamError
    client, _ = client_fetch(response=response)
    with pytest.raises(WikidataUpstreamError):
        client.fetch_entities(['Q42'], props='labels')


def test_missing_entity_and_resolved_redirect():
    from pythoncontent.wikidata import WikidataNotFound, WikidataService
    for missing in [{'id': 'Q42', 'missing': ''}, {'id': 'Q42', 'missing': True}]:
        with pytest.raises(WikidataNotFound):
            WikidataService(client=Client(missing)).lookup('Q42')
    data, _ = lookup(id='Q123')
    assert data['qid'] == 'Q123' and data['requested_qid'] == 'Q42'
    assert data['source_url'].endswith('/Q123')


def test_shared_deadline_bounds_every_call_and_exhaustion_prevents_fetch():
    from pythoncontent.wikidata import WikidataClient, WikidataTimeout
    client, opener = client_fetch({'entities': {}}, clock=lambda: 12)
    with pytest.raises(WikidataTimeout):
        client.fetch_entities(['Q42'], props='labels', deadline=11)
    assert opener.calls == []
    client.fetch_entities(['Q42'], props='labels', deadline=15)
    assert opener.calls[0][1] == 3


def test_redirect_handler_refuses_unsafe_destination_before_following():
    from pythoncontent.wikidata import SafeWikidataRedirect, WikidataUpstreamError
    from urllib.request import Request
    handler = SafeWikidataRedirect()
    for url in ['https://evil.example/path', 'http://www.wikidata.org/path', 'https://user@www.wikidata.org/path']:
        with pytest.raises(WikidataUpstreamError):
            handler.redirect_request(Request('https://www.wikidata.org/w/api.php'), None, 302, 'Found', {}, url)


@pytest.mark.parametrize('fields', [
    {'claims': {'P742': [row('Name', id=123)]}},
    {'claims': {'P742': [row('Name', rank='unexpected')]}},
    {'claims': {'P2048': [row({'amount': '+12', 'unit': '1', 'lowerBound': {}}, 'quantity')]}},
    {'claims': {'P742': [row('Name', references=[{'snaks': {'P854': [snak('https://[invalid')]}}])]}},
])
def test_malformed_statement_metadata_is_an_upstream_error(fields):
    from pythoncontent.wikidata import WikidataService, WikidataUpstreamError
    with pytest.raises(WikidataUpstreamError):
        WikidataService(client=Client(entity(**fields))).lookup('Q42')


def test_nonexistent_day_and_extreme_quantity_are_not_ready_facts():
    data, _ = lookup({'P569': [row(time_value('+1960-02-31T00:00:00Z', 11), 'time')],
                      'P1971': [row({'amount': '+1E99999999', 'unit': '1'}, 'quantity')]})
    assert 'birth_date' not in data['values'] and 'children' not in data['values']
    assert data['complete'] is False


def test_client_rechecks_clock_during_response_read_and_service_shares_deadline():
    from pythoncontent.wikidata import WikidataTimeout, WikidataService
    ticks = iter([0, 0, 0, 0, 11])
    client, _ = client_fetch({'entities': {}}, clock=lambda: next(ticks))
    with pytest.raises(WikidataTimeout):
        client.fetch_entities(['Q42'], props='labels')
    fake = Client(entity({'P106': [row(linked('Q1'), 'wikibase-item')]}), {'Q1': 'actor'})
    data = WikidataService(client=fake, clock=lambda: 1).lookup('Q42')
    assert data['complete'] is True
    assert all(call[2] == 21 for call in fake.calls)


def test_linked_redirect_label_is_used_without_fetching_an_extra_entity():
    from pythoncontent.wikidata import WikidataService
    class RedirectClient(Client):
        def fetch_entities(self, qids, *, props, deadline):
            if props != 'labels':
                return super().fetch_entities(qids, props=props, deadline=deadline)
            self.calls.append((qids, props, deadline))
            return {'redirects': [{'from': 'Q1', 'to': 'Q2'}],
                    'entities': {'Q2': {'id': 'Q2', 'labels': {'en': {'value': 'Canonical label'}}}}}
    fake = RedirectClient(entity({'P106': [row(linked('Q1'), 'wikibase-item')]}))
    data = WikidataService(client=fake).lookup('Q42')
    assert data['values']['occupations'] == ['Canonical label']
    assert data['statements']['occupations'][0]['entity_id'] == 'Q1'
    assert data['complete'] is True and len(fake.calls) == 2


def test_year_zero_is_not_published_as_a_modern_calendar_date():
    data, _ = lookup({'P569': [row(time_value('+0000-01-01T00:00:00Z', 11), 'time')]})
    assert 'birth_date' not in data['values']
    assert data['statements']['birth_date'][0]['time']['raw'] == '+0000-01-01T00:00:00Z'
    assert data['complete'] is False


def test_http_uses_single_network_read_chunks_to_recheck_deadline():
    class SingleReadResponse(Response):
        def read(self, size=-1):
            pytest.fail('Buffered multi-read may hide a slow-trickling response past its deadline')
        def read1(self, size=-1):
            self.read_sizes.append(size)
            return io.BytesIO.read(self, min(size, 10))
    response = SingleReadResponse(json.dumps({'entities': {}}).encode())
    client, _ = client_fetch(response=response)
    client.fetch_entities(['Q42'], props='labels')
    assert len(response.read_sizes) > 1


def test_socket_timeout_shrinks_with_the_remaining_call_deadline():
    timeouts = []
    response = Response(json.dumps({'entities': {}}).encode())
    response.fp = SimpleNamespace(raw=SimpleNamespace(_sock=SimpleNamespace(settimeout=timeouts.append)))
    ticks = iter([0, 0, 0, 4, 6, 8])
    client, _ = client_fetch(response=response, clock=lambda: next(ticks))
    client.fetch_entities(['Q42'], props='labels')
    assert timeouts == [6, 4]


def test_truncated_http_body_is_an_upstream_error():
    from pythoncontent.wikidata import WikidataUpstreamError
    class TruncatedResponse(Response):
        def read1(self, size=-1):
            raise IncompleteRead(b'partial', 100)
    client, _ = client_fetch(response=TruncatedResponse(b''))
    with pytest.raises(WikidataUpstreamError):
        client.fetch_entities(['Q42'], props='labels')
