"""The README's links, images and commands work (issue #536).

Reads the front-door pages only, offline. Images and links may be Markdown or
HTML (``<img src>``, ``<a href>``). Reference-style links and images and
``srcset`` are refused; this is not a full Markdown parser, so keep links plain.
"""

import pathlib
import posixpath
import re
import shlex
import subprocess
from html.parser import HTMLParser

import pytest

from streetscape_metadata_tracker import cli
from streetscape_metadata_tracker.config import CREDENTIAL_FREE_CHANNELS

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PAGES = ("README.md", "CONTRIBUTING.md", "docs/usage.md")
_MIN_IMAGES = 4
_MAX_IMAGE_BYTES = 400_000

_FENCE = re.compile(r"^```.*?^```[ \t]*$", re.M | re.S)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_TARGET = r"\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)"
_IMAGE = re.compile(r"!\[([^\]]*)\]" + _TARGET)
_LINK = re.compile(r"(?<!!)\[[^\]]*\]" + _TARGET)
# Forms this module cannot follow: reference-style links and images, and srcset.
_UNSEEN = re.compile(r"^\s*\[[^\]]+\]:\s|\]\[|srcset", re.M | re.I)


class _Html(HTMLParser):
    """Collect (src, alt) from <img> and href from <a>."""

    def __init__(self, text):
        super().__init__()
        self.images, self.links = [], []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "img":
            self.images.append((attrs.get("src") or "", attrs.get("alt") or ""))
        elif attrs.get("href"):
            self.links.append(attrs["href"])


def _read(page):
    path = _ROOT / page
    assert path.is_file(), f"{page} is missing"
    return path.read_text(encoding="utf-8")


def _prose(page):
    """The page without its code, where link syntax is only text."""
    return _INLINE_CODE.sub("`code`", _FENCE.sub("", _read(page)))


def _images(page):
    """Every (target, alt) on the page."""
    prose = _prose(page)
    found = [(target, alt) for alt, target in _IMAGE.findall(prose)]
    return found + _Html(prose).images


def _links(page):
    """Every link target on the page, including links wrapped around an image."""
    prose = _prose(page)
    return _LINK.findall(_IMAGE.sub("image", prose)) + _Html(prose).links


def _is_local(target):
    return not re.match(r"[a-z][a-z0-9+.-]*:|//", target, re.I)


def _tracked(*patterns):
    out = subprocess.run(
        ["git", "ls-files", *patterns], cwd=_ROOT, capture_output=True, text=True, check=True
    )
    return out.stdout.splitlines()


def _anchors(page):
    """The ids GitHub gives the page's headings."""
    seen, anchors = {}, set()
    for heading in re.findall(r"^#{1,6}[ \t]+(.+?)[ \t#]*$", _FENCE.sub("", _read(page)), re.M):
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        anchors.add(f"{slug}-{n}" if n else slug)
    return anchors


def _problem(page, target):
    """Why a local link target is broken, or None. Case matters, as on GitHub."""
    path, _, anchor = target.partition("#")
    if not path and not anchor:
        return f"{page}: {target!r} points nowhere"
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(page), path)) if path else page
    files = _tracked()
    is_dir = any(f.startswith(f"{resolved}/") for f in files)
    if not (resolved in files or is_dir) or not (_ROOT / resolved).exists():
        return f"{page}: {target} is not a tracked file"
    if anchor and (not resolved.endswith(".md") or anchor not in _anchors(resolved)):
        return f"{page}: {target} names no heading"
    return None


def _tracker_commands(page):
    """argv of every `python streetscape_tracker.py ...` line in the code blocks."""
    commands = []
    for block in _FENCE.findall(_read(page)):
        for line in block.replace("\\\n", " ").splitlines():
            words = shlex.split(line, comments=True) if "streetscape_tracker.py" in line else []
            if "streetscape_tracker.py" in words:
                commands.append(words[words.index("streetscape_tracker.py") :])
    return commands


def _parse(monkeypatch, argv):
    monkeypatch.setattr("sys.argv", argv)
    try:
        return cli.parse_args()
    except SystemExit:
        pytest.fail(f"the CLI refuses: {shlex.join(argv)}")


@pytest.mark.parametrize("page", _PAGES)
def test_every_local_link_and_image_resolves(page):
    targets = _links(page) + [target for target, _ in _images(page)]
    assert targets, f"found no links in {page}: has the parser gone blind?"
    problems = [_problem(page, t) for t in targets if _is_local(t)]
    assert [p for p in problems if p] == []


@pytest.mark.parametrize("page", _PAGES)
def test_every_link_and_image_is_in_a_form_this_module_reads(page):
    prose = _prose(page)
    assert _UNSEEN.findall(prose) == []
    markers = len(re.findall(r"!\[|<img\b", prose, re.I))
    assert markers == len(_images(page))


def test_links_into_these_pages_from_any_doc_name_a_real_heading():
    """A heading that is renamed or moved breaks links nobody is looking at."""
    problems = []
    for page in _tracked("*.md"):
        for target in _links(page):
            path, _, anchor = target.partition("#")
            if not (_is_local(target) and anchor and path):
                continue
            if posixpath.normpath(posixpath.join(posixpath.dirname(page), path)) in _PAGES:
                problems.append(_problem(page, target))
    assert [p for p in problems if p] == []


def test_the_readme_shows_images_with_alt_text_and_a_sane_size():
    local = [(target, alt) for target, alt in _images("README.md") if _is_local(target)]
    assert len(local) >= _MIN_IMAGES
    assert [target for target, alt in _images("README.md") if not alt.strip()] == []
    sizes = {target: (_ROOT / target).stat().st_size for target, _ in local}
    assert {t: n for t, n in sizes.items() if n > _MAX_IMAGE_BYTES} == {}


def test_the_readmes_first_command_needs_no_api_key(monkeypatch):
    """A newcomer pastes the first command before reading about keys."""
    commands = _tracker_commands("README.md")
    assert commands, "the README never runs streetscape_tracker.py"
    providers = set(_parse(monkeypatch, commands[0]).provider)
    assert providers <= CREDENTIAL_FREE_CHANNELS


@pytest.mark.parametrize("page", ("README.md", "docs/usage.md"))
def test_every_tracker_command_parses(monkeypatch, page):
    commands = _tracker_commands(page)
    assert commands, f"{page} never runs streetscape_tracker.py"
    for argv in commands:
        _parse(monkeypatch, argv)
