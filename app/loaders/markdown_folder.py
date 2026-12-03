from pathlib import Path

from app.loaders.base import Page, first_heading


class MarkdownFolderLoader:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.source_id = f"folder-{self.folder.resolve().name}"

    def load_pages(self) -> list[Page]:
        if not self.folder.is_dir():
            raise FileNotFoundError(f"Docs folder not found: {self.folder}")
        pages = []
        for file in sorted(self.folder.rglob("*.md")):
            path = file.relative_to(self.folder).as_posix()
            text = file.read_text(encoding="utf-8")
            pages.append(
                Page(
                    path=path,
                    url=file.resolve().as_uri(),
                    title=first_heading(text, fallback=path),
                    text=text,
                )
            )
        if not pages:
            raise ValueError(f"No .md files found in {self.folder}")
        return pages
