"""Measures the exact and the approximate vector index against each other on real questions.

    python -m scripts.benchmark_vector_index                               1,000 to 100,000 questions
    python -m scripts.benchmark_vector_index --sizes 1000 10000            other numbers of questions
    python -m scripts.benchmark_vector_index --model all-MiniLM-L6-v2      another embedding model

The questions are the Quora duplicate questions, a public set of about 150,000 questions that
people really asked. The first run downloads it (11 MB) and embeds what it needs, which takes
minutes; the vectors are kept in data/benchmark/ for later runs. No LLM is called.

For each size, that many questions are put into each index, and 500 questions that are in
neither are looked up one at a time, as the cache does. "Before" is the lookup the cache
used until step 18.
"""

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

from app.config import PROJECT_ROOT, Settings
from app.embeddings import Embedder, cosine_similarity
from app.vector_index import ExactIndex, HNSWIndex
from scripts.replay import RESULTS_DIR

BENCHMARK_DIR = PROJECT_ROOT / "data" / "benchmark"
QUESTIONS_URL = (
    "https://huggingface.co/datasets/sentence-transformers/quora-duplicates/"
    "resolve/main/pair/train-00000-of-00001.parquet"
)
DEFAULT_SIZES = (1_000, 10_000, 100_000)
QUERIES = 500
# How many neighbours are asked for: the cache examines up to this many cached questions.
NEIGHBOURS = 3
SINGLE_INSERTS = 100


