"""The front end's design tokens stay the one source of its look (issue #526).

These run in the blocking suite; the layout itself is checked in a browser by
``tests/e2e/test_responsive.py``, whose CI job is advisory. The rules are in
``docs/design-guide.md``.
"""

import json
import re
from pathlib import Path

import pytest

from scripts import measure_www_layout

_WWW = Path(__file__).resolve().parents[1] / "www"
_SHARED = _WWW / "css" / "streetscape-shared.css"
# Stylesheets whose colours are all tokens; the table pages' sheets join when those
# pages are redesigned.
_TOKEN_ONLY = ["city.css", "index.css", "map-panel.css", "streetscape-shared.css"]
_PAGES = sorted(p.name for p in _WWW.glob("*.html"))


def _css(path):
    return re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)


def _outside_root(css):
    return re.sub(r":root\s*\{[^}]*\}", "", css)


def test_the_token_block_is_what_the_hex_check_skips():
    css = _css(_SHARED)
    assert "--surface:" in css and "--surface:" not in _outside_root(css)


@pytest.mark.parametrize("name", _TOKEN_ONLY)
def test_no_raw_colour_outside_the_tokens(name):
    css = _outside_root(_css(_WWW / "css" / name))
    assert "var(--" in css
    assert re.findall(r"#[0-9a-fA-F]{3,8}\b(?=[^{}]*[;}])", css) == []
    assert re.findall(r"\b(?:rgba?|hsla?|oklch|oklab)\(", css) == []


def test_every_token_used_is_defined_and_every_token_defined_is_used():
    """A typo in ``var(--x)`` is silent: the declaration is just dropped."""
    css = "\n".join(_css(p) for p in sorted((_WWW / "css").glob("*.css")))
    scripts = "\n".join(p.read_text(encoding="utf-8") for p in (_WWW / "js").glob("*.js"))
    pages = "\n".join((_WWW / p).read_text(encoding="utf-8") for p in _PAGES)
    everything = css + scripts + pages
    defined = set(re.findall(r"(?<![\w-])(--[a-z][\w-]*)\s*:", everything))
    defined |= set(re.findall(r"""setProperty\(\s*["'](--[\w-]+)""", scripts))
    used = set(re.findall(r"var\((--[\w-]+)", everything))
    assert used - defined == set()
    shared_tokens = set(re.findall(r"(?<![\w-])(--[a-z][\w-]*)\s*:", _css(_SHARED)))
    used |= set(re.findall(r"""["'](--[\w-]+)["']""", scripts))
    assert shared_tokens - used == set()


@pytest.mark.parametrize("page", _PAGES)
def test_a_page_can_always_be_zoomed(page):
    html = (_WWW / page).read_text(encoding="utf-8")
    viewport = re.search(r'<meta name="viewport" content="([^"]*)"', html).group(1)
    # The insets of a notched phone are zero unless the last value is spelled right.
    assert viewport == "width=device-width, initial-scale=1, viewport-fit=cover"


def test_the_fonts_are_served_from_here_with_their_licence():
    css = _SHARED.read_text(encoding="utf-8")
    files = re.findall(r'url\("?\.\./fonts/([^")]+)"?\)', css)
    assert len(files) == 2
    for name in [*files, "OFL.txt"]:
        assert (_WWW / "fonts" / name).stat().st_size > 1000, name


def test_the_panel_s_script_and_stylesheets_agree_on_the_breakpoints():
    """The script moves the charts and sets defaults at the sizes the CSS lays out."""
    js = (_WWW / "js" / "map-panel.js").read_text(encoding="utf-8")
    css = _css(_WWW / "css" / "map-panel.css")
    assert '["sheet", "(width <= 700px)"]' in js and "@media (width <= 700px)" in css
    assert '["short", "(height <= 500px)"]' in js and '["side", "(width < 1100px)"]' in js
    assert "@media (width >= 1100px) and (height > 500px)" in _css(_WWW / "css" / "index.css")
    js = (_WWW / "js" / "index.js").read_text(encoding="utf-8")
    tone = re.search(r'MAP_SURFACE_COLOR = "(#\w+)"', js).group(1)
    assert f"--map-surface: {tone};" in css + _css(_SHARED)


def test_the_layout_record_covers_the_window_sizes_the_guide_names():
    root = _WWW.parent
    record = json.loads(
        (root / "docs/experiments/www-responsive-layout_metrics.json").read_text(encoding="utf-8")
    )
    sizes = [f"{w}x{h}" for w, h, _ in measure_www_layout.VIEWPORTS]
    guide = (root / "docs" / "design-guide.md").read_text(encoding="utf-8")
    assert re.findall(r"\b\d{3,4}x\d{3,4}\b", guide) == sizes
    for version in ("before", "after"):
        for page in ("index", *measure_www_layout.TABLE_PAGES):
            assert list(record[version][page]) == sizes
    city = json.loads(
        (root / "docs/experiments/www-responsive-layout_city.json").read_text(encoding="utf-8")
    )
    for version in ("before", "after"):
        for name in measure_www_layout.CITY_RUNS:
            assert list(city[version][name]) == sizes


def _build():
    """The one number every page asks for its files by."""
    return re.search(r"index\.js\?v=(\d+)", (_WWW / "index.html").read_text("utf-8")).group(1)


@pytest.mark.parametrize("page", _PAGES)
def test_a_page_asks_for_one_version_of_all_its_files(page):
    html = (_WWW / page).read_text(encoding="utf-8")
    files = re.findall(r'(?:href|src)="((?:css|js)/[^"]+)"', html)
    assert len(files) >= 5
    assert {f.partition("?v=")[2] for f in files} == {_build()}


@pytest.mark.parametrize(
    "script", sorted(p.name for p in (_WWW / "js").glob("*.js") if p.name != "refresh-page.js")
)
def test_a_script_checks_its_page_s_build_before_anything_else(script):
    """Any of them may be the only new file on a cached page."""
    js = (_WWW / "js" / script).read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|^\s*//[^\n]*$", "", js, flags=re.S | re.M).lstrip()
    assert code.startswith(
        f"""if (globalThis.document?.currentScript?.src.endsWith("?v={_build()}") === false) {{
  document.head.append(Object.assign(document.createElement("script"),
    {{ src: "js/refresh-page.js?v={_build()}" }}));
}}"""
    )


@pytest.mark.parametrize("name", _TOKEN_ONLY)
def test_hover_styles_are_only_for_a_pointer_that_can_leave(name):
    """On a touch screen ``:hover`` stays on what was tapped."""
    css = _css(_WWW / "css" / name)
    inside = re.findall(r"@media \(hover: hover\) \{((?:[^{}]*\{[^{}]*\})*)\s*\}", css)
    assert css.count(":hover") == sum(block.count(":hover") for block in inside) > 0
