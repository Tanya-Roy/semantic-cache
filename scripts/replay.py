"""Replays the question set through the assistant and reports what the cache did.

    python -m scripts.replay                      real run at the configured threshold
    python -m scripts.replay --threshold 0.90     real run at another threshold
    python -m scripts.replay --dry-run            no answers from the LLM: hits and misses only, free
    python -m scripts.replay --dry-run --check on same, but with the real second check before reuse
                                                  (a fraction of a cent)
    python -m scripts.replay --label after        writes replay-<threshold>-after.json, so that an
                                                  earlier result is not overwritten

Every run starts from an empty cache, in its own copy of the database.
"""

import argparse
import json
import random
import shutil
import statistics
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from app.answering import Answer, Generation, create_answerer
from app.assistant import Assistant
from app.cache import SemanticCache, cache_namespace
from app.chunking import Chunk
from app.config import PROJECT_ROOT, MissingAPIKeyError, Settings
from app.embeddings import Embedder
from app.index import ensure_index
from app.request_log import RequestLog
from app.reuse_check import ReuseChecker

QUESTIONS_PATH = PROJECT_ROOT / "eval" / "questions.json"
RESULTS_DIR = PROJECT_ROOT / "eval" / "results"
DEFAULT_SEED = 7
KINDS = ("new", "paraphrase", "lookalike")


@dataclass(frozen=True)
class Question:
    id: str
    intent: str
    kind: str
    refers_to: str | None
    question: str
    # False for the few questions that the documentation does not cover.
    in_docs: bool = True


@dataclass(frozen=True)
class ReplayResult:
    position: int
    id: str
    kind: str
    intent: str
    question: str
    outcome: str
    similarity: float | None
    matched_id: str | None
    matched_intent: str | None
    # Only for hits: true when the reused answer belongs to a question with the same intent.
    correct_reuse: bool | None
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float
    saved_usd: float
    supported: bool | None
    answer: str | None
    error: str | None
    reuse_check: str | None = None
    search_attempts: int = 0
    dropped_citations: int = 0
    checks_made: int = 0


class DryRunAnswerer:
    """Stands in for the LLM. Hits and misses depend only on the questions, so they stay real."""

    model = "dry-run"

    def answer(self, question: str, chunks: list[Chunk]) -> Generation:
        answer = Answer(text="(dry run: no answer was generated)", supported=False, citations=[])
        return Generation(answer=answer, model=self.model, input_tokens=0, output_tokens=0, cost_usd=0.0)