class LookupBeforeStep18:
    """The cache's lookup as it was: every lookup first copied all vectors into one table."""

    def __init__(self, vectors: np.ndarray):
        self._vectors = list(vectors)

    def search(self, query: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        scores = cosine_similarity(query, np.stack(self._vectors))
        best = np.array([int(np.argmax(scores))])
        return best, scores[best]


def load_questions(limit: int, directory: Path = BENCHMARK_DIR) -> list[str]:
    """The first `limit` different questions of the set, downloading it when it is not there."""
    import pyarrow.parquet as parquet

    path = directory / "quora-duplicates.parquet"
    if not path.exists():
        import httpx

        directory.mkdir(parents=True, exist_ok=True)
        print(f"Downloading the questions to {path}")
        response = httpx.get(QUESTIONS_URL, follow_redirects=True, timeout=300)
        response.raise_for_status()
        path.write_bytes(response.content)
    table = parquet.read_table(path)
    pairs = zip(table.column("anchor").to_pylist(), table.column("positive").to_pylist())
    questions = list(dict.fromkeys(question for pair in pairs for question in pair))
    if len(questions) < limit:
        raise SystemExit(f"The set has {len(questions)} different questions; {limit} were asked for.")
    return questions[:limit]


def load_vectors(model: str, count: int, directory: Path = BENCHMARK_DIR) -> np.ndarray:
    """Vectors of the first `count` questions, embedded once and kept in a file."""
    path = directory / f"quora-{model.replace('/', '--')}.npy"
    if path.exists():
        stored = np.load(path, mmap_mode="r")
        if len(stored) >= count:
            return np.asarray(stored[:count], dtype=np.float32)
    questions = load_questions(count, directory)
    print(f"Embedding {count} questions with {model}. This takes minutes.", flush=True)
    embedder = Embedder(model)
    started = time.perf_counter()
    parts = []
    for start in range(0, count, 5_000):
        parts.append(embedder.embed(questions[start : start + 5_000]))
        print(f"  {min(start + 5_000, count):>7} of {count}  ({time.perf_counter() - started:.0f} s)", flush=True)
    vectors = np.concatenate(parts)
    np.save(path, vectors)
    return vectors


def time_lookups(index, queries: np.ndarray, k: int) -> tuple[list[np.ndarray], dict]:
    """Looks up each query on its own; returns what was found and how long the lookups took."""
    found, milliseconds = [], []
    for query in queries:
        started = time.perf_counter()
        positions, _ = index.search(query, k)
        milliseconds.append((time.perf_counter() - started) * 1000)
        found.append(positions)
    return found, {
        "average_ms": float(np.mean(milliseconds)),
        "median_ms": float(np.median(milliseconds)),
        "p95_ms": float(np.percentile(milliseconds, 95)),
    }


def recall(found: list[np.ndarray], truth: list[np.ndarray], k: int) -> float:
    """The share of the true `k` nearest neighbours that were found, over all queries."""
    hits = sum(len(set(f[:k].tolist()) & set(t[:k].tolist())) for f, t in zip(found, truth))
    return hits / sum(min(k, len(t)) for t in truth)


def time_build(index, vectors: np.ndarray, single_inserts: int = SINGLE_INSERTS) -> dict:
    """Fills the index: all but the last vectors in one piece, the last ones singly, as the cache stores them."""
    single_inserts = min(single_inserts, len(vectors) - 1)
    bulk = len(vectors) - single_inserts
    started = time.perf_counter()
    index.add(vectors[:bulk])
    build_seconds = time.perf_counter() - started
    started = time.perf_counter()
    for vector in vectors[bulk:]:
        index.add(vector)
    insert_ms = (time.perf_counter() - started) * 1000 / single_inserts if single_inserts else 0.0
    return {"build_seconds": build_seconds, "insert_ms": insert_ms}


def benchmark_size(vectors: np.ndarray, queries: np.ndarray, k: int = NEIGHBOURS, before_queries: int = 50) -> dict:
    # One index at a time, so that only one of them is in memory.
    row = {"vectors": len(vectors)}
    index = ExactIndex()
    row["exact"] = time_build(index, vectors)
    truth, timing = time_lookups(index, queries, k)
    row["exact"].update(timing)

    index = HNSWIndex()
    row["hnsw"] = time_build(index, vectors)
    found, timing = time_lookups(index, queries, k)
    row["hnsw"].update(timing)
    row["hnsw"]["recall_at_1"] = recall(found, truth, 1)
    row["hnsw"][f"recall_at_{k}"] = recall(found, truth, k)

    # The old lookup is slow at large sizes, so it gets fewer queries.
    index = LookupBeforeStep18(vectors)
    _, row["before"] = time_lookups(index, queries[:before_queries], 1)
    return row


def format_rows(rows: list[dict], k: int) -> str:
    lines = [
        f"{'':>9}  {'average time of one lookup':^36}  {'HNSW':^46}",
        f"{'questions':>9}  {'before':>10}  {'exact':>10}  {'HNSW':>10}  {'p95':>9}  {'top 1 found':>11}  "
        f"{f'top {k} found':>11}  {'build':>8}  {'one insert':>10}",
    ]
    for row in rows:
        hnsw = row["hnsw"]
        lines.append(
            f"{row['vectors']:>9,}  {row['before']['average_ms']:>7.2f} ms  {row['exact']['average_ms']:>7.2f} ms  "
            f"{hnsw['average_ms']:>7.2f} ms  {hnsw['p95_ms']:>6.2f} ms  {hnsw['recall_at_1']:>11.1%}  "
            f"{hnsw[f'recall_at_{k}']:>11.1%}  {hnsw['build_seconds']:>6.1f} s  {hnsw['insert_ms']:>7.2f} ms"
        )
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Benchmark the exact and the HNSW vector index.")
    parser.add_argument("--sizes", type=int, nargs="+", default=list(DEFAULT_SIZES), help="numbers of questions in the index")
    parser.add_argument("--model", help="embedding model (default: the configured cache model)")
    arguments = parser.parse_args(argv)

    settings = Settings.from_env()
    model = arguments.model or settings.cache_embedding_model or settings.embedding_model
    sizes = sorted(arguments.sizes)
    vectors = load_vectors(model, sizes[-1] + QUERIES)
    queries = vectors[sizes[-1] :]
    # Loading the FAISS library takes a moment; keep that out of the first build time.
    HNSWIndex().add(vectors[:2])
    rows = []
    for size in sizes:
        rows.append(benchmark_size(vectors[:size], queries))
        print(f"{size:>9,} questions measured", flush=True)
    print(f"\n{model}, {vectors.shape[1]} numbers per question, {len(queries)} lookups per size\n")
    print(format_rows(rows, NEIGHBOURS))

    report = {
        "model": model,
        "dimensions": int(vectors.shape[1]),
        "queries": len(queries),
        "neighbours": NEIGHBOURS,
        "hnsw": {"links": HNSWIndex().links, "build_width": HNSWIndex().build_width, "search_width": HNSWIndex().search_width},
        "sizes": rows,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output = RESULTS_DIR / "vector-index-benchmark.json"
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nDetails: {output}")


if __name__ == "__main__":
    main(sys.argv[1:])
