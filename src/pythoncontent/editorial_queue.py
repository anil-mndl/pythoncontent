"""Bounded refresh candidates from published editorial metadata and legacy hits."""

from bisect import insort
from datetime import date, datetime, timedelta, timezone
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from pythoncontent.content_schema import Slug

RefreshKind = Literal['biography', 'article']
PopularityBasis = Literal['legacy_hits']


class RefreshCandidateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    stale_days: int = Field(default=180, strict=True, ge=1, le=36500)
    limit: int = Field(default=20, strict=True, ge=1, le=100)
    kind: RefreshKind | None = None
    slug: Slug | None = None

    @model_validator(mode='after')
    def slug_requires_kind(self):
        if self.slug is not None and self.kind is None:
            raise ValueError('A slug filter requires a kind')
        return self


class RefreshCandidate(BaseModel):
    kind: RefreshKind
    slug: Slug
    title: str = Field(max_length=500)
    path: str
    url: str
    historical_hits: int = Field(ge=1)
    updated_at: str
    stale_days: int = Field(ge=1)
    popularity_basis: PopularityBasis


class RefreshCandidateResponse(BaseModel):
    count: int = Field(ge=0, le=100)
    eligible_total: int = Field(ge=0)
    unknown_date_count: int = Field(ge=0)
    popularity_available: bool
    popularity_basis: PopularityBasis | None
    cutoff_date: str
    results: list[RefreshCandidate] = Field(max_length=100)


def _utc_date(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).date()
        return value if isinstance(value, date) else None
    except (ValueError, OverflowError):
        return None


def _hits(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and re.fullmatch(r'[0-9]+', value.strip()):
        try:
            value = int(value.strip())
        except ValueError:
            return None
    return value if isinstance(value, int) and value >= 0 else None


def _flag(value):
    if isinstance(value, str):
        return value.strip().lower() not in {'', '0', 'false', 'no', 'off'}
    return bool(value)


class EditorialQueue:
    """Keep small metadata rows; select a deterministic, bounded response."""

    fields = ('kind', 'slug', 'title', 'hits', 'updated_at', 'approved_at', 'linkable', 'locked', 'no_index')

    def __init__(self, records, popularity_available=False):
        self.records = tuple({key: row.get(key) for key in self.fields} for row in records)
        self.popularity_available = bool(popularity_available)

    def candidates(self, stale_days=180, limit=20, kind=None, slug=None, today=None, origin=''):
        options = RefreshCandidateRequest(stale_days=stale_days, limit=limit, kind=kind, slug=slug)
        today = _utc_date(today) if today is not None else datetime.now(timezone.utc).date()
        if today is None:
            raise ValueError('today must be a valid date')
        cutoff = today - timedelta(days=options.stale_days)
        response = {'count': 0, 'eligible_total': 0, 'unknown_date_count': 0,
                    'popularity_available': self.popularity_available,
                    'popularity_basis': 'legacy_hits' if self.popularity_available else None,
                    'cutoff_date': cutoff.isoformat(), 'results': []}
        if not self.popularity_available:
            return response
        best = []
        for row in self.records:
            if row['kind'] not in {'biography', 'article'} or row['linkable'] is not True:
                continue
            if _flag(row['locked']) or _flag(row['no_index']):
                continue
            if options.kind is not None and row['kind'] != options.kind:
                continue
            if options.slug is not None and row['slug'] != options.slug:
                continue
            hits = _hits(row['hits'])
            if hits is None or hits == 0:
                continue
            dates = [day for day in (_utc_date(row['updated_at']), _utc_date(row['approved_at'])) if day is not None]
            if not dates:
                response['unknown_date_count'] += 1
                continue
            updated = max(dates)
            if updated >= cutoff:
                continue
            response['eligible_total'] += 1
            path = f"/{row['kind']}/{row['slug']}"
            result = {'kind': row['kind'], 'slug': row['slug'], 'title': str(row['title'] or '')[:500],
                      'path': path, 'url': origin.rstrip('/') + path, 'historical_hits': hits,
                      'updated_at': updated.isoformat(), 'stale_days': (today - updated).days,
                      'popularity_basis': 'legacy_hits'}
            insort(best, ((-hits, updated, row['kind'], row['slug']), result), key=lambda entry: entry[0])
            if len(best) > options.limit:
                best.pop()
        response['results'] = [result for _, result in best]
        response['count'] = len(best)
        return response
