from app.config import Settings
from app.loaders.base import Loader, Page
from app.loaders.fastapi_docs import FastAPIDocsLoader
from app.loaders.markdown_folder import MarkdownFolderLoader

__all__ = ["Loader", "Page", "FastAPIDocsLoader", "MarkdownFolderLoader", "get_loader"]


def get_loader(settings: Settings) -> Loader:
    if settings.docs_source == "fastapi":
        return FastAPIDocsLoader()
    if settings.docs_source == "folder":
        if settings.docs_folder is None:
            raise ValueError("SEMCACHE_DOCS_FOLDER must be set when SEMCACHE_DOCS_SOURCE is 'folder'")
        return MarkdownFolderLoader(settings.docs_folder)
    raise ValueError(
        f"Unknown SEMCACHE_DOCS_SOURCE {settings.docs_source!r}. Use 'fastapi' or 'folder'."
    )
