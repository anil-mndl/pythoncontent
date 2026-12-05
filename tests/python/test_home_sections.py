"""The home page sections show distinct people: featured, popular, updated, by field, recent."""
from copy import deepcopy
from datetime import date
from itertools import chain

from pythoncontent.mock_data import BIOGRAPHIES
from pythoncontent.public_catalog import (HOME_FIELD_PICKS, HOME_FIELDS, HOME_POPULAR, HOME_RECENT,
                                          HOME_SPOTLIGHT, HOME_UPDATED, PublicCatalog)
from pythoncontent.rendering import templates
from test_theme_contract import request_for
from test_theme_pages import Landmarks

TODAY = date(2026, 12, 5)
CATEGORIES = ['Actors', 'Actors', 'Actors', 'Players', 'Players', 'Other', 'Other', 'Other', 'Other', 'Writers']


def person(index, photo=True, updated='2024-01-01'):
    document = deepcopy(BIOGRAPHIES[0])
    document.update(slug=f'person-{index}', name=f'Person {index:03}', category=CATEGORIES[index % len(CATEGORIES)])
    document['cover'] = ({'kind': 'image', 'src': f'https://example.test/{index}.jpg', 'alt': f'Person {index}'} if photo
                         else {'kind': 'monogram', 'initials': 'P', 'tone': 'blue'})
    document['updated'] = {'date': updated, 'label': 'Label ' + updated}
    return document


def catalog(documents, hits=None):
    records = [] if hits is None else [{'kind': 'biography', 'slug': document['slug'], 'hits': hits.get(document['slug'])}
                                       for document in documents]
    return PublicCatalog((list(enumerate(documents)), []), editorial_records=records,
                         popularity_available=hits is not None)


def people():
    # Every third person has no photo; person-0 is the most read.
    return [person(index, photo=index % 3 != 1) for index in range(120)]


def slugs(cards):
    return [card['slug'] for card in cards]


def shown(sections):
    return [sections['featured']['slug'], *slugs(chain(sections['spotlight'], sections['popular'], sections['updated'],
                                                       sections['recent'], *(field['people'] for field in sections['fields'])))]


def test_popular_list_follows_legacy_hits_and_no_person_repeats():
    documents = people()
    hits = {document['slug']: 1000 - index for index, document in enumerate(documents)}
    hits['person-50'] = 5000
    hits['person-5'] = None
    sections = catalog(documents, hits).home_sections(today=TODAY)
    assert slugs(sections['popular']) == ['person-50', *[f'person-{index}' for index in (0, 1, 2, 3, 4, 6, 7)]][:HOME_POPULAR]
    assert len(sections['spotlight']) == HOME_SPOTLIGHT
    assert len(sections['updated']) == HOME_UPDATED
    assert len(sections['recent']) == HOME_RECENT
    everyone = shown(sections)
    assert len(everyone) == len(set(everyone))


def test_featured_has_a_photo_rotates_daily_and_comes_from_well_read_people_below_the_list():
    documents = people()
    hits = {document['slug']: 1000 - index for index, document in enumerate(documents)}
    repository = catalog(documents, hits)
    picks = [repository.home_sections(today=date.fromordinal(TODAY.toordinal() + day)) for day in range(3)]
    featured = [sections['featured'] for sections in picks]
    assert len({item['slug'] for item in featured}) == 3
    for item, sections in zip(featured, picks):
        assert item['cover']['kind'] == 'image'
        assert item['slug'] not in slugs(sections['popular'])
        assert int(item['slug'].split('-')[1]) < 80  # within the well-read pool, not the long tail
        assert item['updated'] == {'date': '2024-01-01', 'label': 'Label 2024-01-01'}
        assert item['reading_minutes'] == BIOGRAPHIES[0]['reading_minutes']
    assert picks[0] == repository.home_sections(today=TODAY)


def test_recently_updated_is_newest_first_with_ties_newest_added_first():
    documents = [person(index, updated='2024-01-01') for index in range(30)]
    documents[3]['updated'] = {'date': '2025-06-01', 'label': 'June 1, 2025'}
    documents[10]['updated'] = {'date': '2025-01-01', 'label': 'January 1, 2025'}
    del documents[29]['updated']
    sections = catalog(documents).home_sections(today=TODAY)
    taken = set(shown(sections)) - set(slugs(sections['updated']))
    expected = ['person-3', 'person-10', *[f'person-{index}' for index in range(28, -1, -1) if index not in (3, 10)]]
    assert slugs(sections['updated']) == [slug for slug in expected if slug not in taken][:HOME_UPDATED]
    assert sections['updated'][0]['updated'] == {'date': '2025-06-01', 'label': 'June 1, 2025'}
    assert 'person-29' not in slugs(sections['updated'])


def test_fields_are_the_largest_real_categories_with_their_most_read_people():
    documents = people()
    hits = {document['slug']: 1000 - index for index, document in enumerate(documents)}
    sections = catalog(documents, hits).home_sections(today=TODAY)
    assert [field['name'] for field in sections['fields']] == ['Actors', 'Players', 'Writers'][:HOME_FIELDS]
    actors = sections['fields'][0]
    assert actors['slug'] == 'actors' and actors['count'] == 36
    assert len(actors['people']) == HOME_FIELD_PICKS
    assert all(item['category'] == 'Actors' for item in actors['people'])
    ranks = [int(slug.split('-')[1]) for slug in slugs(actors['people'])]
    assert ranks == sorted(ranks)


def test_without_popularity_sections_fall_back_to_recent_people():
    sections = catalog(people()).home_sections(today=TODAY)
    assert sections['popular'] == []
    assert sections['featured']['cover']['kind'] == 'image'
    assert [field['name'] for field in sections['fields']] == ['Actors', 'Players', 'Writers']
    everyone = shown(sections)
    assert len(everyone) == len(set(everyone))


def test_empty_catalog_has_empty_sections():
    sections = catalog([]).home_sections(today=TODAY)
    assert sections == {'featured': None, 'spotlight': [], 'popular': [], 'updated': [], 'fields': [], 'recent': []}


def test_biog_home_renders_every_section_once():
    documents = people()
    hits = {document['slug']: 1000 - index for index, document in enumerate(documents)}
    repository = catalog(documents, hits)
    results = repository.browse_recent(page_size=20)
    sections = repository.home_sections(today=TODAY)
    context = dict(mode='home', query='', category=None, categories=repository.category_counts(), sort='name',
                   results=results, stories=results.items, prompt=False, page_numbers=[], home=sections)
    html = templates.TemplateResponse(request=request_for('biog'), name='index.html', context=context).body.decode()
    for text in ['Featured today', sections['featured']['name'], 'Popular biographies', 'Recently updated',
                 'Popular in each field', 'Popular categories', 'New biographies']:
        assert text in html
    for item in sections['popular'] + sections['spotlight']:
        assert f'/biography/{item["slug"]}"' in html
    assert html.count('Updated <time datetime="2024-01-01">') == HOME_UPDATED
    assert html.count('data-biography=') == HOME_UPDATED + HOME_RECENT
    assert '/category/other"' not in html
    landmarks = Landmarks()
    landmarks.feed(html)
    assert len(landmarks.ids) == len(set(landmarks.ids))
