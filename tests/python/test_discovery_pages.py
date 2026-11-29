from copy import deepcopy
from uuid import uuid4

from fastapi.testclient import TestClient
from pythoncontent.database import MockDatabase
from pythoncontent.main import app
from pythoncontent.mock_data import sample_documents


def test_topic_directory_and_filtered_collection():
    with TestClient(app) as client:
        directory=client.get('/tags')
        assert directory.status_code==200
        assert '/tag/music' in directory.text
        music=client.get('/tag/music')
        assert music.status_code==200
        assert 'Music' in music.text
        assert 'data-biography="Stevie Wonder"' in music.text
        assert 'data-biography="Akiko Wada"' in music.text
        assert 'data-biography="Elon Musk"' not in music.text
        assert client.get('/tag/missing').status_code==404


def test_fact_browsing_links_match_exact_values():
    with TestClient(app) as client:
        detail=client.get('/biography/elon-musk')
        assert '/bio/occupations/entrepreneur' in detail.text
        result=client.get('/bio/occupations/entrepreneur')
        assert result.status_code==200
        assert 'Entrepreneur' in result.text
        assert 'data-biography="Elon Musk"' in result.text
        assert result.text.count('data-biography=')==1
        assert client.get('/bio/occupations/missing').status_code==404
        assert client.get('/bio/missing/entrepreneur').status_code==404


def test_legacy_occupation_list_renders_and_filters_separate_links(monkeypatch):
    from pythoncontent.discovery import category_slug
    from pythoncontent.legacy_documents import convert_legacy

    document = convert_legacy({
        'content': [dict(id=1, type='biography', title='Sample Actor', seoUrl='sample-actor', published=1)],
        'attributekey': [dict(id=1, uniqueKey='occupations', displayText='Occupations', public=1)],
        'attribute': [dict(id=1, content_id=1, attributekey_id=1, published=1,
                           value='Actor<br /> Television actor<br /> Film producer')],
    }).documents[0]
    monkeypatch.setattr(app.state, 'database', MockDatabase(documents={uuid4(): document}))
    with TestClient(app) as client:
        detail = client.get('/biography/sample-actor')
        assert detail.status_code == 200
        for occupation in ['Actor', 'Television actor', 'Film producer']:
            path = f'/bio/occupations/{category_slug(occupation)}'
            assert f'href="http://testserver{path}"' in detail.text
            result = client.get(path)
            assert result.status_code == 200
            assert 'data-biography="Sample Actor"' in result.text
        assert client.get('/bio/occupations/actor-television-actor-film-producer').status_code == 404


def test_discovery_pagination_keeps_topic_and_sort(monkeypatch):
    seed=next(data for data in sample_documents().values() if data['slug']=='stevie-wonder')
    documents={}
    for number in range(14):
        data=deepcopy(seed)
        data.update(slug=f'sample-{number:02}',name=f'Sample {number:02}')
        documents[uuid4()]=data
    monkeypatch.setattr(app.state,'database',MockDatabase(documents=documents))
    with TestClient(app) as client:
        result=client.get('/tag/music?sort=name_desc&page=2')
        assert result.status_code==200
        assert 'data-biography="Sample 07"' in result.text
        assert 'data-biography="Sample 13"' not in result.text
        assert '/tag/music?sort=name_desc' in result.text and 'page=3' in result.text
        assert client.get('/tag/music?page=4').status_code==404


def test_biography_media_pages_have_back_links_and_empty_states():
    with TestClient(app) as client:
        timeline=client.get('/biography/elon-musk/timeline')
        assert timeline.status_code==200
        assert '1995' in timeline.text and 'SpaceX' in timeline.text
        assert '/biography/elon-musk' in timeline.text
        video=client.get('/biography/jane-pauley/video')
        assert video.status_code==200
        assert 'No videos yet' in video.text
        assert client.get('/biography/missing/timeline').status_code==404
        assert client.get('/biography/missing/video').status_code==404
        detail=client.get('/biography/elon-musk').text
        assert '/biography/elon-musk/timeline' in detail
        assert '/biography/elon-musk/video' in detail
        assert '/contact?subject=Elon+Musk' in detail


def test_video_view_uses_safe_document_url(monkeypatch):
    id,data=next((id,data) for id,data in sample_documents().items() if data['slug']=='elon-musk')
    data['videos']=[{'title':'A conversation','description':'Sample video description','youtube_id':'abcdefghijk'}]
    monkeypatch.setattr(app.state,'database',MockDatabase(documents={id:data}))
    with TestClient(app) as client:
        page=client.get('/biography/elon-musk/video')
        assert page.status_code==200
        assert 'https://www.youtube.com/watch?v=abcdefghijk' in page.text
        assert 'A conversation' in page.text
        watch=client.get('/video/abcdefghijk')
        assert watch.status_code==200
        assert 'Play video' in watch.text
        assert 'https://www.youtube-nocookie.com/embed/abcdefghijk' in watch.text
        assert '/biography/elon-musk/video' in watch.text
        assert client.get('/video/missing').status_code==404


def test_optional_frontend_metadata_is_validated():
    import pytest
    from pydantic import ValidationError
    from pythoncontent.content_schema import validated_document
    data=next(iter(sample_documents().values()))
    for change in (
        {'videos':[{'title':'Bad','description':'Bad URL','youtube_id':'../unsafe'}]},
        {'tags':[{'slug':'music','label':'Music'},{'slug':'music','label':'Duplicate'}]},
        {'sections':[{'id':'topics-heading','title':'Collision','paragraphs':['Text']}]},
    ):
        with pytest.raises(ValidationError):
            validated_document({**data,**change})


def test_legacy_frontend_routes_redirect_with_search_query():
    with TestClient(app,follow_redirects=False) as client:
        assert client.get('/category').headers['location']=='/categories'
        response=client.get('/search/results?q=Stevie&page=2&sort=name_desc')
        assert response.status_code==301
        assert 'q=Stevie' in response.headers['location']
        assert 'page=2' in response.headers['location']
