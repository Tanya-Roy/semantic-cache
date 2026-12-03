import io
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

import httpx

from app.config import PROJECT_ROOT
from app.loaders.base import Page, first_heading

# The docs are pinned to one release so that every run sees the same text.
DOCS_VERSION = "0.165.0"
ARCHIVE_URL = f"https://codeload.github.com/fastapi/fastapi/tar.gz/refs/tags/{DOCS_VERSION}"
SITE_URL = "https://fastapi.tiangolo.com/"
DEFAULT_DOCS_ROOT = PROJECT_ROOT / "data" / "fastapi-docs"

PAGES_DIR = PurePosixPath("docs/en/docs")
# Code includes such as ../../docs_src/x.py are written relative to this folder.
INCLUDE_BASE = PurePosixPath("docs/en")

EXCLUDED_DIRS = {
    "reference",  # placeholders that the site fills from docstrings at build time
}
EXCLUDED_PAGES = {
    "release-notes.md",  # changelog, larger than all other pages together
    "_llm-test.md",  # test file for the translation tooling, not on the site
    "agent-banner.md",  # snippet pasted into other pages
    "translation-banner.md",  # snippet pasted into other pages
    "fastapi-people.md",  # filled from data files at build time
    "external-links.md",  # filled from data files at build time
    "newsletter.md",  # only an embedded sign-up form
}

FENCE_LANGUAGES = {".py": "python", ".js": "javascript"}

FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
STYLE_BLOCK = re.compile(r"<style>.*?</style>", re.DOTALL)
CODE_INCLUDE = re.compile(r"^\s*\{\*\s*(?P<path>\S+)(?P<options>.*?)\*\}\s*$")
RAW_INCLUDE = re.compile(r"^\s*\{!>?\s*(?P<path>\S+?)\s*!\}\s*$")
INCLUDE_LINES = re.compile(r"ln\[([^\]]*)\]")
INCLUDE_TITLE = re.compile(r'title\["([^"]*)"\]')
ADMONITION_OPEN = re.compile(r"^\s*/{3,4}\s*(?P<kind>\w+)(?:\s*\|\s*(?P<title>.+?))?\s*$")
ADMONITION_CLOSE = re.compile(r"^\s*/{3,4}\s*$")
TEMPLATE_TAG = re.compile(r"^\s*\{%.*%\}\s*$")
MARKDOWN_LINK = re.compile(r"!?\[([^\]]+)\]\((?:[^()\s]|\([^()\s]*\))+\)")
TITLED_TAG = re.compile(r'<(dfn|abbr) title="([^"]*)">(.*?)</\1>')
HTML_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
INLINE_CODE = re.compile(r"(`[^`]+`)")


def _is_wanted(path: PurePosixPath) -> bool:
    if ".." in path.parts:
        return False
    return (
        (path.is_relative_to(PAGES_DIR) and path.suffix == ".md")
        or path.is_relative_to("docs_src")
        or (path.is_relative_to("fastapi") and path.suffix == ".py")
    )


def extract_archive(archive: BinaryIO, root: Path) -> int:
    count = 0
    with tarfile.open(fileobj=archive, mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            # GitHub wraps the whole repository in one folder, such as fastapi-0.165.0/.
            relative = PurePosixPath(*PurePosixPath(member.name).parts[1:])
            if not _is_wanted(relative):
                continue
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tar.extractfile(member).read())
            count += 1
    return count


def download_docs(root: Path = DEFAULT_DOCS_ROOT) -> bool:
    marker = root / "VERSION"
    if marker.exists():
        if marker.read_text(encoding="utf-8").strip() == DOCS_VERSION:
            return False
        shutil.rmtree(root)
    response = httpx.get(ARCHIVE_URL, follow_redirects=True, timeout=120)
    response.raise_for_status()
    extract_archive(io.BytesIO(response.content), root)
    # Written last, so an interrupted download is never mistaken for a complete one.
    marker.write_text(DOCS_VERSION, encoding="utf-8")
    return True


