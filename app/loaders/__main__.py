import sys

from app.config import Settings
from app.loaders import get_loader


def main(argv: list[str]) -> None:
    # Docs often contain emoji, which the default Windows console encoding cannot print.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    loader = get_loader(Settings.from_env())
    pages = loader.load_pages()

    if argv:
        wanted = {page.path: page for page in pages}.get(argv[0])
        if wanted is None:
            raise SystemExit(f"No page named {argv[0]}. Run without arguments to list pages.")
        print(f"{wanted.title}\n{wanted.url}\n")
        print(wanted.text)
        return

    total = sum(len(page.text) for page in pages)
    print(f"Source: {loader.source_id}")
    print(f"{len(pages)} pages, {total:,} characters\n")
    for page in pages:
        print(f"{len(page.text):>7,}  {page.path}  ({page.title})")


if __name__ == "__main__":
    main(sys.argv[1:])
