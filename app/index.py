import hashlib
import logging
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.chunking import Chunk, chunk_pages
from app.config import Settings
from app.embeddings import Embedder
from app.loaders import get_loader
from app.vector_index import EXACT, create_vector_index

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    position INTEGER PRIMARY KEY,
    chunk_id TEXT NOT NULL UNIQUE,
    page_path TEXT NOT NULL,
    url TEXT NOT NULL,
    heading TEXT NOT NULL,
    text TEXT NOT NULL,
    embedding BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS index_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class IndexNotBuiltError(RuntimeError):
    pass


@dataclass(frozen=True)
class SearchResult:
    chunk: Chunk
    score: float


def embedding_text(chunk: Chunk) -> str:
    # The heading path goes first, so a chunk that only says "use it like this"
    # still carries its topic into the embedding.
    return f"{chunk.heading}\n\n{chunk.text}"


def index_fingerprint(source_id: str, model_name: str, chunks: list[Chunk]) -> str:
    digest = hashlib.sha256()
    parts = [source_id, model_name]
    parts += [f"{c.chunk_id}\n{c.url}\n{c.heading}\n{c.text}" for c in chunks]
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _read_info(connection: sqlite3.Connection) -> dict[str, str]:
    return dict(connection.execute("SELECT key, value FROM index_info"))


def build_index(db_path: Path, chunks: list[Chunk], embedder: Embedder, source_id: str) -> bool:
    if not chunks:
        raise ValueError("There are no chunks to index.")
    fingerprint = index_fingerprint(source_id, embedder.model_name, chunks)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(SCHEMA)
        if _read_info(connection).get("fingerprint") == fingerprint:
            return False

        logger.info("Embedding %d chunks. This can take a few minutes.", len(chunks))
        vectors = embedder.embed([embedding_text(chunk) for chunk in chunks])
        rows = [
            (position, c.chunk_id, c.page_path, c.url, c.heading, c.text, vector.tobytes())
            for position, (c, vector) in enumerate(zip(chunks, vectors.astype(np.float32)))
        ]
        info = {
            "fingerprint": fingerprint,
            "source_id": source_id,
            "embedding_model": embedder.model_name,
        }
        # One transaction: if anything fails, the previous index stays as it was.
        with connection:
            connection.execute("DELETE FROM chunks")
            connection.execute("DELETE FROM index_info")
            connection.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            connection.executemany("INSERT INTO index_info VALUES (?, ?)", info.items())
    return True


class ChunkIndex:
    def __init__(
        self, chunks: list[Chunk], matrix: np.ndarray, info: dict[str, str], vector_index: str = EXACT
    ):
        self.chunks = chunks
        self.matrix = matrix
        self.fingerprint = info["fingerprint"]
        self.source_id = info["source_id"]
        self.embedding_model = info["embedding_model"]
        self._vectors = create_vector_index(vector_index)
        self._vectors.add(matrix)

    @classmethod
    def load(cls, db_path: Path, vector_index: str = EXACT) -> "ChunkIndex":
        if not db_path.exists():
            raise IndexNotBuiltError(f"No index in {db_path}. Build it with: python -m app.index")
        with closing(sqlite3.connect(db_path)) as connection:
            connection.executescript(SCHEMA)
            info = _read_info(connection)
            rows = connection.execute(
                "SELECT chunk_id, page_path, url, heading, text, embedding FROM chunks ORDER BY position"
            ).fetchall()
        if "fingerprint" not in info or not rows:
            raise IndexNotBuiltError(f"No index in {db_path}. Build it with: python -m app.index")
        chunks = [Chunk(*row[:5]) for row in rows]
        matrix = np.stack([np.frombuffer(row[5], dtype=np.float32) for row in rows])
        return cls(chunks, matrix, info, vector_index)

    def nearest(self, query: np.ndarray, k: int) -> tuple[list[int], list[float]]:
        """Positions in `chunks` of the `k` most similar chunks, best first, and their scores."""
        positions, scores = self._vectors.search(query, k)
        return [int(position) for position in positions], [float(score) for score in scores]

    def search(self, query: np.ndarray, k: int) -> list[SearchResult]:
        return [SearchResult(self.chunks[i], score) for i, score in zip(*self.nearest(query, k))]


def ensure_index(settings: Settings, embedder: Embedder) -> ChunkIndex:
    loader = get_loader(settings)
    chunks = chunk_pages(loader.load_pages())
    build_index(settings.db_path, chunks, embedder, loader.source_id)
    return ChunkIndex.load(settings.db_path, settings.vector_index)


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # Show this project's progress messages, but not those of the libraries.
    logging.basicConfig(format="%(message)s")
    logging.getLogger("app").setLevel(logging.INFO)
    settings = Settings.from_env()
    embedder = Embedder(settings.embedding_model)
    index = ensure_index(settings, embedder)

    if not argv:
        print(f"{len(index.chunks)} chunks indexed in {settings.db_path}")
        print(f"Source: {index.source_id}, model: {index.embedding_model}")
        return

    question = " ".join(argv)
    query = embedder.embed([question])[0]
    print(f"Question: {question}\n")
    for rank, result in enumerate(index.search(query, settings.top_k), start=1):
        preview = " ".join(result.chunk.text.split())[:100]
        print(f"{rank}. {result.score:.3f}  {result.chunk.chunk_id}")
        print(f"   {result.chunk.heading}\n   {result.chunk.url}\n   {preview}...\n")


if __name__ == "__main__":
    main(sys.argv[1:])