def load_questions(path: Path = QUESTIONS_PATH) -> list[Question]:
    questions = [Question(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    by_id = {question.id: question for question in questions}
    if len(by_id) != len(questions):
        raise ValueError("Two questions have the same id.")
    if len({question.question for question in questions}) != len(questions):
        raise ValueError("Two questions have the same text.")
    first_of_intent: dict[str, Question] = {}
    seen: set[str] = set()
    for question in questions:
        if question.kind not in KINDS:
            raise ValueError(f"{question.id}: unknown kind {question.kind!r}")
        first = first_of_intent.setdefault(question.intent, question)
        seen.add(question.id)
        if question.kind == "new":
            if first is not question or question.refers_to is not None:
                raise ValueError(f"{question.id}: a new question must be the first of its intent")
            continue
        target = by_id.get(question.refers_to)
        if target is None or target.id not in seen or target is question:
            raise ValueError(f"{question.id}: must refer to a question that comes before it in the file")
        if question.kind == "paraphrase" and target.intent != question.intent:
            raise ValueError(f"{question.id}: a paraphrase must have the intent of its original")
        if question.in_docs != first.in_docs:
            raise ValueError(f"{question.id}: in_docs must be the same for all questions of an intent")
        if question.kind == "lookalike" and (first is not question or target.intent == question.intent):
            raise ValueError(f"{question.id}: a lookalike must start a new intent")
    return questions


def order_questions(questions: list[Question], seed: int = DEFAULT_SEED) -> list[Question]:
    """A repeatable random order in which every question comes after the one it refers to."""
    generator = random.Random(seed)
    position: dict[str, float] = {}
    for question in questions:
        earliest = 0.0 if question.refers_to is None else position[question.refers_to]
        # Anywhere between the question it refers to and the end.
        position[question.id] = earliest + generator.random() * (1.0 - earliest)
    return sorted(questions, key=lambda question: position[question.id])


def run_replay(assistant: Assistant, questions: list[Question], progress=None) -> list[ReplayResult]:
    by_text = {question.question: question for question in questions}
    results = []
    for number, question in enumerate(questions, start=1):
        common = dict(
            position=number, id=question.id, kind=question.kind, intent=question.intent,
            question=question.question,
        )
        try:
            asked = assistant.ask(question.question)
        except Exception as error:  # one failed question must not stop the run
            result = ReplayResult(
                **common, outcome="error", similarity=None, matched_id=None, matched_intent=None,
                correct_reuse=None, latency_ms=0.0, input_tokens=getattr(error, "input_tokens", 0),
                output_tokens=getattr(error, "output_tokens", 0), cost_usd=getattr(error, "cost_usd", 0.0),
                saved_usd=0.0, supported=None, answer=None, error=f"{type(error).__name__}: {error}",
            )
        else:
            matched = by_text.get(asked.matched_question) if asked.cache_hit else None
            result = ReplayResult(
                **common,
                outcome="hit" if asked.cache_hit else "miss",
                similarity=asked.similarity,
                matched_id=matched.id if matched else None,
                matched_intent=matched.intent if matched else None,
                correct_reuse=(matched.intent == question.intent) if matched else None,
                latency_ms=asked.latency_ms,
                input_tokens=asked.input_tokens,
                output_tokens=asked.output_tokens,
                cost_usd=asked.cost_usd,
                saved_usd=asked.saved_usd,
                supported=asked.answer.supported,
                answer=asked.answer.text,
                error=None,
                reuse_check=asked.reuse_check,
                search_attempts=asked.search_attempts,
                dropped_citations=asked.dropped_citations,
                checks_made=asked.checks_made,
            )
        results.append(result)
        if progress:
            progress(result)
    return results


def summarize(results: list[ReplayResult], threshold: float) -> dict:
    hits = [result for result in results if result.outcome == "hit"]
    misses = [result for result in results if result.outcome == "miss"]
    errors = [result for result in results if result.outcome == "error"]

    def latency(group: list[ReplayResult]) -> dict | None:
        if not group:
            return None
        values = [result.latency_ms for result in group]
        return {"average_ms": statistics.mean(values), "median_ms": statistics.median(values)}

    by_kind = {}
    for kind in KINDS:
        of_kind = [result for result in results if result.kind == kind]
        kind_hits = [result for result in of_kind if result.outcome == "hit"]
        by_kind[kind] = {
            "questions": len(of_kind),
            "hits": len(kind_hits),
            "correct_reuses": sum(result.correct_reuse is True for result in kind_hits),
            "wrong_reuses": sum(result.correct_reuse is False for result in kind_hits),
        }
    answered = len(hits) + len(misses)
    return {
        "threshold": threshold,
        "questions": len(results),
        "hits": len(hits),
        "misses": len(misses),
        "errors": len(errors),
        "hit_rate": len(hits) / answered if answered else None,
        "hit_latency": latency(hits),
        "miss_latency": latency(misses),
        "input_tokens": sum(result.input_tokens for result in results),
        "output_tokens": sum(result.output_tokens for result in results),
        "cost_usd": sum(result.cost_usd for result in results),
        "saved_usd": sum(result.saved_usd for result in results),
        "correct_reuses": sum(result.correct_reuse is True for result in hits),
        "wrong_reuses": sum(result.correct_reuse is False for result in hits),
        "reuse_checks": {
            verdict: sum(result.reuse_check == verdict for result in results)
            for verdict in ("passed", "rejected", "failed")
        },
        # More than the three numbers above together when a question had several candidates.
        "checks_made": sum(result.checks_made for result in results),
        "searches_repeated": sum(result.search_attempts > 1 for result in results),
        "dropped_citations": sum(result.dropped_citations for result in results),
        "by_kind": by_kind,
    }


def format_report(summary: dict, dry_run: bool) -> str:
    def milliseconds(latency: dict | None) -> str:
        if latency is None:
            return "none"
        return f"average {latency['average_ms']:.0f} ms, median {latency['median_ms']:.0f} ms"

    rate = "none" if summary["hit_rate"] is None else f"{summary['hit_rate']:.0%}"
    lines = [
        f"Threshold {summary['threshold']}" + ("  (dry run: no LLM calls)" if dry_run else ""),
        f"Questions: {summary['questions']}  hits: {summary['hits']}  misses: {summary['misses']}  "
        f"errors: {summary['errors']}",
        f"Hit rate: {rate}",
        f"Latency of hits:   {milliseconds(summary['hit_latency'])}",
        f"Latency of misses: {milliseconds(summary['miss_latency'])}",
        f"Tokens: {summary['input_tokens']} in, {summary['output_tokens']} out",
        f"Cost: ${summary['cost_usd']:.6f}   saved by the cache: ${summary['saved_usd']:.6f}",
        f"Reuses: {summary['correct_reuses']} correct, {summary['wrong_reuses']} wrong",
        f"Second check before reuse: {summary['reuse_checks']['passed']} passed, "
        f"{summary['reuse_checks']['rejected']} rejected, {summary['reuse_checks']['failed']} failed "
        f"({summary['checks_made']} checks made)",
        f"Searches that had to look further: {summary['searches_repeated']}",
        f"Citations dropped because the quote was not in the source: {summary['dropped_citations']}",
        "",
        f"{'kind':<11}{'questions':>10}{'hits':>6}{'correct':>9}{'wrong':>7}",
    ]
    for kind, row in summary["by_kind"].items():
        lines.append(
            f"{kind:<11}{row['questions']:>10}{row['hits']:>6}{row['correct_reuses']:>9}{row['wrong_reuses']:>7}"
        )
    return "\n".join(lines)


def prepare_database(source: Path, target: Path, fingerprint: str, question_model: str | None = None) -> None:
    """Copies the database, so the index does not have to be built again, and empties cache and log."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    SemanticCache(target, cache_namespace(fingerprint, question_model)).clear()
    RequestLog(target).clear()


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Replay the question set through the cache.")
    parser.add_argument("--threshold", type=float, help="similarity threshold (default: the configured one)")
    parser.add_argument("--dry-run", action="store_true", help="no LLM calls; hits and misses only")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="order of the questions")
    parser.add_argument("--limit", type=int, help="only the first N questions")
    parser.add_argument("--check", choices=("on", "off"), help="second check before reuse (default: the setting; off in a dry run)")
    parser.add_argument("--attempts", type=int, help="search attempts per question (default: the setting; 1 in a dry run)")
    parser.add_argument("--label", help="added to the names of the result file and the database")
    parser.add_argument("--cache-model", help="embedding model for the cached questions (default: the setting)")
    parser.add_argument("--candidates", type=int, help="cached questions examined per question (default: the setting)")
    arguments = parser.parse_args(argv)

    settings = Settings.from_env()
    if arguments.cache_model:
        settings = replace(settings, cache_embedding_model=arguments.cache_model)
    candidates = arguments.candidates or settings.reuse_candidates
    threshold = settings.similarity_threshold if arguments.threshold is None else arguments.threshold
    use_check = settings.reuse_check and not arguments.dry_run if arguments.check is None else arguments.check == "on"
    attempts = arguments.attempts or (1 if arguments.dry_run else settings.search_attempts)
    try:
        real = None if arguments.dry_run and not use_check else create_answerer(settings)
    except MissingAPIKeyError as error:
        raise SystemExit(str(error))
    answerer = DryRunAnswerer() if arguments.dry_run else real
    checker = ReuseChecker(real.client, settings.llm_model) if use_check else None

    questions = order_questions(load_questions(), arguments.seed)[: arguments.limit]
    embedder = Embedder(settings.embedding_model)
    index = ensure_index(settings, embedder)
    name = f"replay-{threshold:.2f}" + ("-dry" if arguments.dry_run else "")
    name += f"-{arguments.label}" if arguments.label else ""
    database = settings.db_path.with_name(f"{name}.db")
    cache_model = settings.separate_cache_model
    prepare_database(settings.db_path, database, index.fingerprint, cache_model)
    cache = SemanticCache(database, cache_namespace(index.fingerprint, cache_model), settings.vector_index)
    assistant = Assistant(
        embedder, index, cache, answerer, threshold,
        settings.top_k, RequestLog(database), reuse_checker=checker, search_attempts=attempts,
        cache_embedder=Embedder(cache_model) if cache_model else None, reuse_candidates=candidates,
    )
    assistant.warm_up()

    def progress(result: ReplayResult) -> None:
        similarity = "  -  " if result.similarity is None else f"{result.similarity:.3f}"
        note = ""
        if result.reuse_check == "rejected":
            note = "  second check rejected the reuse"
        if result.search_attempts > 1:
            note += f"  {result.search_attempts} search attempts"
        if result.correct_reuse is False:
            note += f"  WRONG REUSE of {result.matched_id} ({result.matched_intent})"
        print(
            f"{result.position:>3} {result.id} {result.kind:<10} {result.outcome:<5} {similarity} "
            f"{result.latency_ms:>6.0f} ms  {result.question}{note}"
        )

    results = run_replay(assistant, questions, progress)
    summary = summarize(results, threshold)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output = RESULTS_DIR / f"{name}.json"
    output.write_text(
        json.dumps({"summary": summary, "seed": arguments.seed, "model": answerer.model,
                    "reuse_check": use_check, "search_attempts": attempts,
                    "cache_embedding_model": cache_model or settings.embedding_model,
                    "reuse_candidates": candidates, "vector_index": settings.vector_index,
                    "results": [asdict(result) for result in results]}, indent=2) + "\n",
        encoding="utf-8",
    )
    print("\n" + format_report(summary, arguments.dry_run))
    print(f"\nDetails: {output}")


if __name__ == "__main__":
    main(sys.argv[1:])
