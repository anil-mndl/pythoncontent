"""Resolve old Laravel fact URLs without changing current canonical identities."""

from collections import defaultdict
import json
from pathlib import Path
import re

from pythoncontent.catalog import category_slug


# Match Stringy's ordered replacements, including its first-match behavior for
# characters present in more than one group. No PHP dependency is needed at run time.
_ASCII = {}
for replacement, characters in json.loads(Path(__file__).with_name('legacy_ascii.json').read_text())['replacements'].items():
    for character in characters:
        _ASCII.setdefault(ord(character), replacement)


def legacy_fact_slug(value: str) -> str:
    """Laravel 5 Str::slug(value, '_'), using the original Stringy ASCII table."""
    value = re.sub(r'[^\x20-\x7e]', '', value.translate(_ASCII))
    value = re.sub(r'[^_a-z0-9\s]+', '', value.lower().replace('-', '_'))
    return re.sub(r'[_\s]+', '_', value).strip('_')


class FactAliases:
    """Map unambiguous old spellings to public canonical fact values."""

    def __init__(self, values):
        self._canonical = set()
        candidates = defaultdict(set)
        for key, text in values:
            canonical = category_slug(text)
            self._canonical.add((key, canonical))
            # Also retain the existing whitespace-only compatibility behavior.
            for alias in {legacy_fact_slug(text), re.sub(r'\s+', '_', text).casefold()}:
                if alias:
                    candidates[key, alias].add(canonical)
        self._aliases = {identity: next(iter(targets)) for identity, targets in candidates.items()
                         if len(targets) == 1}

    def get(self, key, value):
        identity = (key, value)
        return None if identity in self._canonical else self._aliases.get(identity)
