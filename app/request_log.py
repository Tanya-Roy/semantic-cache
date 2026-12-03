import logging
import sqlite3
import sys
import threading
from contextlib import closing
from dataclasses import astuple, dataclass
from pathlib import Path

from app.config import Settings

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS request_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asked_at TEXT NOT NULL,
    question TEXT NOT NULL,
    outcome TEXT NOT NULL,
    threshold REAL NOT NULL,
    similarity REAL,
    matched_question TEXT,
    latency_ms REAL NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    saved_usd REAL NOT NULL,
    error TEXT,
    reuse_check TEXT,
    search_attempts INTEGER NOT NULL DEFAULT 0
);
"""

# Columns added after the first version; databases created before get them on opening.
ADDED_COLUMNS = {
    "reuse_check": "TEXT",
    "search_attempts": "INTEGER NOT NULL DEFAULT 0",
}

# Results of the second check before a cached answer is reused.
CHECK_PASSED, CHECK_REJECTED, CHECK_FAILED = "passed", "rejected", "failed"

HIT, MISS, ERROR = "hit", "miss", "error"


@dataclass(frozen=True)
class RequestRecord:
    asked_at: str
    question: str
    outcome: str
    threshold: float
    similarity: float | None
    matched_question: str | None
    latency_ms: float
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    saved_usd: float
    error: str | None = None
    # None when no check was needed: nothing similar was cached, or the question was an exact repeat.
    reuse_check: str | None = None
    # How many batches of chunks were sent to the LLM; 0 for a hit.
    search_attempts: int = 0


@dataclass(frozen=True)
class Stats:
    requests: int
    hits: int
    misses: int
    errors: int
    # Hits divided by hits plus misses. Errors are left out: they were neither.
    hit_rate: float | None
    average_hit_latency_ms: float | None
    average_miss_latency_ms: float | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    saved_usd: float
    first_request_at: str | None
    last_request_at: str | None
    reuse_checks_passed: int = 0
    reuse_checks_rejected: int = 0
    reuse_checks_failed: int = 0
    # Requests for which the search had to look further than the first batch of chunks.
    searches_repeated: int = 0


class RequestLog:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.Lock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.executescript(SCHEMA)
            existing = {row[1] for row in connection.execute("PRAGMA table_info(request_log)")}
            for column, definition in ADDED_COLUMNS.items():
                if column not in existing:
                    connection.execute(f"ALTER TABLE request_log ADD COLUMN {column} {definition}")

    def record(self, record: RequestRecord) -> None:
        with self._lock, closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute(
                "INSERT INTO request_log (asked_at, question, outcome, threshold, similarity, "
                "matched_question, latency_ms, model, input_tokens, output_tokens, cost_usd, "
                "saved_usd, error, reuse_check, search_attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                astuple(record),
            )
        similarity = "none" if record.similarity is None else f"{record.similarity:.3f}"
        logger.info(
            "%s similarity=%s latency_ms=%.0f input_tokens=%d output_tokens=%d "
            "cost_usd=%.6f saved_usd=%.6f question=%r%s%s%s",
            record.outcome.upper(),
            similarity,
            record.latency_ms,
            record.input_tokens,
            record.output_tokens,
            record.cost_usd,
            record.saved_usd,
            record.question,
            f" reuse_check={record.reuse_check}" if record.reuse_check else "",
            f" search_attempts={record.search_attempts}" if record.search_attempts > 1 else "",
            f" error={record.error!r}" if record.error else "",
        )

    def recent(self, limit: int = 20) -> list[RequestRecord]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            rows = connection.execute(
                "SELECT asked_at, question, outcome, threshold, similarity, matched_question, "
                "latency_ms, model, input_tokens, output_tokens, cost_usd, saved_usd, error, "
                "reuse_check, search_attempts FROM request_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [RequestRecord(*row) for row in reversed(rows)]

    def stats(self) -> Stats:
        with closing(sqlite3.connect(self.db_path)) as connection:
            by_outcome = {
                outcome: (count, average_latency)
                for outcome, count, average_latency in connection.execute(
                    "SELECT outcome, COUNT(*), AVG(latency_ms) FROM request_log GROUP BY outcome"
                )
            }
            input_tokens, output_tokens, cost, saved, first, last = connection.execute(
                "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
                "COALESCE(SUM(cost_usd), 0), COALESCE(SUM(saved_usd), 0), MIN(asked_at), MAX(asked_at) "
                "FROM request_log"
            ).fetchone()
            checks = dict(
                connection.execute(
                    "SELECT reuse_check, COUNT(*) FROM request_log WHERE reuse_check IS NOT NULL GROUP BY reuse_check"
                )
            )
            (repeated,) = connection.execute(
                "SELECT COUNT(*) FROM request_log WHERE search_attempts > 1"
            ).fetchone()
        hits, hit_latency = by_outcome.get(HIT, (0, None))
        misses, miss_latency = by_outcome.get(MISS, (0, None))
        errors, _ = by_outcome.get(ERROR, (0, None))
        answered = hits + misses
        return Stats(
            requests=answered + errors,
            hits=hits,
            misses=misses,
            errors=errors,
            hit_rate=hits / answered if answered else None,
            average_hit_latency_ms=hit_latency,
            average_miss_latency_ms=miss_latency,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            saved_usd=saved,
            first_request_at=first,
            last_request_at=last,
            reuse_checks_passed=checks.get(CHECK_PASSED, 0),
            reuse_checks_rejected=checks.get(CHECK_REJECTED, 0),
            reuse_checks_failed=checks.get(CHECK_FAILED, 0),
            searches_repeated=repeated,
        )

    def clear(self) -> None:
        with self._lock, closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("DELETE FROM request_log")


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    log = RequestLog(Settings.from_env().db_path)
    if argv == ["clear"]:
        log.clear()
        print("Request log emptied.")
        return
    for record in log.recent(20):
        similarity = "  -  " if record.similarity is None else f"{record.similarity:.3f}"
        print(
            f"{record.asked_at}  {record.outcome:<5}  {similarity}  {record.latency_ms:>6.0f} ms  "
            f"${record.cost_usd:.6f}  {record.question}"
        )
    stats = log.stats()
    print(f"\n{stats.requests} requests: {stats.hits} hits, {stats.misses} misses, {stats.errors} errors")
    if stats.hit_rate is not None:
        print(f"hit rate {stats.hit_rate:.0%}")
    if stats.average_hit_latency_ms is not None:
        print(f"average hit  {stats.average_hit_latency_ms:.0f} ms")
    if stats.average_miss_latency_ms is not None:
        print(f"average miss {stats.average_miss_latency_ms:.0f} ms")
    print(f"tokens {stats.input_tokens} in, {stats.output_tokens} out")
    print(f"cost ${stats.cost_usd:.6f}, saved ${stats.saved_usd:.6f}")
    print(
        f"second check before reuse: {stats.reuse_checks_passed} passed, "
        f"{stats.reuse_checks_rejected} rejected, {stats.reuse_checks_failed} failed"
    )
    print(f"searches that had to look further: {stats.searches_repeated}")


if __name__ == "__main__":
    main(sys.argv[1:])
