from copy import deepcopy
from uuid import uuid4

from fastapi.testclient import TestClient

from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents


def test_biography_index_is_paginated_and_links_to_details():
    with TestClient(app) as client:
        first = client.get('/biography')
        assert first.status_code == 200
        assert 'All biographies' in first.text
        assert first.text.count('data-biography=') == 6
        assert '7 stories' in first.text
        assert 'page=2' in first.text
        second = client.get('/biography?page=2')
        assert second.status_code == 200
        assert second.text.count('data-biography=') == 1
        assert 'data-biography="Terry Giddy"' in second.text
        assert '/biography/terry-giddy' in second.text
        assert client.get('/biography?page=3').status_code == 404


def test_search_matches_own_body_and_facts_with_all_terms():
    with TestClient(app) as client:
        result = client.get('/search', params={'q':'  PENNSYLVANIA physics  '})
        assert result.status_code == 200
        assert 'data-biography="Elon Musk"' in result.text
        assert 'data-biography="Jane Pauley"' not in result.text
        assert '1 story' in result.text
        assert 'Search results' in result.text
        # Jane is an embedded related card in Elon; it must not make Elon match.
        result = client.get('/search?q=Jane')
        assert 'data-biography="Jane Pauley"' in result.text
        assert 'data-biography="Elon Musk"' not in result.text


def test_search_category_sort_and_pagination_survive_links(monkeypatch):
    seed=next(data for data in sample_documents().values() if data['slug']=='stevie-wonder')
    documents={}
    for number in range(15):
        data=deepcopy(seed)
        data.update(slug=f'sample-{number:02}',name=f'Sample {number:02}')
        documents[uuid4()]=data
    monkeypatch.setattr(app.state,'database',MockDatabase(documents=documents))
    with TestClient(app) as client:
        page=client.get('/search',params={'q':'Sample','category':'Music','sort':'name_desc'})
        assert page.status_code==200
        assert page.text.index('data-biography="Sample 14"') < page.text.index('data-biography="Sample 13"')
        assert 'q=Sample' in page.text and 'category=Music' in page.text and 'sort=name_desc' in page.text
        assert 'page=2' in page.text
        page=client.get('/search',params={'q':'Sample','category':'Music','sort':'name_desc','page':2})
        assert 'data-biography="Sample 08"' in page.text
        assert 'data-biography="Sample 14"' not in page.text


def test_search_has_empty_prompt_no_results_and_safe_query():
    with TestClient(app) as client:
        assert 'Who are you curious about?' in client.get('/search').text
        result=client.get('/search',params={'q':'<script>alert(1)</script>'})
        assert result.status_code==200
        assert 'No stories found' in result.text
        assert '<script>alert(1)</script>' not in result.text
        assert '&lt;script&gt;' in result.text
        result=client.get('/search',params={'q':'%'})
        assert 'No stories found' in result.text


def test_categories_have_counts_and_own_pages():
    with TestClient(app) as client:
        directory=client.get('/categories')
        assert directory.status_code==200
        assert 'Explore by category' in directory.text
        for slug in ('business','film','journalism','music','sport'):
            assert f'/category/{slug}' in directory.text
        music=client.get('/category/music')
        assert music.status_code==200
        assert 'Music biographies' in music.text
        assert '2 stories' in music.text
        assert 'data-biography="Stevie Wonder"' in music.text
        assert 'data-biography="Akiko Wada"' in music.text
        assert 'data-biography="Jane Pauley"' not in music.text
        assert 'name="category" value="Music"' in music.text
        missing=client.get('/category/unknown')
        assert missing.status_code==404
        assert 'Category not found' in missing.text
        assert client.get('/search?category=unknown').status_code==404


def test_detail_category_links_open_real_category_pages():
    with TestClient(app) as client:
        assert '/category/music' in client.get('/biography/stevie-wonder').text
        assert '/search' in client.get('/').text
        assert '/categories' in client.get('/').text


