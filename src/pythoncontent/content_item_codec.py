"""Adapt existing content_items JSON without maintaining a second content payload.

Native fields are authoritative. API-only values use individual, flat extension
fields; values derived from native fields carry a fingerprint so edits made by
the other application invalidate the corresponding extension automatically.
"""
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
import json

from pydantic import ValidationError

from pythoncontent.content_schema import CONTENT_MODELS, validated_document
from pythoncontent.legacy_documents import _Body, _date, _text, _url, _youtube


_PREFIX = '_pythoncontent_'
_BODY = ('body_html', 'body_html_page_1')
_DEPENDENCIES = {
    'name': ('full_name',), 'title': ('title',), 'summary': ('summary',),
    'seo': ('seo_title', 'seo_description'),
    'cover': ('hero_image_url', 'full_name', 'title'),
    'sections': _BODY, 'intro': _BODY, 'sources': _BODY, 'reading_minutes': _BODY,
    'facts': ('quick_facts',), 'category': ('quick_facts',),
    'role': ('quick_facts',), 'subtitle': ('quick_facts',),
    'videos': ('youtube_embed_url',), 'video': ('youtube_embed_url', 'article_type'),
    'affiliate': ('amazon', 'article_type'), 'purchase_url': ('amazon',),
}


def _publication_date(value):
    """Use the same editorial date regardless of the database session timezone."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return _date(value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return _date(value)


def _fingerprint(document, field, row=None):
    dependencies = {key: document.get(key) for key in _DEPENDENCIES.get(field, ())}
    if field == 'published' and _PREFIX + 'publication_source' in document:
        dependencies['published_at'] = (_publication_date(row.get('published_at')) if row is not None
                                        else document[_PREFIX + 'publication_source'])
    encoded = json.dumps(dependencies, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return sha256(encoded.encode()).hexdigest()


def _kind(row, document):
    native_kind = str(row['kind']).split('.')[-1].upper()
    if native_kind == 'BIOGRAPHY':
        return 'biography'
    if native_kind != 'ARTICLE':
        raise ValueError('Unsupported content_items kind')
    return 'product' if document.get(_PREFIX + 'kind') == 'product' else 'article'


def _native_projection(row):
    document = row['document']
    kind = _kind(row, document)
    title = _text(document.get('full_name' if kind == 'biography' else 'title')) or row['slug'].replace('-', ' ').title()
    html = '\n'.join(str(document.get(key) or '') for key in _BODY)
    sections, sources = _Body().finish(html)
    summary = _text(document.get('summary'))
    if not sections:
        sections = [{'id': 'section-1-overview', 'title': 'Overview', 'paragraphs': [summary or title]}]
    intro = sections[0]['paragraphs'][0]
    summary = summary or intro
    facts = []
    native_facts = document.get('quick_facts')
    for fact in native_facts if isinstance(native_facts, list) else []:
        if isinstance(fact, dict):
            label, value = _text(fact.get('label')), _text(fact.get('value'))
            if label and value:
                facts.append({'label': label, 'value': value})
    profession = next((fact['value'] for fact in facts if fact['label'].lower() in {'profession', 'occupation', 'occupations'}), '')
    category = profession or {'biography': 'People', 'article': 'Articles', 'product': 'Products'}[kind]
    image_url = _url(document.get('hero_image_url'))
    cover = ({'kind': 'image', 'src': image_url, 'alt': title} if image_url else
             {'kind': 'monogram', 'initials': ''.join(word[0] for word in title.split()[:4]).upper() or '?', 'tone': 'sage'})
    result = {'schema_version': 1, 'kind': kind, 'slug': row['slug'], 'summary': summary,
              'category': category, 'cover': cover, 'intro': intro, 'sections': sections,
              'sources': sources, 'seo': {'title': _text(document.get('seo_title')) or title,
                                        'description': _text(document.get('seo_description')) or summary},
              'tags': [], 'images': [], 'related': []}
    youtube_id = _youtube(document.get('youtube_embed_url'))
    video = {'title': title, 'description': summary, 'youtube_id': youtube_id} if youtube_id else None
    words = sum(len(paragraph.split()) for section in sections for paragraph in section['paragraphs'])
    if kind == 'biography':
        result.update(name=title, subtitle=profession or category, role=profession or category,
                      facts=facts, reading_minutes=max(1, (words + 199) // 200),
                      videos=[video] if video else [], timeline=[])
    else:
        result['title'] = title
        if kind == 'article':
            result['reading_minutes'] = max(1, (words + 199) // 200)
            if published := _publication_date(row.get('published_at')):
                result['published'] = published
            if document.get('article_type') == 'youtube' and video:
                result['video'] = video
        amazon = document.get('amazon')
        amazon = amazon if isinstance(amazon, dict) else {}
        amazon_url = _url(amazon.get('url'))
        if kind == 'article' and document.get('article_type') == 'amazon' and amazon_url:
            result['affiliate'] = {'url': amazon_url, 'cta_label': _text(amazon.get('cta_label')) or 'Shop on Amazon'}
            if asin := _text(amazon.get('asin')):
                result['affiliate']['asin'] = asin
        elif kind == 'product' and amazon_url:
            result['purchase_url'] = amazon_url
    return result


def project_content_item(row: Mapping) -> dict:
    """Return one validated public API document from a native database row."""
    document = row['document']
    result = _native_projection(row)
    fingerprints = document.get(_PREFIX + 'dependencies', {})
    if not isinstance(fingerprints, dict):
        fingerprints = {}
    for field in CONTENT_MODELS[result['kind']].model_fields:
        if field in {'schema_version', 'kind', 'slug'}:
            continue
        key = _PREFIX + field
        if key in document and fingerprints.get(field) == _fingerprint(document, field, row):
            candidate = {**result, field: deepcopy(document[key])}
            try:
                validated_document(candidate)
            except ValidationError:
                # Corrupt optional metadata must not hide an otherwise valid
                # native record or bypass the public document's validation.
                continue
            result = candidate
    return validated_document(result)


def encode_content_item(payload: dict, existing: dict | None = None, *, published_at=None) -> dict:
    """Encode an API replacement into native JSON, retaining unrelated fields.

    Unchanged projected sections retain the original HTML and second page byte
    for byte. A body replacement writes escaped HTML and clears the second page.
    Repositories pass the final published_at column value to keep editorial date
    overrides dependent on the native publication date.
    """
    payload = validated_document(payload)
    document = deepcopy(existing or {})
    kind = payload['kind']
    if kind == 'product':
        document[_PREFIX + 'kind'] = 'product'
    else:
        document.pop(_PREFIX + 'kind', None)
    row = {'kind': 'BIOGRAPHY' if kind == 'biography' else 'ARTICLE', 'slug': payload['slug'], 'document': document}
    if published_at is not None:
        row['published_at'] = published_at
    old = project_content_item(row) if existing else {}
    title_field = 'name' if kind == 'biography' else 'title'
    native_title = 'full_name' if kind == 'biography' else 'title'
    for field, native_field in ((title_field, native_title), ('summary', 'summary')):
        if payload[field] != old.get(field):
            document[native_field] = payload[field]
    if payload['seo'] != old.get('seo'):
        document.update(seo_title=payload['seo']['title'], seo_description=payload['seo']['description'])
    if payload['cover'] != old.get('cover'):
        cover = payload['cover']
        document['hero_image_url'] = cover['src'] if cover['kind'] == 'image' else ''
    if payload['sections'] != old.get('sections'):
        document['body_html'] = '\n'.join(
            '<h2>' + escape(section['title']) + '</h2>\n' +
            '\n'.join('<p>' + escape(paragraph) + '</p>' for paragraph in section['paragraphs'])
            for section in payload['sections'])
        document['body_html_page_1'] = ''
    if kind == 'biography':
        document.setdefault('locked', False)
        if payload['facts'] != old.get('facts'):
            original_facts = document.get('quick_facts')
            remaining = list(original_facts) if isinstance(original_facts, list) else []
            encoded_facts = []
            for fact in payload['facts']:
                match = next((index for index, native_fact in enumerate(remaining)
                              if isinstance(native_fact, dict) and _text(native_fact.get('label')) == fact['label']), None)
                native_fact = deepcopy(remaining.pop(match)) if match is not None else {}
                for field, value in (('label', fact['label']), ('value', fact.get('value') or '; '.join(fact['values']))):
                    if _text(native_fact.get(field)) != value:
                        native_fact[field] = value
                encoded_facts.append(native_fact)
            document['quick_facts'] = encoded_facts
        videos = payload['videos']
        if videos != old.get('videos', []):
            document['youtube_embed_url'] = 'https://www.youtube.com/embed/' + videos[0]['youtube_id'] if videos else ''
    elif kind == 'article':
        if payload.get('video') != old.get('video'):
            video = payload.get('video')
            document['youtube_embed_url'] = 'https://www.youtube.com/embed/' + video['youtube_id'] if video else ''
            if video:
                document['article_type'] = 'youtube'
        if payload.get('affiliate') != old.get('affiliate'):
            affiliate = payload.get('affiliate')
            amazon = document.get('amazon')
            document['amazon'] = {**(amazon if isinstance(amazon, dict) else {}),
                                  'url': affiliate['url'] if affiliate else '',
                                  'asin': affiliate.get('asin', '') if affiliate else '',
                                  'cta_label': affiliate['cta_label'] if affiliate else ''}
            if affiliate:
                document['article_type'] = 'amazon'
        document.setdefault('article_type', 'standard')
    elif payload.get('purchase_url') != old.get('purchase_url'):
        amazon = document.get('amazon')
        document['amazon'] = {**(amazon if isinstance(amazon, dict) else {}), 'url': payload.get('purchase_url', '')}
        document.setdefault('article_type', 'amazon')
    # Store only individual fields that cannot be represented exactly natively.
    if kind == 'article' and published_at is not None:
        document[_PREFIX + 'publication_source'] = _publication_date(published_at)
    baseline = validated_document(_native_projection(row))
    fingerprints = {}
    for field in CONTENT_MODELS[kind].model_fields:
        if field in {'schema_version', 'kind', 'slug'}:
            continue
        key = _PREFIX + field
        document.pop(key, None)
        # A newly inserted row receives a publication timestamp even when its
        # editorial API document deliberately omits the publication date.
        if payload.get(field) != baseline.get(field) or (kind == 'article' and field == 'published'):
            document[key] = deepcopy(payload.get(field))
            fingerprints[field] = _fingerprint(document, field)
    document[_PREFIX + 'dependencies'] = fingerprints
    return document
