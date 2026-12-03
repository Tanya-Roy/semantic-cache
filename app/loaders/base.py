import re
from dataclasses import dataclass
from typing import Protocol

HEADING_ANCHOR = re.compile(r"\s*\{\s*#[\w-]+\s*\}\s*$")


@dataclass(frozen=True)
class Page:
    path: str
    url: str
    title: str
    text: str


class Loader(Protocol):
    # Names the documentation set, so stored chunks and cached answers can be tied to it.
    source_id: str

    def load_pages(self) -> list[Page]: ...


def first_heading(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return HEADING_ANCHOR.sub("", line[2:]).strip()
        if line.startswith("```"):
            break
    return fallback
