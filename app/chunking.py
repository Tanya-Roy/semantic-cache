import re
import statistics
import sys
from dataclasses import dataclass

from app.config import Settings
from app.loaders import get_loader
from app.loaders.base import Page

DEFAULT_MAX_CHARS = 1000

HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
ANCHOR = re.compile(r"\s*\{\s*#([\w-]+)\s*\}\s*$")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    page_path: str
    url: str
    heading: str
    text: str


@dataclass
class _Section:
    titles: list[str]
    anchor: str | None
    lines: list[str]


def _is_fence(line: str) -> bool:
    return line.strip().startswith("```")


def _sections(page: Page) -> list[_Section]:
    sections = [_Section(titles=[], anchor=None, lines=[])]
    titles: list[str] = []
    in_fence = False
    for line in page.text.splitlines():
        if _is_fence(line):
            in_fence = not in_fence
        heading = None if in_fence else HEADING.match(line)
        if heading is None:
            sections[-1].lines.append(line)
            continue
        level, title = len(heading[1]), heading[2]
        anchor = ANCHOR.search(title)
        title = ANCHOR.sub("", title)
        titles = [*titles[: level - 1], title]
        sections.append(_Section(titles=titles, anchor=anchor[1] if anchor else None, lines=[]))
    return sections


def _blocks(lines: list[str]) -> list[str]:
    blocks: list[str] = []
    current: list[str] = []
    in_fence = False
    for line in lines:
        if _is_fence(line):
            in_fence = not in_fence
        if line.strip() or in_fence:
            current.append(line)
        elif current:
            blocks.append("\n".join(current))
            current = []
    if current:
        blocks.append("\n".join(current))
    return blocks


def _pack(parts: list[str], max_chars: int, separator: str) -> list[str]:
    packed: list[str] = []
    current = ""
    for part in parts:
        candidate = f"{current}{separator}{part}" if current else part
        if current and len(candidate) > max_chars:
            packed.append(current)
            current = part
        else:
            current = candidate
    if current:
        packed.append(current)
    return packed


def _cut(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    return [text[start : start + max_chars] for start in range(0, len(text), max_chars)]


def _split_long_block(block: str, max_chars: int) -> list[str]:
    lines = block.split("\n")
    if _is_fence(lines[0]) and _is_fence(lines[-1]) and len(lines) > 2:
        opening, closing = lines[0], lines[-1]
        room = max_chars - len(opening) - len(closing) - 2
        if room < 1:
            raise ValueError(f"A chunk limit of {max_chars} characters is too small for a code block.")
        code = [part for line in lines[1:-1] for part in _cut(line, room)]
        return [f"{opening}\n{piece}\n{closing}" for piece in _pack(code, room, "\n")]
    pieces: list[str] = []
    for line in lines:
        if len(line) > max_chars:
            sentences = [part for s in SENTENCE_END.split(line) for part in _cut(s, max_chars)]
            pieces.extend(_pack(sentences, max_chars, " "))
        else:
            pieces.append(line)
    return _pack(pieces, max_chars, "\n")


def _keep_introductions(blocks: list[str], max_chars: int) -> list[str]:
    # A block ending in a colon ("Tip:", "declare it like this:") introduces the
    # next block, so the two stay together when they fit.
    joined: list[str] = []
    for block in blocks:
        if joined and joined[-1].endswith(":") and len(joined[-1]) + 2 + len(block) <= max_chars:
            joined[-1] = f"{joined[-1]}\n\n{block}"
        else:
            joined.append(block)
    return joined


def _split_section(lines: list[str], max_chars: int) -> list[str]:
    pieces: list[str] = []
    waiting: list[str] = []
    for block in _keep_introductions(_blocks(lines), max_chars):
        if len(block) <= max_chars:
            waiting.append(block)
            continue
        # A block that is too long gets chunks of its own, so that the same
        # long code example repeated on a page always splits the same way.
        pieces.extend(_pack(waiting, max_chars, "\n\n"))
        pieces.extend(_split_long_block(block, max_chars))
        waiting = []
    pieces.extend(_pack(waiting, max_chars, "\n\n"))
    return pieces


def chunk_page(page: Page, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
    chunks: list[Chunk] = []
    seen: set[str] = set()
    for section in _sections(page):
        titles = section.titles
        if not titles or titles[0] != page.title:
            titles = [page.title, *titles]
        url = f"{page.url}#{section.anchor}" if section.anchor else page.url
        for text in _split_section(section.lines, max_chars):
            if text in seen:
                continue
            seen.add(text)
            chunks.append(
                Chunk(
                    chunk_id=f"{page.path}#{len(chunks) + 1}",
                    page_path=page.path,
                    url=url,
                    heading=" > ".join(titles),
                    text=text,
                )
            )
    return chunks


def chunk_pages(pages: list[Page], max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
    return [chunk for page in pages for chunk in chunk_page(page, max_chars)]


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    pages = get_loader(Settings.from_env()).load_pages()

    if argv:
        chunks = chunk_pages([page for page in pages if page.path == argv[0]])
        if not chunks:
            raise SystemExit(f"No page named {argv[0]}.")
        for chunk in chunks:
            print(f"===== {chunk.chunk_id}  ({len(chunk.text)} characters)")
            print(f"heading: {chunk.heading}\nurl:     {chunk.url}\n")
            print(chunk.text, end="\n\n")
        return

    chunks = chunk_pages(pages)
    sizes = [len(chunk.text) for chunk in chunks]
    print(f"{len(pages)} pages -> {len(chunks)} chunks")
    print(f"characters per chunk: median {statistics.median(sizes):.0f}, largest {max(sizes)}")
    print(f"chunks under 100 characters: {sum(size < 100 for size in sizes)}")


if __name__ == "__main__":
    main(sys.argv[1:])