def test_empty_database_and_invalid_page_inputs(monkeypatch):
    monkeypatch.setattr(app.state,'database',MockDatabase())
    with TestClient(app) as client:
        assert client.get('/').status_code==200
        assert 'No stories found' in client.get('/biography').text
        assert 'No categories yet' in client.get('/categories').text
        assert client.get('/biography?page=0').status_code==422
        assert client.get('/biography?sort=invalid').status_code==422


def test_filtered_page_overflow_is_page_not_category_error():
    with TestClient(app) as client:
        response=client.get('/search?q=Stevie&category=Music&page=2')
        assert response.status_code==404
        assert 'Page not found' in response.text
        assert 'Category not found' not in response.text


def test_postgres_catalog_filters_projects_and_paginates_jsonb():
    from sqlalchemy.dialects import postgresql
    from pythoncontent.catalog import card_payload
    from pythoncontent.database import PostgresDatabase
    seed=next(data for data in sample_documents().values() if data['slug']=='stevie-wonder')
    class Session:
        calls=[]
        def __enter__(self): return self
        def __exit__(self,*_): pass
        def scalar(self,statement):
            self.calls.append(statement)
            return 9
        def scalars(self,statement):
            self.calls.append(statement)
            return [card_payload(seed)]
    session=Session()
    page=PostgresDatabase(session_factory=lambda:session).browse(query='music 100%',category='Music',page=2,page_size=6)
    assert page.total==9 and page.page==2
    assert page.items==[card_payload(seed)]
    assert len(session.calls)==2
    count,listing=[statement.compile(dialect=postgresql.dialect()) for statement in session.calls]
    assert ' JOIN ' not in str(listing)
    assert 'jsonb_build_object' in str(listing)
    assert 'LIMIT' in str(listing) and 'OFFSET' in str(listing)
    assert 6 in listing.params.values()
    assert '100/%' in listing.params.values()
    assert '$.sections[*].paragraphs[*]' in str(listing)
    assert 'related' not in str(count)
    assert 'jsonb_array_elements_text' in str(listing)
    assert 'string_agg' in str(listing)


def test_catalog_counts_do_not_depend_on_active_search():
    from pythoncontent.catalog import pagination_numbers, CatalogPage
    store=MockDatabase(documents=sample_documents())
    assert {category.name:category.count for category in store.category_counts()} == {'Business':1,'Film':2,'Journalism':1,'Music':2,'Sport':1}
    assert store.browse(query='Stevie',category='Film').total==0
    assert pagination_numbers(CatalogPage([],100,8,6))==[1,None,6,7,8,9,10,None,17]


def test_category_urls_distinguish_punctuation_and_case(monkeypatch):
    from pythoncontent.catalog import category_slug
    seed=next(iter(sample_documents().values()))
    names=['R&B','R B','!!!','Music','music','MUSIC','日本語','All']
    slugs=[category_slug(name) for name in names]
    assert all(slugs) and len(set(slugs))==len(names)
    documents={}
    for number,name in enumerate(names):
        data=deepcopy(seed)
        data.update(category=name,slug=f'category-sample-{number}',name=f'Person {number}')
        documents[uuid4()]=data
    monkeypatch.setattr(app.state,'database',MockDatabase(documents=documents))
    with TestClient(app) as client:
        for number,slug in enumerate(slugs):
            response=client.get(f'/category/{slug}')
            assert response.status_code==200
            assert response.text.count('data-biography=')==1
            assert f'data-biography="Person {number}"' in response.text
            search=client.get('/search',params={'category':names[number]})
            assert search.text.count('data-biography=')==1


def test_category_filters_preserve_sort():
    with TestClient(app) as client:
        index=client.get('/biography?sort=name_desc')
        assert '/category/music?sort=name_desc' in index.text
        category=client.get('/category/music?sort=name_desc')
        assert '/biography?sort=name_desc' in category.text
        assert '/category/film?sort=name_desc' in category.text
