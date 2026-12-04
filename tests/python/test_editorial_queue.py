from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from pythoncontent.editorial_queue import EditorialQueue, RefreshCandidateResponse

TODAY = date(2026, 12, 4)


def queue(records=(), **kwargs):
    return EditorialQueue(records, **kwargs)


def record(slug='old-story', **kwargs):
    return {'kind': 'article', 'slug': slug, 'title': 'Old Story', 'hits': 20,
            'updated_at': '2025-01-01', 'approved_at': None, 'linkable': True,
            'locked': False, 'no_index': False, **kwargs}


def test_ranking_counts_and_strict_cutoff_consider_all_eligible_rows():
    cutoff = TODAY - timedelta(days=180)
    response = queue([
        record('z', hits=10), record('a', hits=10), record('top', hits=100),
        record('earliest', hits=10, updated_at='2024-01-01'),
        record('boundary', hits=1000, updated_at=cutoff),
        record('newer', hits=2000, updated_at=cutoff + timedelta(days=1)),
    ], popularity_available=True).candidates(today=TODAY, limit=3, origin='https://primary.test/')
    assert response['count'] == 3 and response['eligible_total'] == 4
    assert response['cutoff_date'] == cutoff.isoformat()
    assert response['popularity_available'] is True
    assert response['popularity_basis'] == 'legacy_hits'
    assert [r['slug'] for r in response['results']] == ['top', 'earliest', 'a']
    assert response['results'][0] == {'kind': 'article', 'slug': 'top', 'title': 'Old Story',
        'historical_hits': 100, 'updated_at': '2025-01-01', 'stale_days': (TODAY-date(2025, 1, 1)).days,
        'path': '/article/top', 'url': 'https://primary.test/article/top', 'popularity_basis': 'legacy_hits'}


def test_recent_approved_version_and_future_effective_dates_are_excluded():
    result = queue([
        record('recent-approval', approved_at='2026-12-01'),
        record('recent-projection', updated_at='2026-12-01', approved_at='2020-01-01'),
        record('future-projection', updated_at='2027-01-01'),
        record('future-approval', approved_at='2027-01-01'),
        record('approved-fallback', updated_at='bad', approved_at='2025-02-01'),
    ], popularity_available=True).candidates(today=TODAY)
    assert [r['slug'] for r in result['results']] == ['approved-fallback']
    assert result['results'][0]['updated_at'] == '2025-02-01'
    assert result['unknown_date_count'] == 0


@pytest.mark.parametrize(('value', 'expected'), [
    ('2025-01-01T23:30:00-05:00', '2025-01-02'),
    ('2025-01-01T00:30:00+02:00', '2024-12-31'),
    ('2025-01-01T12:30:00Z', '2025-01-01'),
    (datetime(2025, 1, 1, 23, 30, tzinfo=timezone(timedelta(hours=-5))), '2025-01-02'),
    (datetime(2025, 1, 1, 23, 30), '2025-01-01'),
    (date(2025, 1, 1), '2025-01-01'),
])
def test_dates_are_normalized_to_utc_days(value, expected):
    result = queue([record(updated_at=value)], popularity_available=True).candidates(today=TODAY)
    assert result['results'][0]['updated_at'] == expected


def test_unknown_dates_count_only_otherwise_eligible_positive_hit_rows():
    result = queue([
        record('missing', updated_at=None), record('invalid', updated_at='not a date', approved_at='bad'),
        record('unknown-no-hits', updated_at=None, hits=None),
        record('zero', updated_at=None, hits=0), record('locked', updated_at=None, locked=True),
        record('future', updated_at='2027-01-01'), record('hidden', updated_at=None, linkable=False),
    ], popularity_available=True).candidates(today=TODAY)
    assert result['unknown_date_count'] == 2
    assert result['count'] == result['eligible_total'] == 0


