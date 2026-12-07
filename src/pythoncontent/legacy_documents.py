"""Pure projection of archived legacy rows into public, validated page documents.

No connections, filesystem access, credentials, or writes live here. The caller owns
archiving the complete source; this module deliberately projects only public data.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

from pydantic import HttpUrl, ValidationError

from pythoncontent.content_schema import validate_inline_url, validated_document
from pythoncontent.media_keys import validate_s3_key


@dataclass(frozen=True)
class ConversionResult:
    documents: list[dict]
    aliases: list[dict]
    report: dict


def _clean(value) -> str:
    text = str(value or '').replace('\\r\\n', '\n').replace('\\n', '\n').replace("\\'", "'")
    return re.sub(r'\s+', ' ', text).strip()


def _slug(value, fallback='content') -> str:
    ascii_text = unicodedata.normalize('NFKD', _clean(value)).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '-', ascii_text).strip('-')[:190].rstrip('-') or fallback


def _public(row) -> bool:
    return row.get('published') in (1, True, '1') and not row.get('deleted_at')


def _url(value):
    value = _clean(value)
    if not value or re.search(r'[\x00-\x1f\x7f]', value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
            return None
        return str(HttpUrl(value))
    except (ValueError, ValidationError):
        return None


class _Body(HTMLParser):
    """Keep readable text blocks and explicit citations; discard executable markup."""
    _blocked = {'script', 'style', 'iframe', 'object', 'embed', 'svg', 'math', 'template', 'noscript', 'form'}
    _blocks = {'p', 'li', 'div', 'blockquote', 'pre', 'td', 'tr', 'dt', 'dd'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sections = []
        self.sources = []
        self.title = 'Overview'
        self.paragraphs = []
        self.buffer = []
        self.links = []
        self.spans = []
        self.heading = None
        self.ignored = []
        self.anchor = None
        self.cite_depth = 0

    def _paragraph(self):
        raw = ''.join(self.buffer)
        text = _clean(raw)
        if self.anchor:
            # Anchors crossing block boundaries cannot describe one paragraph.
            self.anchor['start'] = None
        for raw_start, raw_end, url in self.spans:
            label_raw = raw[raw_start:raw_end]
            label = _clean(label_raw)
            # Include leading anchor whitespace in the prefix so collapsing it
            # contributes one space even when it begins inside the anchor.
            leading = len(label_raw) - len(label_raw.lstrip())
            prefix = raw[:raw_start + leading]
            clean_prefix = _clean(prefix)
            start = len(clean_prefix) + bool(clean_prefix and prefix and prefix[-1].isspace())
            end = start + len(label)
            if label and text[start:end] == label:
                self.links.append({'paragraph': len(self.paragraphs), 'start': start, 'end': end, 'url': url})
        self.buffer = []
        self.spans = []
        if text:
            self.paragraphs.append(text)

    def _section(self):
        self._paragraph()
        if self.paragraphs:
            section = {'title': self.title, 'paragraphs': self.paragraphs}
            if self.links:
                section['links'] = self.links
            self.sections.append(section)
        self.paragraphs = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if self.ignored:
            if tag in self._blocked and tag not in {'embed'}:
                self.ignored.append(tag)
            return
        if tag in self._blocked:
            if tag != 'embed':
                self.ignored.append(tag)
            return
        attributes = dict(attrs)
        if re.fullmatch(r'h[1-6]', tag):
            self._section()
            self.heading = []
        elif tag in self._blocks:
            self._paragraph()
        elif tag == 'br':
            self._paragraph()
        if tag == 'cite':
            self.cite_depth += 1
        if tag == 'a':
            citation = bool(self.cite_depth or re.search(r'\b(sources?|references?|citations?|bibliography)\b', self.title, re.I)
                            or 'citation' in attributes.get('class', '').lower())
            self.anchor = {'href': attributes.get('href'), 'parts': [], 'citation': citation,
                           'start': len(''.join(self.buffer)) if self.heading is None else None}

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if re.fullmatch(r'h[1-6]', tag) and self.heading is not None:
            self.title = _clean(''.join(self.heading)) or 'Overview'
            self.heading = None
        elif tag in self._blocks:
            self._paragraph()
        if tag == 'a' and self.anchor:
            url = _url(self.anchor['href'])
            if self.anchor['citation'] and url:
                self.sources.append({'name': _clean(''.join(self.anchor['parts'])) or urlsplit(url).hostname, 'url': url})
            try:
                inline_url = validate_inline_url(self.anchor['href'])
            except (TypeError, ValueError):
                inline_url = None
            if inline_url and self.anchor['start'] is not None and self.heading is None:
                self.spans.append((self.anchor['start'], len(''.join(self.buffer)), inline_url))
            self.anchor = None
        if tag == 'cite':
            self.cite_depth = max(0, self.cite_depth - 1)

    def handle_data(self, data):
        if self.ignored:
            return
        if self.heading is not None:
            self.heading.append(data)
        else:
            self.buffer.append(data)
        if self.anchor:
            self.anchor['parts'].append(data)

    def finish(self, value):
        self.feed(str(value or '').replace('\\r\\n', '\n').replace('\\n', '\n').replace("\\'", "'"))
        self.close()
        self._section()
        # Prefixing with a counter avoids both reserved anchors and heading-ID collisions.
        for index, section in enumerate(self.sections, 1):
            section['id'] = f'section-{index}-{_slug(section["title"])}'
        return self.sections, self.sources


def _text(value):
    sections, _ = _Body().finish(value)
    return ' '.join(paragraph for section in sections for paragraph in section['paragraphs'])


def _fact_values(value):
    # Legacy facts use HTML breaks/list items to separate values. Preserve those
    # boundaries without splitting multiword labels such as "Television actor".
    sections, _ = _Body().finish(value)
    return [paragraph for section in sections for paragraph in section['paragraphs']]


def _date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except (TypeError, ValueError):
        return None


def _youtube(value):
    value = _clean(value)
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', value):
        return value
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {'http', 'https'}:
            return None
        host = (parsed.hostname or '').lower()
        parts = parsed.path.strip('/').split('/')
        if host in {'youtu.be', 'www.youtu.be'}:
            candidate = parts[0]
        elif host in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtube-nocookie.com', 'www.youtube-nocookie.com'}:
            candidate = parse_qs(parsed.query).get('v', [''])[0] if parsed.path == '/watch' else (
                parts[1] if len(parts) == 2 and parts[0] in {'embed', 'shorts', 'v', 'live'} else '')
        else:
            return None
        return candidate if re.fullmatch(r'[A-Za-z0-9_-]{11}', candidate) else None
    except ValueError:
        return None


def canonical_slugs(candidates):
    """Assign stable identities from lightweight public content rows in ID order."""
    used = defaultdict(set)
    # Reserve original valid slugs first: an invalid slug must never steal one.
    reserved = defaultdict(set)
    for row in candidates:
        kind = 'article' if row['type'] == 'static' else row['type']
        old = _clean(row.get('seoUrl'))
        if re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', old) and len(old) <= 200:
            reserved[kind].add(old)
    identities = {}
    for row in candidates:
        identifier = row['id']
        kind = 'article' if row['type'] == 'static' else row['type']
        title = _text(row.get('title')) or f'Untitled {kind} {identifier}'
        old = _clean(row.get('seoUrl'))
        slug = _slug(old or title, f'{kind}-{identifier}')
        original_valid = bool(re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', old) and len(old) <= 200)
        if original_valid:
            slug = old
        if slug in used[kind] or (not original_valid and slug in reserved[kind]):
            slug = f'{slug[:180].rstrip("-")}-{identifier}'
            while slug in used[kind] or slug in reserved[kind]:
                slug += '-duplicate'
        used[kind].add(slug)
        identities[identifier] = slug
    return identities


def convert_legacy(tables: dict[str, list[dict]], *, canonical=None, selected_ids=None) -> ConversionResult:
    """Convert decoded legacy table rows without mutating input or exposing private rows.

    Ordering is deterministic by source ID. Every public page is validated before
    return; invalid projections abort conversion rather than silently lose a page.
    The report contains counts and source IDs/reasons only, never row bodies.
    """
    skipped, warnings = [], []

    def skip(table, row, reason):
        item = {'table': table, 'reason': reason}
        if 'id' in row:
            item['id'] = row['id']
        skipped.append(item)

    def warn(row, reason):
        warnings.append({'table': 'content', 'id': row['id'], 'reason': reason})

    def ordered(table):
        return sorted(tables.get(table, []), key=lambda r: r.get('id') or 0)

    contents = ordered('content')
    content_by_id = {r['id']: r for r in contents}
    # A version pointer may refer to an admin draft: only APPROVED (1)
    # rows may contribute text, including when falling back from a stale pointer.
    approved_versions = [r for r in ordered('version') if r.get('status') in (1, True, '1')]
    latest_versions = {}
    for version in sorted(approved_versions, key=lambda r: (str(r.get('created') or ''), r['id'])):
        latest_versions[version.get('content_id')] = version

    def version_for(row):
        # Match Content::lastVersion(): the newest approved version by created,
        # then ID. The content.version_id admin pointer is not publication state.
        return latest_versions.get(row['id'], {})

    candidates = []
    children = []
    for row in contents:
        if row.get('deleted_at'):
            skip('content', row, 'deleted')
        elif row.get('published') not in (1, True, '1'):
            skip('content', row, 'unpublished')
        elif row.get('type') in {'biography', 'static', 'article', 'product'}:
            if selected_ids is None or row['id'] in selected_ids:
                candidates.append(row)
        elif row.get('type') in {'video', 'timeline'}:
            children.append(row)
        else:
            skip('content', row, 'lookup_only' if row.get('type') == 'category' else 'unsupported_content_type')

    keys = {r['id']: r for r in ordered('attributekey')}
    facts_by_content = defaultdict(dict)
    sources_by_content = defaultdict(list)
    public_ids = {r['id'] for r in candidates}
    for attribute in ordered('attribute'):
        key = keys.get(attribute.get('attributekey_id'), {})
        if attribute.get('content_id') not in public_ids:
            skip('attribute', attribute, 'owner_not_public')
            continue
        if key.get('public') not in (1, True, '1') or key.get('deleted_at'):
            skip('attribute', attribute, 'key_not_public')
            continue
        if not _public(attribute) or attribute.get('removed') in (1, True, '1') or attribute.get('flag') in (1, True, '1'):
            skip('attribute', attribute, 'attribute_not_public')
            continue
        values = _fact_values(attribute.get('value'))
        linked = content_by_id.get(attribute.get('link_content_id'), {})
        if not values and _public(linked):
            title = _text(linked.get('title'))
            values = [title] if title else []
        if not values:
            skip('attribute', attribute, 'empty_value')
            continue
        fact_key = re.sub(r'[^a-z0-9_-]', '_', _clean(key.get('uniqueKey')).lower())
        if not fact_key or not fact_key[0].isalpha():
            fact_key = f'fact_{key["id"]}'
        groups = facts_by_content[attribute['content_id']]
        group = groups.setdefault(fact_key, {'key': fact_key, 'label': _text(key.get('displayText')) or fact_key.replace('_', ' ').capitalize(), 'values': []})
        for value in values:
            if value not in group['values']:
                group['values'].append(value)
        source = _url(attribute.get('source'))
        if source:
            sources_by_content[attribute['content_id']].append({'name': urlsplit(source).hostname, 'url': source})
        elif _clean(attribute.get('source')):
            skip('attribute_source', attribute, 'invalid_http_url')

    images = {r['id']: r for r in ordered('image')}
    # Laravel's lastModifiedDate uses activity timestamps even on nonpublic
    # rows. Only dates contribute here; their private text is never projected.
    # Exclude our own presentation metadata, which is not Laravel source data.
    metadata_keys = {key['id'] for key in keys.values()
                     if str(key.get('uniqueKey', '')).startswith('__pythoncontent_v1__')}
    activity_dates = defaultdict(list)
    for table in ('version', 'attribute'):
        for activity in ordered(table):
            if table == 'attribute' and activity.get('attributekey_id') in metadata_keys:
                continue
            when = _date(activity.get('created'))
            if when:
                activity_dates[activity.get('content_id')].append(when)
    first_videos = {}
    for child in contents:
        if child.get('type') == 'video':
            first_videos.setdefault(child.get('content_parent_id'), child)
    images_by_content = defaultdict(list)
    for image in ordered('image'):
        images_by_content[image.get('content_id')].append(image)
    tags = {r['id']: r for r in ordered('tag')}
    tags_by_content = defaultdict(list)
    for link in tables.get('content_tag', []):
        tag = tags.get(link.get('tag_id'), {})
        if _public(tag) and _text(tag.get('title')):
            tags_by_content[link.get('content_id')].append(tag)
        else:
            skip('content_tag', link, 'tag_not_public')

    documents, document_by_id, aliases = [], {}, []
    identities = canonical_slugs(candidates) if canonical is None else canonical
    for row in candidates:
        identifier = row['id']
        kind = 'article' if row['type'] == 'static' else row['type']
        title = _text(row.get('title')) or f'Untitled {kind} {identifier}'
        old = _clean(row.get('seoUrl'))
        slug = identities[identifier]
        if old:
            # Preserve actual legacy paths, including uppercase and malformed slugs.
            for path in (f'/biography/{old}', f'/{old}') if kind == 'biography' else (f'/{old}', f'/{row["type"]}/{old}'):
                aliases.append({'path': path, 'kind': kind, 'slug': slug})
        version = version_for(row)
        if not version:
            warn(row, 'missing_approved_version')
        elif version.get('id') != row.get('version_id'):
            warn(row, 'fallback_version')
        sections, body_sources = _Body().finish(version.get('detail') or version.get('markdown'))
        summary = _text(version.get('summary'))
        if not sections and summary:
            sections = [{'id': 'section-1-overview', 'title': 'Overview', 'paragraphs': [summary]}]
        if not sections:
            message = f'The text for this {kind} is not available in the source archive.'
            sections = [{'id': 'section-1-overview', 'title': 'Overview', 'paragraphs': [message]}]
            warn(row, 'missing_body_text')
        intro = sections[0]['paragraphs'][0]
        summary = summary or intro
        groups = facts_by_content[identifier]
        occupations = groups.get('occupations', {}).get('values', [])
        category_row = content_by_id.get(row.get('content_category_id'), {})
        category = _text(category_row.get('title')) if category_row and not category_row.get('deleted_at') else ''
        # A missing category is not a taxonomy made from every occupation.
        category = category or 'Other'
        role = ', '.join(occupations) or category
        facts = []
        for group in groups.values():
            fact = dict(group)
            if len(fact['values']) == 1:
                fact['value'] = fact.pop('values')[0]
            facts.append(fact)
        cover = {'kind': 'monogram', 'initials': ''.join(word[0] for word in title.split()[:4]).upper() or '?',
                 'tone': ('sage', 'rose', 'sand', 'blue', 'lilac', 'peach')[identifier % 6]}
        gallery = []
        choices = []
        if row.get('image_id') in images:
            choices.append(images[row['image_id']])
        choices += images_by_content[identifier]
        image_ids = set()
        for image in choices:
            if image['id'] in image_ids:
                continue
            image_ids.add(image['id'])
            if not _public(image) or image.get('private') in (1, True, '1') or image.get('is_private') in (1, True, '1'):
                skip('image', image, 'image_not_public')
                continue
            url = _url(image.get('s3Url')) or _url(image.get('remoteUrl'))
            if url:
                asset = {'kind': 'image', 'src': url, 'alt': _text(image.get('title')) or title}
            else:
                try:
                    key = validate_s3_key(str(image.get('fileLocation') or ''))
                except ValueError:
                    skip('image', image, 'invalid_image_url')
                    continue
                asset = {'kind': 's3', 'key': key, 'alt': _text(image.get('title')) or title}
            if not gallery:
                cover = asset
            item = {'id': f'image-{image["id"]}', 'image': dict(asset)}
            if _text(image.get('caption')):
                item['caption'] = _text(image['caption'])
            gallery.append(item)
        document_tags, seen_tags = [], set()
        for tag in sorted(tags_by_content[identifier], key=lambda r: r['id']):
            tag_slug = _slug(tag.get('seoUrl') or tag['title'], f'tag-{tag["id"]}')
            if tag_slug not in seen_tags:
                document_tags.append({'slug': tag_slug, 'label': _text(tag['title'])})
                seen_tags.add(tag_slug)
        sources, source_urls = [], set()
        for source in sources_by_content[identifier] + body_sources:
            if source['url'] not in source_urls:
                source_urls.add(source['url'])
                sources.append(source)
        keywords = _text(row.get('keywords')) if kind == 'biography' else ''
        seo_title = f'{title} {keywords}' if keywords else title
        document = dict(schema_version=1, kind=kind, slug=slug, category=category, summary=summary,
                        cover=cover, intro=intro, sections=sections, sources=sources,
                        seo={'title': seo_title, 'description': f'{seo_title} | {summary}' if keywords else summary}, tags=document_tags,
                        images=gallery, related=[])
        updated = _date(row.get('lastModified'))
        label_format = '%B %d, %Y'
        if not updated:
            dates = activity_dates[identifier] + [
                _date(images.get(row.get('image_id'), {}).get('created')),
                _date(first_videos.get(identifier, {}).get('created')),
            ]
            updated = max((when for when in dates if when), default=None)
            updated = updated or _date(row.get('created_at')) or _date(row.get('created'))
            label_format = '%b %d, %Y'
        if updated:
            document['updated'] = {'date': updated, 'label': date.fromisoformat(updated).strftime(label_format).replace(' 0', ' ')}
        words = sum(len(p.split()) for s in sections for p in s['paragraphs'])
        if kind == 'biography':
            document.update(name=title, subtitle=role, role=role, facts=facts, reading_minutes=max(1, (words + 199) // 200), videos=[], timeline=[])
        else:
            document['title'] = title
            if kind == 'article':
                document['reading_minutes'] = max(1, (words + 199) // 200)
            elif kind == 'product':
                document['specifications'] = facts
        documents.append(document)
        document_by_id[identifier] = document

    for child in children:
        owner = document_by_id.get(child.get('content_parent_id'))
        if not owner or owner['kind'] != 'biography':
            skip('content', child, 'parent_not_public_biography')
            continue
        version = version_for(child)
        description = _text(version.get('summary')) or _text(version.get('detail'))
        title = _text(child.get('title')) or ('Video' if child['type'] == 'video' else 'Timeline event')
        if child['type'] == 'video':
            youtube_id = _youtube(child.get('seoUrl'))
            if youtube_id:
                owner['videos'].append({'title': title, 'description': description or title, 'youtube_id': youtube_id})
            else:
                skip('content', child, 'invalid_youtube_id')
        else:
            when = _date(child.get('timelineDate'))
            if when:
                owner['timeline'].append({'year': int(when[:4]), 'title': title, 'description': description or title})
            else:
                skip('content', child, 'invalid_timeline_date')
    for document in documents:
        if document['kind'] == 'biography':
            document['timeline'].sort(key=lambda e: e['year'])
            for related in documents:
                if related['kind'] == 'biography' and related['slug'] != document['slug'] and related['category'] == document['category']:
                    document['related'].append(deepcopy({key: related[key] for key in ('slug', 'name', 'category', 'subtitle', 'summary', 'cover')}))
                    if len(document['related']) == 3:
                        break
    documents = [validated_document(document) for document in documents]
    # Ambiguous legacy paths resolve deterministically to their first source ID.
    unique_aliases = {}
    for alias in aliases:
        unique_aliases.setdefault(alias['path'], alias)
    report = {'source_counts': {name: len(rows) for name, rows in sorted(tables.items())},
              'document_counts': dict(Counter(d['kind'] for d in documents)),
              'documents': len(documents), 'aliases': len(unique_aliases),
              'skipped': skipped, 'skip_counts': dict(Counter(r['reason'] for r in skipped)),
              'warnings': warnings, 'warning_counts': dict(Counter(r['reason'] for r in warnings))}
    return ConversionResult(documents, list(unique_aliases.values()), report)
