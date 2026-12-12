"""Compares embedding models for the cache on the question set, without any LLM call.

    python -m scripts.compare_embedding_models                      the configured cache model
    python -m scripts.compare_embedding_models all-MiniLM-L6-v2 all-mpnet-base-v2

For every model the 100 questions are replayed in the usual order, twice per threshold:
with the threshold alone deciding, and with a perfect second check, which accepts a cached
question exactly when it has the same intent. The real check is an LLM and rejects some true
paraphrases, so the second number is the most the cache could reach, not what it reaches.
"""

import argparse
import json
import sys
import time

import numpy as np

from app.config import Settings
from app.embeddings import Embedder, cosine_similarity
from scripts.replay import DEFAULT_SEED, RESULTS_DIR, Question, load_questions, order_questions

THRESHOLDS = (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95)


def simulate(
    questions: list[Question], vectors: np.ndarray, threshold: float, max_candidates: int = 1,
    perfect_check: bool = True,
) -> dict:
    """Replays the questions against a cache that starts empty and counts what it would do.

    `vectors[i]` belongs to `questions[i]`. Without the check, the closest cached question
    at or above the threshold is reused whatever it is about.
    """
    cached: list[int] = []
    hits = wrong = checks = rejected = paraphrase_hits = 0
    for position, question in enumerate(questions):
        candidates: list[int] = []
        if cached:
            scores = cosine_similarity(vectors[position], vectors[cached])
            best = np.argsort(-scores, kind="stable")[:max_candidates]
            candidates = [cached[i] for i in best if scores[i] >= threshold]
        reused = None
        for candidate in candidates:
            same = questions[candidate].intent == question.intent
            if not perfect_check:
                reused = candidate
                wrong += not same
                break
            checks += 1
            if same:
                reused = candidate
                break
            rejected += 1
        if reused is None:
            cached.append(position)
            continue
        hits += 1
        paraphrase_hits += question.kind == "paraphrase" and questions[reused].intent == question.intent
    return {
        "threshold": threshold,
        "max_candidates": max_candidates,
        "perfect_check": perfect_check,
        "hits": hits,
        "wrong_reuses": wrong,
        "paraphrase_hits": paraphrase_hits,
        "checks": checks,
        "rejected_checks": rejected,
    }


def compare_model(
    questions: list[Question], vectors: np.ndarray, thresholds=THRESHOLDS, max_candidates: int = 3
) -> list[dict]:
    rows = []
    for threshold in thresholds:
        alone = simulate(questions, vectors, threshold, perfect_check=False)
        closest = simulate(questions, vectors, threshold, max_candidates=1)
        several = simulate(questions, vectors, threshold, max_candidates=max_candidates)
        rows.append(
            {
                "threshold": threshold,
                "threshold_alone": {key: alone[key] for key in ("hits", "wrong_reuses")},
                "check_closest": {key: closest[key] for key in ("hits", "checks", "rejected_checks")},
                "check_several": {key: several[key] for key in ("hits", "checks", "rejected_checks")},
            }
        )
    return rows


def time_per_question(embedder: Embedder, texts: list[str]) -> float:
    """Average milliseconds to embed one question, asked one at a time as the assistant does."""
    embedder.embed(["warm up"])
    started = time.perf_counter()
    for text in texts:
        embedder.embed([text])
    return (time.perf_counter() - started) * 1000 / len(texts)


def format_model(name: str, rows: list[dict], milliseconds: float, dimensions: int, max_candidates: int) -> str:
    lines = [
        f"{name}: {dimensions} numbers per text, {milliseconds:.0f} ms per question",
        f"{'':>9}  threshold alone    perfect check, closest only   perfect check, best {max_candidates}",
        f"{'threshold':>9}  {'hits':>4}  {'wrong':>5}    {'hits':>4}  {'checks':>6}  {'rejected':>8}       "
        f"{'hits':>4}  {'checks':>6}  {'rejected':>8}",
    ]
    for row in rows:
        alone, closest, several = row["threshold_alone"], row["check_closest"], row["check_several"]
        lines.append(
            f"{row['threshold']:>9.2f}  {alone['hits']:>4}  {alone['wrong_reuses']:>5}    "
            f"{closest['hits']:>4}  {closest['checks']:>6}  {closest['rejected_checks']:>8}       "
            f"{several['hits']:>4}  {several['checks']:>6}  {several['rejected_checks']:>8}"
        )
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Compare embedding models for the cache.")
    parser.add_argument("models", nargs="*", help="model names (default: the configured cache model)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="order of the questions")
    parser.add_argument("--candidates", type=int, default=3, help="cached questions checked per question")
    arguments = parser.parse_args(argv)

    settings = Settings.from_env()
    models = arguments.models or [settings.cache_embedding_model or settings.embedding_model]
    questions = order_questions(load_questions(), arguments.seed)
    texts = [question.question for question in questions]
    report = {"seed": arguments.seed, "max_candidates": arguments.candidates, "models": {}}
    for name in models:
        embedder = Embedder(name)
        vectors = embedder.embed(texts)
        milliseconds = time_per_question(embedder, texts)
        rows = compare_model(questions, vectors, max_candidates=arguments.candidates)
        print(format_model(name, rows, milliseconds, vectors.shape[1], arguments.candidates) + "\n")
        report["models"][name] = {
            "dimensions": int(vectors.shape[1]), "ms_per_question": milliseconds, "thresholds": rows,
        }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output = RESULTS_DIR / "embedding-models.json"
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Details: {output}")


if __name__ == "__main__":
    main(sys.argv[1:])
