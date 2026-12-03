from pathlib import Path

import pytest

from app.config import Settings
from app.loaders import FastAPIDocsLoader, MarkdownFolderLoader, get_loader


def write(root: Path, relative: str, content: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_the_default_source_is_the_fastapi_docs():
    assert isinstance(get_loader(Settings()), FastAPIDocsLoader)


def test_folder_source_reads_the_configured_folder(tmp_path):
    loader = get_loader(Settings(docs_source="folder", docs_folder=tmp_path))
    assert isinstance(loader, MarkdownFolderLoader)
    assert loader.folder == tmp_path


def test_folder_source_without_a_folder_is_an_error():
    with pytest.raises(ValueError, match="SEMCACHE_DOCS_FOLDER"):
        get_loader(Settings(docs_source="folder"))


def test_unknown_source_is_an_error():
    with pytest.raises(ValueError, match="'fastapi' or 'folder'"):
        get_loader(Settings(docs_source="wikipedia"))


def test_folder_loader_reads_every_markdown_file(tmp_path):
    folder = tmp_path / "handbook"
    write(folder, "intro.md", "# Welcome\n\nHello.\n")
    write(folder, "guides/setup.md", "No heading here.\n")
    write(folder, "guides/logo.png", "not markdown")

    loader = MarkdownFolderLoader(folder)
    pages = loader.load_pages()

    assert loader.source_id == "folder-handbook"
    assert [page.path for page in pages] == ["guides/setup.md", "intro.md"]
    assert [page.title for page in pages] == ["guides/setup.md", "Welcome"]
    assert pages[1].text == "# Welcome\n\nHello.\n"
    assert pages[1].url == (folder / "intro.md").resolve().as_uri()


def test_folder_loader_rejects_a_missing_folder(tmp_path):
    with pytest.raises(FileNotFoundError, match="not found"):
        MarkdownFolderLoader(tmp_path / "nothing").load_pages()


def test_folder_loader_rejects_a_folder_without_markdown(tmp_path):
    with pytest.raises(ValueError, match="No .md files"):
        MarkdownFolderLoader(tmp_path).load_pages()
