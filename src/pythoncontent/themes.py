"""Trusted, immutable presentation metadata; theme selection never reads content."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType


PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = PACKAGE_DIR / "templates"
THEME_IDS = frozenset({"editorial", "modern", "biog", "odssf"})


@dataclass(frozen=True)
class Theme:
    id: str
    version: str
    css_path: str
    templates: Path


def _theme(theme_id: str) -> Theme:
    template_dir = TEMPLATE_DIR / "themes" / theme_id
    # ODSSF retains the editorial design with its own publisher templates.
    style_id = "editorial" if theme_id == "odssf" else theme_id
    css_path = f"themes/{style_id}/site.css"
    # Include the shared fallback and behavior in the page-cache namespace as
    # well as the selected theme's own templates and compiled styles.
    paths = [PACKAGE_DIR / "static" / css_path]
    paths.extend(sorted((PACKAGE_DIR / "static").glob("*.js")))
    paths.extend(sorted(TEMPLATE_DIR.glob("*.html")))
    paths.extend(sorted(template_dir.rglob("*.html")))
    digest = sha256(theme_id.encode())
    for path in paths:
        digest.update(str(path.relative_to(PACKAGE_DIR)).encode())
        digest.update(path.read_bytes())
    return Theme(theme_id, digest.hexdigest()[:12], css_path, template_dir)


THEMES = MappingProxyType({theme_id: _theme(theme_id) for theme_id in sorted(THEME_IDS)})


def get_theme(theme_id: str) -> Theme:
    """Resolve only code-owned IDs; never interpret an ID as a file path."""
    if not isinstance(theme_id, str) or theme_id not in THEMES:
        raise ValueError("Unknown theme")
    return THEMES[theme_id]
