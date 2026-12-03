import pytest

from app.chunking import chunk_page, chunk_pages
from app.loaders.base import Page

URL = "https://example.com/guide/"


def make_page(text: str, path: str = "guide.md", title: str = "Guide") -> Page:
    return Page(path=path, url=URL, title=title, text=text)


def test_each_section_becomes_a_chunk_with_its_heading_path_and_link():
    page = make_page(
        "# Guide { #guide }\n\nIntro.\n\n"
        "## Install { #install }\n\nRun the installer.\n\n"
        "### On Windows { #on-windows }\n\nUse PowerShell.\n\n"
        "## Usage { #usage }\n\nCall the function.\n"
    )
    chunks = chunk_page(page)

    assert [chunk.chunk_id for chunk in chunks] == ["guide.md#1", "guide.md#2", "guide.md#3", "guide.md#4"]
    assert [chunk.heading for chunk in chunks] == [
        "Guide",
        "Guide > Install",
        "Guide > Install > On Windows",
        "Guide > Usage",
    ]
    assert [chunk.url for chunk in chunks] == [
        URL + "#guide",
        URL + "#install",
        URL + "#on-windows",
        URL + "#usage",
    ]
    assert [chunk.text for chunk in chunks] == [
        "Intro.",
        "Run the installer.",
        "Use PowerShell.",
        "Call the function.",
    ]
    assert all(chunk.page_path == "guide.md" for chunk in chunks)


def test_heading_without_an_anchor_links_to_the_page():
    chunks = chunk_page(make_page("# Guide\n\n## Install\n\nRun it.\n"))
    assert chunks[0].heading == "Guide > Install"
    assert chunks[0].url == URL


def test_text_before_the_first_heading_uses_the_page_title():
    chunks = chunk_page(make_page("Just some notes.\n\n## Details\n\nMore.\n", title="notes.md"))
    assert [chunk.heading for chunk in chunks] == ["notes.md", "notes.md > Details"]


def test_a_skipped_heading_level_does_not_break_the_path():
    chunks = chunk_page(make_page("# Guide\n\n### Deep\n\nText.\n\n## Next\n\nMore.\n"))
    assert [chunk.heading for chunk in chunks] == ["Guide > Deep", "Guide > Next"]


def test_a_hash_inside_a_code_block_is_not_a_heading():
    chunks = chunk_page(make_page("# Guide\n\n```python\n# a comment\nx = 1\n```\n"))
    assert len(chunks) == 1
    assert chunks[0].text == "```python\n# a comment\nx = 1\n```"


def test_sections_without_text_produce_no_chunk():
    chunks = chunk_page(make_page("# Guide\n\n## Empty\n\n## Full\n\nText.\n"))
    assert [chunk.heading for chunk in chunks] == ["Guide > Full"]


def test_paragraphs_are_packed_until_the_limit_is_reached():
    page = make_page("# Guide\n\n" + "\n\n".join(["a" * 40, "b" * 40, "c" * 40]) + "\n")
    chunks = chunk_page(page, max_chars=90)
    assert [chunk.text for chunk in chunks] == ["a" * 40 + "\n\n" + "b" * 40, "c" * 40]


def test_a_line_ending_in_a_colon_stays_with_what_it_introduces():
    page = make_page("# Guide\n\n" + "a" * 60 + "\n\nTip:\n\n" + "b" * 60 + "\n")
    chunks = chunk_page(page, max_chars=100)
    assert [chunk.text for chunk in chunks] == ["a" * 60, "Tip:\n\n" + "b" * 60]


def test_a_code_block_with_empty_lines_stays_in_one_piece():
    code = "```python\nx = 1\n\n\ny = 2\n```"
    chunks = chunk_page(make_page(f"# Guide\n\nBefore.\n\n{code}\n\nAfter.\n"), max_chars=30)
    assert [chunk.text for chunk in chunks] == ["Before.", code, "After."]


def test_a_long_code_block_is_split_on_lines_and_stays_valid_code_blocks():
    lines = [f"value_{number} = {number}" for number in range(20)]
    code = "```python\n" + "\n".join(lines) + "\n```"
    chunks = chunk_page(make_page(f"# Guide\n\n{code}\n"), max_chars=100)

    assert len(chunks) > 1
    recovered = []
    for chunk in chunks:
        assert len(chunk.text) <= 100
        piece = chunk.text.split("\n")
        assert piece[0] == "```python" and piece[-1] == "```"
        recovered.extend(piece[1:-1])
    assert recovered == lines


def test_a_long_paragraph_is_split_between_sentences():
    sentences = [f"Sentence number {number} is here." for number in range(10)]
    chunks = chunk_page(make_page("# Guide\n\n" + " ".join(sentences) + "\n"), max_chars=100)

    assert len(chunks) > 1
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    assert all(chunk.text.endswith(".") for chunk in chunks)
    assert " ".join(chunk.text for chunk in chunks) == " ".join(sentences)


def test_text_with_no_place_to_split_is_cut_at_the_limit():
    blob = "A1b2" * 100
    chunks = chunk_page(make_page(f"# Guide\n\n```python\ndata = \"{blob}\"\n```\n"), max_chars=120)
    assert all(len(chunk.text) <= 120 for chunk in chunks)
    inner = "".join("".join(chunk.text.split("\n")[1:-1]) for chunk in chunks)
    assert inner == f'data = "{blob}"'


def test_a_limit_too_small_for_a_code_block_is_an_error_instead_of_losing_code():
    page = make_page("# Guide\n\n```python\nvalue = 1\nother = 2\n```\n")
    with pytest.raises(ValueError, match="too small"):
        chunk_page(page, max_chars=12)


def test_a_long_code_example_repeated_on_a_page_is_kept_once():
    code = "```python\n" + "\n".join(f"line_{number} = {number}" for number in range(30)) + "\n```"
    page = make_page(
        f"# Guide\n\n## First\n\nLook at the import:\n\n{code}\n\n"
        f"## Second\n\nNow look at the function:\n\n{code}\n"
    )
    chunks = chunk_page(page, max_chars=200)
    texts = [chunk.text for chunk in chunks]

    assert len(texts) == len(set(texts))
    assert sum("line_0 = 0" in text for text in texts) == 1
    assert "Now look at the function:" in texts
    assert [chunk.chunk_id for chunk in chunks] == [f"guide.md#{n}" for n in range(1, len(chunks) + 1)]


def test_the_same_text_on_two_pages_is_kept_on_both():
    first = make_page("# One\n\nShared text.\n", path="one.md", title="One")
    second = make_page("# Two\n\nShared text.\n", path="two.md", title="Two")
    chunks = chunk_pages([first, second])
    assert [(chunk.chunk_id, chunk.text) for chunk in chunks] == [
        ("one.md#1", "Shared text."),
        ("two.md#1", "Shared text."),
    ]
