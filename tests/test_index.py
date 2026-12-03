import sqlite3
from contextlib import closing
from dataclasses import replace

import numpy as np
import pytest

from app.chunking import Chunk
from app.config import Settings
from app.index import ChunkIndex, IndexNotBuiltError, build_index, ensure_index

WORDS = ["path", "query", "docker"]


class FakeEmbedder:
    """Counts how often each of three words appears, instead of running a model."""

    def __init__(self, model_name: str = "fake-model"):
        self.model_name = model_name
        self.seen: list[str] = []

    def embed(self, texts: list[str]) -> np.ndarray:
        self.seen.extend(texts)
        return np.array(
            [[text.lower().count(word) for word in WORDS] for text in texts], dtype=np.float32
        )


def make_chunk(number: int, heading: str, text: str) -> Chunk:
    return Chunk(
        chunk_id=f"guide.md#{number}",
        page_path="guide.md",
        url=f"https://example.com/guide/#part-{number}",
        heading=heading,
        text=text,
    )


CHUNKS = [
    make_chunk(1, "Guide > Paths", "A path has parts. The path is in the URL."),
    make_chunk(2, "Guide > Queries", "A query comes after the question mark."),
    make_chunk(3, "Guide > Deploy", "Use docker. Docker runs containers. docker!"),
    make_chunk(4, "Guide > Both", "A path and a query together."),
]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "nested" / "test.db"


def test_index_is_stored_and_read_back_unchanged(db_path):
    embedder = FakeEmbedder()
    assert build_index(db_path, CHUNKS, embedder, "test-docs") is True

    index = ChunkIndex.load(db_path)

    assert index.chunks == CHUNKS
    assert index.matrix.dtype == np.float32
    # The heading is embedded too, so "Paths" adds one to the count of "path".
    assert index.matrix.tolist() == [[3, 0, 0], [0, 1, 0], [0, 0, 3], [1, 1, 0]]
    assert index.source_id == "test-docs"
    assert index.embedding_model == "fake-model"


def test_the_heading_is_embedded_together_with_the_text(db_path):
    embedder = FakeEmbedder()
    build_index(db_path, CHUNKS[:1], embedder, "test-docs")
    assert embedder.seen == ["Guide > Paths\n\nA path has parts. The path is in the URL."]


def test_search_returns_the_best_chunks_first(db_path):
    build_index(db_path, CHUNKS, FakeEmbedder(), "test-docs")
    index = ChunkIndex.load(db_path)

    results = index.search(np.array([1, 0, 0], dtype=np.float32), k=2)

    assert [result.chunk.chunk_id for result in results] == ["guide.md#1", "guide.md#4"]
    assert [result.score for result in results] == pytest.approx([1.0, 0.7071], abs=1e-4)


def test_search_for_more_than_exists_returns_everything(db_path):
    build_index(db_path, CHUNKS, FakeEmbedder(), "test-docs")
    assert len(ChunkIndex.load(db_path).search(np.array([1, 1, 1], dtype=np.float32), k=10)) == 4


def test_an_unchanged_index_is_not_built_again(db_path):
    build_index(db_path, CHUNKS, FakeEmbedder(), "test-docs")
    second = FakeEmbedder()
    assert build_index(db_path, CHUNKS, second, "test-docs") is False
    assert second.seen == []


@pytest.mark.parametrize(
    "chunks, model_name, source_id",
    [
        ([replace(CHUNKS[0], text="A path changed."), *CHUNKS[1:]], "fake-model", "test-docs"),
        (CHUNKS[:3], "fake-model", "test-docs"),
        (CHUNKS, "other-model", "test-docs"),
        (CHUNKS, "fake-model", "other-docs"),
    ],
    ids=["text changed", "chunk removed", "model changed", "source changed"],
)
def test_any_change_rebuilds_the_index_and_leaves_nothing_old_behind(
    db_path, chunks, model_name, source_id
):
    build_index(db_path, CHUNKS, FakeEmbedder(), "test-docs")
    before = ChunkIndex.load(db_path).fingerprint

    assert build_index(db_path, chunks, FakeEmbedder(model_name), source_id) is True

    index = ChunkIndex.load(db_path)
    assert index.chunks == chunks
    assert index.fingerprint != before
    assert (index.embedding_model, index.source_id) == (model_name, source_id)


def test_a_failed_build_keeps_the_previous_index(db_path):
    build_index(db_path, CHUNKS, FakeEmbedder(), "test-docs")
    duplicated = [CHUNKS[0], CHUNKS[0]]

    with pytest.raises(sqlite3.IntegrityError):
        build_index(db_path, duplicated, FakeEmbedder(), "test-docs")

    assert ChunkIndex.load(db_path).chunks == CHUNKS


def test_building_with_no_chunks_is_an_error(db_path):
    with pytest.raises(ValueError, match="no chunks"):
        build_index(db_path, [], FakeEmbedder(), "test-docs")


def test_loading_before_building_explains_what_to_do(db_path):
    with pytest.raises(IndexNotBuiltError, match="python -m app.index"):
        ChunkIndex.load(db_path)

    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE something_else (x)")
    with pytest.raises(IndexNotBuiltError, match="python -m app.index"):
        ChunkIndex.load(db_path)


def test_ensure_index_goes_from_a_folder_of_files_to_a_searchable_index(tmp_path):
    docs = tmp_path / "handbook"
    docs.mkdir()
    (docs / "paths.md").write_text("# Paths\n\nA path is part of the URL.\n", encoding="utf-8")
    (docs / "deploy.md").write_text("# Deploy\n\nRun it with docker.\n", encoding="utf-8")
    settings = Settings(docs_source="folder", docs_folder=docs, db_path=tmp_path / "test.db")
    embedder = FakeEmbedder()

    index = ensure_index(settings, embedder)
    best = index.search(embedder.embed(["How do I use docker?"])[0], k=1)[0]

    assert index.source_id == "folder-handbook"
    assert best.chunk.chunk_id == "deploy.md#1"
    assert best.chunk.text == "Run it with docker."
