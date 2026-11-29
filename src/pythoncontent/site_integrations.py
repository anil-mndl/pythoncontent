"""Immutable, opt-in advertising and analytics configured only by operators."""

from collections.abc import Mapping
from dataclasses import dataclass, field

MAX_CODE_BYTES = 128 * 1024


def _enabled(environ: Mapping[str, str], variable: str) -> bool:
    value = environ.get(variable, 'false').strip().lower()
    if value in {'true', '1', 'yes', 'on'}:
        return True
    if value in {'false', '0', 'no', 'off', ''}:
        return False
    raise ValueError(f'Invalid {variable}; use true or false')


@dataclass(frozen=True)
class IntegrationCode:
    enabled: bool = False
    head_code: str = field(default='', repr=False)
    body_code: str = field(default='', repr=False)

    @classmethod
    def from_environment(cls, prefix: str, environ: Mapping[str, str]):
        enabled = _enabled(environ, prefix + '_ENABLED')
        codes = {}
        for location in ('head', 'body'):
            variable = prefix + '_' + location.upper() + '_CODE'
            code = environ.get(variable, '').strip()
            if len(code.encode('utf-8')) > MAX_CODE_BYTES:
                raise ValueError(f'{variable} exceeds the code size limit')
            codes[location + '_code'] = code
        if enabled and not any(codes.values()):
            raise ValueError(f'{prefix} requires HEAD_CODE or BODY_CODE when enabled')
        return cls(enabled=enabled, **codes)


@dataclass(frozen=True)
class SiteIntegrations:
    ads: IntegrationCode = IntegrationCode()
    analytics: IntegrationCode = IntegrationCode()

    @classmethod
    def from_environment(cls, prefix: str, environ: Mapping[str, str]):
        return cls(ads=IntegrationCode.from_environment(prefix + '_ADS', environ),
                   analytics=IntegrationCode.from_environment(prefix + '_ANALYTICS', environ))


DISABLED_INTEGRATIONS = SiteIntegrations()
