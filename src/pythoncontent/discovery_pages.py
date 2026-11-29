"""Routes for topic, fact, and biography media pages. Storage is selected by the request domain."""

from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pythoncontent.rendering import templates

from pythoncontent.catalog import SortOrder, category_slug, pagination_numbers
from pythoncontent.discovery import collection_page, fact_matches, fact_values, topic_counts

router = APIRouter()


def missing(request: Request, title: str):
    return templates.TemplateResponse(request=request,name='catalog_not_found.html',status_code=404,context={'title':title})


@router.get('/tags',response_class=HTMLResponse,include_in_schema=False)
def topic_index(request: Request):
    topics = topic_counts(request.state.database.list_documents())
    return templates.TemplateResponse(request=request,name='topics.html',context={'topics':topics})


def render_collection(request, title, description, documents, page, sort, *, topic=None, fact_label=None):
    results = collection_page(documents,page,sort)
    if page > results.pages:
        return missing(request,'Page not found')
    return templates.TemplateResponse(request=request,name='discovery.html',context={
        'title':title,'description':description,'topic':topic,'fact_label':fact_label,
        'results':results,'stories':results.items,'sort':sort,'page_numbers':pagination_numbers(results),
    })


@router.get('/tag/{slug}',response_class=HTMLResponse,include_in_schema=False)
def topic_page(request: Request, slug: str, page: int=Query(default=1,ge=1,le=100000),sort: SortOrder='name'):
    documents = request.state.database.list_documents()
    topic = next((item for item in topic_counts(documents) if item['slug']==slug),None)
    if topic is None:
        return missing(request,'Topic not found')
    selected = [data for data in documents if any(tag['slug']==slug for tag in data['tags'])]
    return render_collection(request,topic['label'],f"Different lives, one connection. Explore the people whose stories touch on {topic['label'].lower()}.",selected,page,sort,topic=topic)


@router.get('/bio/{key}/{value}',response_class=HTMLResponse,include_in_schema=False)
def fact_page(request: Request, key: str, value: str, page: int=Query(default=1,ge=1,le=100000),sort: SortOrder='name'):
    documents = request.state.database.list_documents()
    selected = [data for data in documents if fact_matches(data,key,value)]
    if not selected:
        return missing(request,'Collection not found')
    label, display = next((label,text) for label,text in fact_values(selected[0],key) if category_slug(text)==value)
    return render_collection(request,display,f"Explore biographies connected by {label.lower()}: {display}.",selected,page,sort,fact_label=label)


def media_page(request: Request, slug: str, mode: str):
    story = request.state.database.get_by_slug(slug)
    if story is None:
        return missing(request,'Biography not found')
    return templates.TemplateResponse(request=request,name='biography_media.html',context={
        'story':story,'mode':mode,'events':sorted(story['timeline'],key=lambda entry:entry['year']),
    })


@router.get('/biography/{slug}/video',response_class=HTMLResponse,include_in_schema=False)
def biography_videos(request: Request, slug: str):
    return media_page(request,slug,'videos')


@router.get('/biography/{slug}/timeline',response_class=HTMLResponse,include_in_schema=False)
def biography_timeline(request: Request, slug: str):
    return media_page(request,slug,'timeline')


@router.get('/video/{youtube_id}',response_class=HTMLResponse,include_in_schema=False)
def video_page(request: Request, youtube_id: str):
    for story in request.state.database.list_documents():
        video = next((item for item in story['videos'] if item['youtube_id']==youtube_id),None)
        if video is not None:
            return templates.TemplateResponse(request=request,name='video.html',context={'story':story,'video':video})
    return missing(request,'Video not found')


@router.get('/category',include_in_schema=False)
def legacy_categories():
    return RedirectResponse('/categories',status_code=301)


@router.get('/search/results',include_in_schema=False)
def legacy_search(request: Request):
    query = request.url.query
    return RedirectResponse('/search'+('?' + query if query else ''),status_code=301)
