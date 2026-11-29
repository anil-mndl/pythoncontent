"""One request-scoped rendering facade over prebuilt theme environments."""

from dataclasses import dataclass
import re
from typing import Any

from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, PrefixLoader, select_autoescape

from pythoncontent.catalog import category_slug
from pythoncontent.themes import TEMPLATE_DIR, THEMES, get_theme


@dataclass(frozen=True)
class SiteTheme:
    """Public presentation context, separate from validated document data."""

    id: str
    version: str
    css_path: str
    name: str


class ThemeRenderer:
    def __init__(self):
        self._renderers = {}
        for theme_id, theme in THEMES.items():
            shared = FileSystemLoader(TEMPLATE_DIR)
            environment = Environment(
                loader=ChoiceLoader([
                    FileSystemLoader(theme.templates),
                    PrefixLoader({"shared": shared}),
                    shared,
                ]),
                autoescape=select_autoescape(["html", "xml"]),
            )
            environment.filters["category_slug"] = category_slug
            self._renderers[theme_id] = Jinja2Templates(env=environment)
        # Compatibility for existing filter introspection. Request handling
        # always picks a separate environment rather than changing this loader.
        self.env = self._renderers["editorial"].env

    def TemplateResponse(self, request, name: str, context: dict[str, Any] | None = None,
                         status_code: int = 200, **kwargs):
        if not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9_]+\.html", name) is None:
            raise ValueError("Invalid page template name")
        state = getattr(request, "state", None)
        tenant = getattr(state, "tenant", None)
        theme = get_theme(getattr(state, "theme", getattr(tenant, "theme", "editorial")))
        data = dict(context or {})
        data["request"] = request
        data["site_theme"] = SiteTheme(theme.id, theme.version, theme.css_path,
                                       getattr(tenant, "name", "pythoncontent"))
        return self._renderers[theme.id].TemplateResponse(
            request=request, name=name, context=data, status_code=status_code, **kwargs,
        )


templates = ThemeRenderer()


def render_page(request, template_name: str, context: dict[str, Any] | None = None,
                status_code: int = 200, **kwargs):
    return templates.TemplateResponse(request=request, name=template_name, context=context,
                                      status_code=status_code, **kwargs)
