"""Theme-owned provider presence for cookie caching, never rendering switches."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SiteIntegrations:
    ads: bool = False
    analytics: bool = False

    @classmethod
    def for_theme(cls, theme: str):
        enabled = theme in {'biog', 'odssf'}
        return cls(ads=enabled, analytics=enabled)


DISABLED_INTEGRATIONS = SiteIntegrations()