@pytest.mark.parametrize('hits', [None, -1, '-1', 'bad', True, False, 1.5, '1.5', '', {}, [], float('inf')])
def test_unknown_or_malformed_hit_values_are_ineligible(hits):
    result = queue([record(hits=hits)], popularity_available=True).candidates(today=TODAY)
    assert result['results'] == [] and result['eligible_total'] == 0


def test_positive_native_integer_strings_work_but_zero_is_ineligible():
    result = queue([record('zero', hits=0), record('string-zero', hits='0'),
                    record('positive', hits='123')], popularity_available=True).candidates(today=TODAY)
    assert [r['historical_hits'] for r in result['results']] == [123]


@pytest.mark.parametrize(('field', 'value'), [('locked', True), ('locked', 1), ('locked', '1'),
    ('no_index', True), ('no_index', 1), ('no_index', '1'), ('linkable', False),
    ('linkable', None), ('linkable', 1), ('linkable', '1'), ('kind', 'product')])
def test_noneditable_nonlinkable_and_product_rows_are_excluded(field, value):
    assert queue([record(**{field: value})], popularity_available=True).candidates(today=TODAY)['count'] == 0


@pytest.mark.parametrize('value', [False, 0, '0', None, 'false', ''])
def test_native_false_flags_allow_candidates(value):
    assert queue([record(locked=value, no_index=value)], popularity_available=True).candidates(today=TODAY)['count'] == 1


def test_exact_kind_and_slug_filters_do_not_match_other_identities():
    rows = [record('same'), record('same', kind='biography'), record('same-longer'), record('other')]
    result = queue(rows, popularity_available=True).candidates(today=TODAY, kind='biography', slug='same')
    assert [(r['kind'], r['slug']) for r in result['results']] == [('biography', 'same')]


def test_ties_are_deterministic_with_bounded_results_and_independent_responses():
    rows = [record(f'story-{n:03}') for n in range(150)] + [record('story-000', kind='biography')]
    service = queue(reversed(rows), popularity_available=True)
    first = service.candidates(today=TODAY, limit=100)
    assert len(first['results']) == 100 and first['eligible_total'] == 151
    assert [(r['kind'], r['slug']) for r in first['results'][:2]] == [('article', 'story-000'), ('article', 'story-001')]
    first['results'][0]['title'] = 'Changed response'
    first['results'].clear()
    assert service.candidates(today=TODAY, limit=100)['count'] == 100
    assert service.candidates(today=TODAY)['results'][0]['title'] == 'Old Story'


def test_response_has_bounded_title_and_no_document_body():
    result = queue([record(title='x' * 900, body='secret', sections=[{'paragraphs': ['secret']}])],
                   popularity_available=True).candidates(today=TODAY)
    assert len(result['results'][0]['title']) == 500
    assert 'secret' not in str(result)
    assert RefreshCandidateResponse.model_validate(result).count == 1


def test_unavailable_popularity_returns_empty_queue_without_claiming_legacy_hits():
    result = queue([record()]).candidates(today=TODAY)
    assert result == {'count': 0, 'eligible_total': 0, 'unknown_date_count': 0,
        'popularity_available': False, 'popularity_basis': None,
        'cutoff_date': (TODAY-timedelta(days=180)).isoformat(), 'results': []}


@pytest.mark.parametrize('options', [{'stale_days': 0}, {'stale_days': 36501}, {'stale_days': True},
    {'limit': 0}, {'limit': 101}, {'limit': True}, {'kind': 'product'}, {'kind': 'unknown'},
    {'slug': 'same'}, {'kind': 'article', 'slug': '../private'}])
def test_service_validates_request_bounds_and_identity(options):
    with pytest.raises(ValidationError):
        queue([], popularity_available=True).candidates(today=TODAY, **options)


def test_default_today_uses_utc_day():
    result = queue().candidates()
    assert result['cutoff_date'] == (datetime.now(timezone.utc).date()-timedelta(days=180)).isoformat()
