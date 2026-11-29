"""Themes present the same validated data without choosing application storage."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.datastructures import URL

from pythoncontent.mock_data import BIOGRAPHIES


def request_for(theme="editorial", path="/"):
    def url_for(name, **values):
        if name == "static":
            return URL("https://example.test/static/" + values["path"])
        if name == "biography":
            return URL("https://example.test/biography/" + values["slug"])
        return URL("https://example.test/" + name.replace("_", "/"))

    return SimpleNamespace(
        state=SimpleNamespace(theme=theme, tenant=SimpleNamespace(name="Example collection")),
        url=URL("https://example.test" + path), url_for=url_for,
    )


def test_theme_metadata_is_allowlisted_immutable_and_versioned():
    get_theme = import_module("pythoncontent.themes").get_theme
    for name in ("editorial", "modern", "biog"):
        theme = get_theme(name)
        assert theme.id == name
        assert theme.css_path == f"themes/{name}/site.css"
        assert len(theme.version) == 12
        assert int(theme.version, 16) >= 0
        with pytest.raises(FrozenInstanceError):
            theme.id = "other"
    for name in ("unknown", "../modern", "", None):
        with pytest.raises(ValueError, match="Unknown theme"):
            get_theme(name)


def test_same_document_and_context_identity_are_preserved_for_both_themes():
    renderer = import_module("pythoncontent.rendering").templates
    story = deepcopy(BIOGRAPHIES[0])
    original = deepcopy(story)
    context = {"story": story}
    rendered = []
    for theme in ("editorial", "modern", "biog"):
        response = renderer.TemplateResponse(request=request_for(theme), name="biography.html", context=context)
        assert response.context["story"] is story
        assert set(response.context) == {"story", "request", "site_theme"}
        assert response.context["site_theme"].id == theme
        assert f"/static/themes/{theme}/site.css?v=" in response.body.decode()
        assert story["name"] in response.body.decode()
        rendered.append(response.body)
    assert story == original
    assert context == {"story": story}
    assert rendered[0] != rendered[1]


@pytest.mark.parametrize("name", ["../base.html", "/base.html", "themes/modern/base.html", "shared/../base.html", "base.html\\x", "shared/base.html"])
def test_public_renderer_rejects_paths_outside_the_page_contract(name):
    renderer = import_module("pythoncontent.rendering").templates
    with pytest.raises(ValueError, match="template"):
        renderer.TemplateResponse(request=request_for(), name=name)


def test_unknown_request_theme_fails_closed():
    renderer = import_module("pythoncontent.rendering").templates
    with pytest.raises(ValueError, match="Unknown theme"):
        renderer.TemplateResponse(request=request_for("../../editorial"), name="not_found.html")


def test_shared_fallback_never_loads_another_themes_overrides():
    renderer = import_module("pythoncontent.rendering").templates
    response = renderer.TemplateResponse(request=request_for("modern"), name="not_found.html", status_code=404)
    assert response.status_code == 404
    assert 'data-theme="modern"' in response.body.decode()
    assert 'data-theme="editorial"' not in response.body.decode()
    assert "category_slug" in renderer.env.filters


def test_asset_versions_cover_theme_css_and_shared_behavior():
    themes = import_module("pythoncontent.themes")
    root = Path(themes.__file__).parent
    for name in ("editorial", "modern", "biog"):
        theme = themes.get_theme(name)
        assert (root / "static" / theme.css_path).is_file()
        assert (root / "templates" / "themes" / name / "base.html").is_file()
    assert themes.get_theme("editorial").version != themes.get_theme("modern").version


def test_theme_version_changes_with_css_templates_or_shared_javascript(tmp_path, monkeypatch):
    themes = import_module("pythoncontent.themes")
    template_dir = tmp_path / "templates"
    theme_dir = template_dir / "themes" / "modern"
    theme_dir.mkdir(parents=True)
    css_dir = tmp_path / "static" / "themes" / "modern"
    css_dir.mkdir(parents=True)
    paths = [css_dir / "site.css", tmp_path / "static" / "images.js",
             template_dir / "article.html", theme_dir / "base.html"]
    for path in paths:
        path.write_text("original", encoding="utf-8")
    monkeypatch.setattr(themes, "PACKAGE_DIR", tmp_path)
    monkeypatch.setattr(themes, "TEMPLATE_DIR", template_dir)
    original = themes._theme("modern").version
    for path in paths:
        path.write_text("changed", encoding="utf-8")
        assert themes._theme("modern").version != original
        path.write_text("original", encoding="utf-8")


def test_renderer_exposes_only_public_presentation_metadata_and_never_queries_storage():
    renderer = import_module("pythoncontent.rendering").templates

    class ForbiddenStorage:
        def __getattr__(self, name):
            raise AssertionError("Rendering must not query storage")

    request = request_for("modern")
    request.state.database = ForbiddenStorage()
    request.state.tenant.database_password = "do-not-expose"
    response = renderer.TemplateResponse(request=request, name="not_found.html")
    assert set(vars(response.context["site_theme"])) == {"id", "version", "css_path", "name"}
    assert "do-not-expose" not in response.body.decode()
