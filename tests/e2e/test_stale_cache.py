"""A returning visitor's browser mixes cached files with new ones (issue #526).

The web server sends no cache lifetime, so a browser guesses one per file. These
tests use the browser's real HTTP cache, so nothing here may be a Playwright
route: one route turns that cache off.
"""

import http.server
import os
import re
import threading

import pytest

pytest.importorskip("pytest_playwright")
from playwright.sync_api import expect  # noqa: E402

from tests.e2e.test_smoke import ALPHA_LATEST, FIXTURE_DIR, WWW_DIR  # noqa: E402

pytestmark = pytest.mark.e2e

# What says that a page has drawn its data.
PAGES = {
    "index.html": "#map-panel #map-panel-toggle",
    f"city.html?file={ALPHA_LATEST}": ".leaflet-control-layers label",
    "grid.html": "tbody tr:visible",
    "streets.html": "tbody tr:visible",
    "driving.html": "tbody tr:visible",
}

LOADS_MS = 20_000  # two loads, with the libraries from their own servers


def _scripts(page):
    with open(os.path.join(WWW_DIR, page.split("?")[0]), encoding="utf-8") as f:
        return re.findall(r'src="(js/[^"?]+)', f.read())


CASES = [
    (page, script)
    for page in PAGES
    for script in _scripts(page)
    if script != "js/map-panel.js"  # the cached page does not name it
]


class _Site:
    """The site before a deploy, then after it.

    Before, every page names build 529, the map pages have no map-panel files,
    and every script but the ones in ``replaced`` breaks what is new. What is in
    ``replaced`` is not cached, so a later visit fetches it.
    """

    def __init__(self, replaced=()):
        self.replaced = set(replaced)
        self.deployed = False
        self.html_stays_old = False
        self.html_fails = False
        self.served = []
        site = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = site.answer(self.path.split("?")[0].lstrip("/"))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass  # the page was reloaded meanwhile

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def answer(self, path):
        data = path.startswith("data/")
        file = os.path.join(FIXTURE_DIR, path[5:]) if data else os.path.join(WWW_DIR, path)
        if not os.path.isfile(file):
            return 404, {}, b""
        with open(file, "rb") as f:
            body = f.read()
        if data:
            return 200, {"Content-Type": "application/gzip"}, body
        kind = path.rsplit(".", 1)[-1]
        types = {"html": "text/html; charset=utf-8", "js": "text/javascript", "css": "text/css"}
        headers = {"Content-Type": types.get(kind, "application/octet-stream")}
        if path.endswith("streetscape-utils.js"):
            body, n = re.subn(rb'"https://[^"]+/streetscape-tracker/data/"', b'"/data/"', body)
            assert n == 1
        if kind == "html":
            self.served.append(path)
            if self.deployed and self.html_fails:
                return 503, {}, b""
        if not self.deployed or (kind == "html" and self.html_stays_old):
            if kind == "html":
                body = re.sub(rb"\?v=\d+", b"?v=529", body)
                body = re.sub(rb"\n[^\n]*/map-panel\.(css|js)[^\n]*", b"", body)
            elif kind == "js":
                body = b""
        if not self.deployed:
            cache = "no-store" if path in self.replaced else "max-age=99999"
            headers["Cache-Control"] = cache
        return 200, headers, body


@pytest.fixture
def visit_twice(browser):
    """Return ``go(site, page)``: the page as a visitor from before the deploy sees it."""
    opened = []

    def go(site, page, tab_name=None):
        context = browser.new_context()
        opened.append((context, site))
        before = context.new_page()
        before.goto(site.url + page)
        before.wait_for_load_state("networkidle")
        before.close()
        site.deployed, site.served = True, []
        after = context.new_page()
        if tab_name:
            after.goto(site.url + "css/city.css")
            after.evaluate("(name) => { window.name = name; }", tab_name)
        after.goto(site.url + page)
        return after

    yield go
    for context, site in opened:
        context.close()
        site.server.shutdown()


_ALL_OF_ONE_BUILD = """() => [...document.scripts]
  .filter((s) => s.src.startsWith(location.origin)).every((s) => !s.src.endsWith("?v=529"))"""


@pytest.mark.parametrize("page, script", CASES)
def test_one_new_script_on_a_cached_page_brings_the_rest(visit_twice, page, script):
    site = _Site(replaced=[script])
    tab = visit_twice(site, page)
    tab.wait_for_function(_ALL_OF_ONE_BUILD, timeout=LOADS_MS)
    expect(tab.locator(PAGES[page]).first).to_be_visible(timeout=LOADS_MS)
    assert len(site.served) <= 2, "asked for past the cache, and by the one reload"
    expect(tab.get_by_role("alert").filter(has_text="updated")).to_have_count(0)


@pytest.mark.parametrize("page", PAGES)
def test_a_page_that_stays_old_says_so_and_stops(visit_twice, page):
    site = _Site(replaced=_scripts(page))
    site.html_stays_old = True
    tab = visit_twice(site, page)
    message = tab.get_by_role("alert").filter(has_text="Please reload it")
    expect(message).to_be_visible(timeout=LOADS_MS)
    tab.wait_for_timeout(700)
    assert len(site.served) <= 2
    # A reload by hand tries once more: itself, past the cache, and again.
    site.served.clear()
    tab.reload()
    expect(message).to_be_visible(timeout=LOADS_MS)
    assert len(site.served) == 3
    # And once the site is as it should be, it works.
    site.html_stays_old = False
    tab.reload()
    expect(tab.locator(PAGES[page]).first).to_be_visible(timeout=LOADS_MS)
    expect(message).to_have_count(0)


def test_a_tab_that_was_refreshed_once_can_be_again(visit_twice):
    """Its name still says so, perhaps since the deploy before this one."""
    site = _Site(replaced=["js/grid.js"])
    tab = visit_twice(site, "grid.html", tab_name="refreshed /grid.html")
    tab.wait_for_function(_ALL_OF_ONE_BUILD, timeout=LOADS_MS)
    expect(tab.locator(PAGES["grid.html"]).first).to_be_visible(timeout=LOADS_MS)


def test_a_page_the_server_cannot_give_says_so(visit_twice):
    site = _Site(replaced=["js/grid.js"])
    site.html_fails = True
    tab = visit_twice(site, "grid.html")
    expect(tab.get_by_role("alert").filter(has_text="Please reload it")).to_be_visible(
        timeout=LOADS_MS
    )
    assert site.served == ["grid.html"], "no reload into an error page"


@pytest.mark.parametrize("name", ["index", "city"])
def test_a_new_stylesheet_alone_can_only_say_so(visit_twice, name):
    """The old map page runs no new script then, and looks wrong."""
    site = _Site(replaced=[f"css/{name}.css"])
    tab = visit_twice(site, next(p for p in PAGES if p.startswith(name)))
    tab.wait_for_timeout(3300)
    said = tab.evaluate("""() => {
      const s = getComputedStyle(document.body, "::after");
      return [s.content, s.visibility];
    }""")
    assert "Please reload it" in said[0] and said[1] == "visible"
    tab.reload()
    expect(tab.locator("#map-panel")).to_be_visible(timeout=LOADS_MS)
    assert tab.evaluate("() => getComputedStyle(document.body, '::after').content") == "none"