def page_url(path: str) -> str:
    without_suffix = path.removesuffix(".md")
    if without_suffix == "index":
        return SITE_URL
    return SITE_URL + without_suffix.removesuffix("/index") + "/"


def _select_lines(lines: list[str], spec: str) -> list[str]:
    selected: list[str] = []
    previous_end = None
    for part in spec.split(","):
        start, _, end = part.strip().partition(":")
        first, last = int(start), int(end or start)
        if previous_end is not None and first > previous_end + 1:
            selected.append("# ...")
        selected.extend(lines[first - 1 : last])
        previous_end = last
    return selected


def _read_include(root: Path, include_path: str) -> list[str]:
    target = (root / INCLUDE_BASE / include_path).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"include points outside the docs folder: {include_path}")
    if not target.is_file():
        raise FileNotFoundError(f"included file not found: {include_path}")
    return target.read_text(encoding="utf-8").splitlines()


def _code_block(root: Path, match: re.Match) -> list[str]:
    lines = _read_include(root, match["path"])
    options = match["options"]
    if line_spec := INCLUDE_LINES.search(options):
        lines = _select_lines(lines, line_spec[1])
    if title := INCLUDE_TITLE.search(options):
        lines = [f"# File: {title[1]}", *lines]
    suffix = Path(match["path"]).suffix
    language = FENCE_LANGUAGES.get(suffix, suffix.lstrip("."))
    return [f"```{language}", *lines, "```"]


def _clean_prose_line(line: str) -> str | None:
    if ADMONITION_CLOSE.match(line) or TEMPLATE_TAG.match(line):
        return None
    if opening := ADMONITION_OPEN.match(line):
        return (opening["title"] or opening["kind"].capitalize()) + ":"
    line = MARKDOWN_LINK.sub(r"\1", line)
    # A heading keeps only the visible word, so that it stays short.
    line = TITLED_TAG.sub(r"\3" if line.startswith("#") else r"\3 (\2)", line)
    parts = INLINE_CODE.split(line)
    parts[::2] = [HTML_TAG.sub("", part) for part in parts[::2]]
    return "".join(parts).rstrip()


def clean_markdown(text: str, root: Path) -> str:
    text = FRONT_MATTER.sub("", text)
    text = STYLE_BLOCK.sub("", text)
    text = HTML_COMMENT.sub("", text)

    cleaned: list[str] = []
    fence_language = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            info = stripped.strip("`").split()
            fence_language = (info[0].lower() if info else "") if fence_language is None else None
            cleaned.append(line)
        elif fence_language is not None:
            if include := RAW_INCLUDE.match(line):
                cleaned.extend(_read_include(root, include["path"]))
            elif fence_language == "console":
                cleaned.append(HTML_TAG.sub("", line))
            else:
                cleaned.append(line)
        elif include := CODE_INCLUDE.match(line):
            cleaned.extend(_code_block(root, include))
        elif (prose := _clean_prose_line(line)) is not None:
            # Removing tags leaves empty lines behind; keep at most one in a row.
            if prose or (cleaned and cleaned[-1]):
                cleaned.append(prose)

    return "\n".join(cleaned).strip() + "\n"


def load_pages(root: Path = DEFAULT_DOCS_ROOT) -> list[Page]:
    pages_dir = root / PAGES_DIR
    if not pages_dir.is_dir():
        raise FileNotFoundError(f"No docs found in {root}. Call download_docs() first.")
    pages = []
    for file in sorted(pages_dir.rglob("*.md")):
        path = file.relative_to(pages_dir).as_posix()
        if path in EXCLUDED_PAGES or path.split("/")[0] in EXCLUDED_DIRS:
            continue
        text = clean_markdown(file.read_text(encoding="utf-8"), root)
        pages.append(
            Page(path=path, url=page_url(path), title=first_heading(text, path), text=text)
        )
    return pages


class FastAPIDocsLoader:
    source_id = f"fastapi-{DOCS_VERSION}"

    def __init__(self, root: Path = DEFAULT_DOCS_ROOT):
        self.root = root

    def load_pages(self) -> list[Page]:
        download_docs(self.root)
        return load_pages(self.root)
