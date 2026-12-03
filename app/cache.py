import json
import sqlite3
import sys
import threading
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from app.answering import ANSWER_VERSION, Answer, Citation, Generation
from app.config import Settings
from app.embeddings import cosine_similarity

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    index_fingerprint TEXT NOT NULL,
    question TEXT NOT NULL,
    embedding BLOB NOT NULL,
    answer_text TEXT NOT NULL,
    supported INTEGER NOT NULL,
    citations TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    created_at TEXT NOT NULL,
    sources TEXT NOT NULL DEFAULT '[]'
);
"""

COLUMNS = (
    "id, question, embedding, answer_text, supported, citations, "
    "model, input_tokens, output_tokens, cost_usd, created_at, sources"
)


def cache_namespace(index_fingerprint: str) -> str:
    """What cached answers are tied to: the index they cite, and the rules they were written under."""
    return f"{index_fingerprint}/answers-v{ANSWER_VERSION}"


@dataclass(frozen=True)
class CacheEntry:
    id: int
    question: str
    answer: Answer
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    created_at: str
    # Ids of the chunks the answer was written from, in the order the LLM saw them.
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class CacheMatch:
    entry: CacheEntry
    similarity: float


class SemanticCache:
    """Answers stored with the embedding of their question.

    Entries belong to one index fingerprint. When the docs, the chunking or the
    embedding model change, the fingerprint changes and older entries are ignored,
    because their embeddings and citations no longer match the index.
    """

    def __init__(self, db_path: Path, index_fingerprint: str):
        self.db_path = db_path
        self.index_fingerprint = index_fingerprint
        self._lock = threading.Lock()
        self._entries: list[CacheEntry] = []
        self._vectors: list[np.ndarray] = []
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.executescript(SCHEMA)
            # Databases created before the column existed get it on opening.
            if "sources" not in {row[1] for row in connection.execute("PRAGMA table_info(cache_entries)")}:
                connection.execute("ALTER TABLE cache_entries ADD COLUMN sources TEXT NOT NULL DEFAULT '[]'")
            rows = connection.execute(
                f"SELECT {COLUMNS} FROM cache_entries WHERE index_fingerprint = ? ORDER BY id",
                (index_fingerprint,),
            ).fetchall()
        for row in rows:
            self._entries.append(_entry_from_row(row))
            self._vectors.append(np.frombuffer(row[2], dtype=np.float32))

    def __len__(self) -> int:
        return len(self._entries)

    def entries(self) -> list[CacheEntry]:
        return list(self._entries)

    def nearest(self, vector: np.ndarray) -> CacheMatch | None:
        with self._lock:
            if not self._entries:
                return None
            scores = cosine_similarity(vector, np.stack(self._vectors))
            best = int(np.argmax(scores))
            return CacheMatch(self._entries[best], float(scores[best]))

    def store(self, question: str, vector: np.ndarray, generation: Generation) -> CacheEntry:
        vector = np.asarray(vector, dtype=np.float32)
        answer = generation.answer
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        values = (
            self.index_fingerprint,
            question,
            vector.tobytes(),
            answer.text,
            int(answer.supported),
            json.dumps([asdict(citation) for citation in answer.citations]),
            generation.model,
            generation.input_tokens,
            generation.output_tokens,
            generation.cost_usd,
            created_at,
            json.dumps(list(generation.sources)),
        )
        with self._lock:
            with closing(sqlite3.connect(self.db_path)) as connection, connection:
                cursor = connection.execute(
                    "INSERT INTO cache_entries (index_fingerprint, question, embedding, answer_text, "
                    "supported, citations, model, input_tokens, output_tokens, cost_usd, created_at, sources) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    values,
                )
            entry = CacheEntry(
                id=cursor.lastrowid,
                question=question,
                answer=answer,
                model=generation.model,
                input_tokens=generation.input_tokens,
                output_tokens=generation.output_tokens,
                cost_usd=generation.cost_usd,
                created_at=created_at,
                sources=tuple(generation.sources),
            )
            self._entries.append(entry)
            self._vectors.append(vector)
        return entry

    def clear(self) -> int:
        with self._lock:
            with closing(sqlite3.connect(self.db_path)) as connection, connection:
                connection.execute(
                    "DELETE FROM cache_entries WHERE index_fingerprint = ?", (self.index_fingerprint,)
                )
            removed = len(self._entries)
            self._entries.clear()
            self._vectors.clear()
        return removed


def _entry_from_row(row: tuple) -> CacheEntry:
    (entry_id, question, _, text, supported, citations, model, input_tokens, output_tokens, cost,
     created_at, sources) = row
    answer = Answer(
        text=text,
        supported=bool(supported),
        citations=[Citation(**citation) for citation in json.loads(citations)],
    )
    return CacheEntry(
        entry_id, question, answer, model, input_tokens, output_tokens, cost, created_at,
        tuple(json.loads(sources)),
    )


def main(argv: list[str]) -> None:
    from app.index import ChunkIndex

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    settings = Settings.from_env()
    cache = SemanticCache(settings.db_path, cache_namespace(ChunkIndex.load(settings.db_path).fingerprint))
    if argv == ["clear"]:
        print(f"Removed {cache.clear()} cached answers.")
        return
    print(f"{len(cache)} cached answers in {settings.db_path}\n")
    for entry in cache.entries():
        kind = "answer" if entry.answer.supported else "not covered"
        print(f"{entry.id:>4}  {entry.created_at}  {kind:<11}  ${entry.cost_usd:.6f}  {entry.question}")


if __name__ == "__main__":
    main(sys.argv[1:])
