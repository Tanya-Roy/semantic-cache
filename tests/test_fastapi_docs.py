import io
import tarfile
from pathlib import Path

import httpx
import pytest

from app.loaders import fastapi_docs as docs
from app.loaders.fastapi_docs import (
    FastAPIDocsLoader,
    clean_markdown,
    download_docs,
    extract_archive,
    load_pages,
    page_url,
)


def make_archive(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def write(root: Path, relative: str, content: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    write(tmp_path, "docs_src/demo/tutorial001.py", "line1\nline2\nline3\nline4\nline5\nline6\n")
    write(tmp_path, "docs_src/demo/page.html", "<h1>{{ id }}</h1>\n")
    return tmp_path


def test_extract_keeps_only_docs_and_code_examples(tmp_path):
    archive = make_archive(
        {
            "fastapi-1.0/docs/en/docs/tutorial/intro.md": "# Intro",
            "fastapi-1.0/docs/en/docs/img/logo.png": "binary",
            "fastapi-1.0/docs/de/docs/index.md": "# Hallo",
            "fastapi-1.0/docs_src/demo/tutorial001.py": "print(1)",
            "fastapi-1.0/fastapi/openapi/docs.py": "x = 1",
            "fastapi-1.0/tests/test_app.py": "assert True",
        }
    )
    count = extract_archive(io.BytesIO(archive), tmp_path)
    found = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert count == 3
    assert found == [
        "docs/en/docs/tutorial/intro.md",
        "docs_src/demo/tutorial001.py",
        "fastapi/openapi/docs.py",
    ]


def test_extract_ignores_paths_that_climb_out_of_the_folder(tmp_path):
    root = tmp_path / "docs"
    archive = make_archive({"fastapi-1.0/docs_src/../../escaped.py": "bad"})
    assert extract_archive(io.BytesIO(archive), root) == 0
    assert not (tmp_path / "escaped.py").exists()


def test_download_fetches_once_then_reuses_the_local_copy(tmp_path, monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        archive = make_archive({"fastapi-1.0/docs/en/docs/index.md": "# FastAPI"})
        return httpx.Response(200, content=archive, request=httpx.Request("GET", url))

    monkeypatch.setattr(docs.httpx, "get", fake_get)
    assert download_docs(tmp_path) is True
    assert download_docs(tmp_path) is False
    assert calls == [docs.ARCHIVE_URL]
    assert (tmp_path / "docs/en/docs/index.md").read_text(encoding="utf-8") == "# FastAPI"


def test_download_replaces_a_copy_of_another_version(tmp_path, monkeypatch):
    write(tmp_path, "VERSION", "0.0.1")
    write(tmp_path, "docs/en/docs/old-page.md", "# Old")

    def fake_get(url, **kwargs):
        archive = make_archive({"fastapi-1.0/docs/en/docs/index.md": "# FastAPI"})
        return httpx.Response(200, content=archive, request=httpx.Request("GET", url))

    monkeypatch.setattr(docs.httpx, "get", fake_get)
    assert download_docs(tmp_path) is True
    assert not (tmp_path / "docs/en/docs/old-page.md").exists()
    assert (tmp_path / "VERSION").read_text(encoding="utf-8") == docs.DOCS_VERSION


def test_code_include_becomes_a_code_block(root):
    text = "Before\n\n{* ../../docs_src/demo/tutorial001.py hl[2] *}\n\nAfter\n"
    assert clean_markdown(text, root) == (
        "Before\n\n```python\nline1\nline2\nline3\nline4\nline5\nline6\n```\n\nAfter\n"
    )


def test_code_include_can_select_lines(root):
    text = "{* ../../docs_src/demo/tutorial001.py ln[1:2,5,6] hl[1] *}\n"
    assert clean_markdown(text, root) == "```python\nline1\nline2\n# ...\nline5\nline6\n```\n"


def test_code_include_shows_its_file_title(root):
    text = '{* ../../docs_src/demo/tutorial001.py ln[1] title["app/main.py"] *}\n'
    assert clean_markdown(text, root) == "```python\n# File: app/main.py\nline1\n```\n"


def test_raw_include_inside_a_code_block_is_left_untouched(root):
    text = "```jinja\n{!../../docs_src/demo/page.html!}\n```\n"
    assert clean_markdown(text, root) == "```jinja\n<h1>{{ id }}</h1>\n```\n"


def test_missing_include_is_an_error(root):
    with pytest.raises(FileNotFoundError, match="nothing.py"):
        clean_markdown("{* ../../docs_src/nothing.py *}\n", root)


def test_include_outside_the_docs_folder_is_an_error(root):
    with pytest.raises(ValueError, match="outside"):
        clean_markdown("{* ../../../secret.py *}\n", root)


def test_front_matter_comments_and_template_lines_are_removed(root):
    text = (
        "---\ninclude_yaml:\n  sponsors: data/sponsors.yml\n---\n\n"
        "# FastAPI { #fastapi }\n\n<!-- sponsors -->\n{% for s in sponsors %}\nText\n"
    )
    assert clean_markdown(text, root) == "# FastAPI { #fastapi }\n\nText\n"


def test_admonition_markers_become_labels(root):
    text = "/// tip\n\nUse types.\n\n///\n\n/// note | Technical Details\n\nMore.\n\n///\n"
    assert clean_markdown(text, root) == "Tip:\n\nUse types.\n\nTechnical Details:\n\nMore.\n"


def test_links_keep_only_their_text(root):
    text = "Read [the tutorial](../tutorial/index.md) and [`Depends`](https://x.y/a_(b)).\n"
    assert clean_markdown(text, root) == "Read the tutorial and `Depends`.\n"


def test_definitions_are_written_out_in_prose_but_not_in_headings(root):
    text = '## Data <dfn title="also known as: parsing">conversion</dfn>\n\nAn <abbr title="Enumeration">`Enum`</abbr>.\n'
    assert clean_markdown(text, root) == "## Data conversion\n\nAn `Enum` (Enumeration).\n"


def test_html_tags_are_removed_from_prose_but_not_from_code(root):
    text = (
        '<div class="termy">\n\nUse a `<form>` tag <b>here</b>.\n\n'
        "```console\n$ <font color=\"#4E9A06\">fastapi</font> dev\n```\n\n"
        "```html\n<form></form>\n```\n"
    )
    assert clean_markdown(text, root) == (
        "Use a `<form>` tag here.\n\n```console\n$ fastapi dev\n```\n\n```html\n<form></form>\n```\n"
    )


def test_code_blocks_are_kept_exactly_as_written(root):
    text = "```python\n# [not a link](x)\n/// tip\n\n\n<b>x</b>\n```\n"
    assert clean_markdown(text, root) == text


def test_repeated_empty_lines_in_prose_are_collapsed(root):
    assert clean_markdown("One\n\n\n<div>\n\n</div>\n\nTwo\n", root) == "One\n\nTwo\n"


@pytest.mark.parametrize(
    "path, url",
    [
        ("index.md", "https://fastapi.tiangolo.com/"),
        ("async.md", "https://fastapi.tiangolo.com/async/"),
        ("tutorial/index.md", "https://fastapi.tiangolo.com/tutorial/"),
        ("tutorial/path-params.md", "https://fastapi.tiangolo.com/tutorial/path-params/"),
    ],
)
def test_page_url(path, url):
    assert page_url(path) == url


def test_load_pages_skips_excluded_pages_and_fills_in_the_fields(root):
    write(root, "docs/en/docs/tutorial/path-params.md", "# Path Parameters { #path-parameters }\n\nText.\n")
    write(root, "docs/en/docs/index.md", "# FastAPI\n")
    write(root, "docs/en/docs/release-notes.md", "# Release Notes\n")
    write(root, "docs/en/docs/reference/fastapi.md", "# FastAPI class\n")

    pages = load_pages(root)

    assert [page.path for page in pages] == ["index.md", "tutorial/path-params.md"]
    assert pages[1].title == "Path Parameters"
    assert pages[1].url == "https://fastapi.tiangolo.com/tutorial/path-params/"
    assert pages[1].text == "# Path Parameters { #path-parameters }\n\nText.\n"


def test_load_pages_explains_what_to_do_when_nothing_is_downloaded(tmp_path):
    with pytest.raises(FileNotFoundError, match="download_docs"):
        load_pages(tmp_path)


def test_loader_downloads_when_needed_and_returns_pages(tmp_path, monkeypatch):
    def fake_get(url, **kwargs):
        archive = make_archive({"fastapi-1.0/docs/en/docs/index.md": "# FastAPI\n\nHello.\n"})
        return httpx.Response(200, content=archive, request=httpx.Request("GET", url))

    monkeypatch.setattr(docs.httpx, "get", fake_get)
    loader = FastAPIDocsLoader(tmp_path)

    assert loader.source_id == f"fastapi-{docs.DOCS_VERSION}"
    assert [page.title for page in loader.load_pages()] == ["FastAPI"]
