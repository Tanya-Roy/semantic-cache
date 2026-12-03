import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from app.answering import Answer, Answerer, create_answerer
from app.cache import SemanticCache, cache_namespace
from app.config import MissingAPIKeyError, Settings
from app.embeddings import Embedder
from app.index import ChunkIndex, ensure_index
from app.request_log import (
    CHECK_FAILED,
    CHECK_PASSED,
    CHECK_REJECTED,
    ERROR,
    HIT,
    MISS,
    RequestLog,
    RequestRecord,
)
from app.retrieval import Retriever
from app.reuse_check import ReuseChecker


@dataclass(frozen=True)
class AskResult:
    question: str
    answer: Answer
    cache_hit: bool
    # Similarity to the closest cached question, whether or not it was close enough.
    similarity: float | None
    matched_question: str | None
    latency_ms: float
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    # On a hit: what producing the reused answer cost, minus what the second check cost.
    saved_usd: float
    # "passed", "rejected" or "failed"; None when no second check was needed.
    reuse_check: str | None = None
    # How many batches of chunks were sent to the LLM; 0 for a hit.
    search_attempts: int = 0
    # Citations removed because their quote was not found in the source.
    dropped_citations: int = 0


class Assistant:
    def __init__(
        self,
        embedder: Embedder,
        index: ChunkIndex,
        cache: SemanticCache,
        answerer: Answerer,
        threshold: float,
        top_k: int,
        request_log: RequestLog | None = None,
        reuse_checker: ReuseChecker | None = None,
        search_attempts: int = 1,
    ):
        self.embedder = embedder
        self.index = index
        self.retriever = Retriever(index, max_attempts=search_attempts)
        self.cache = cache
        self.answerer = answerer
        self.threshold = threshold
        self.top_k = top_k
        self.request_log = request_log
        self.reuse_checker = reuse_checker

    def ask(self, question: str) -> AskResult:
        question = question.strip()
        if not question:
            raise ValueError("The question is empty.")
        started = time.perf_counter()
        try:
            result = self._answer(question, started)
        except Exception as error:
            self._record(
                question,
                outcome=ERROR,
                latency_ms=_milliseconds_since(started),
                model=self.answerer.model,
                # Only a rejected reply reports what it used; other failures cost nothing.
                input_tokens=getattr(error, "input_tokens", 0),
                output_tokens=getattr(error, "output_tokens", 0),
                cost_usd=getattr(error, "cost_usd", 0.0),
                error=f"{type(error).__name__}: {error}"[:500],
            )
            raise
        self._record(
            question,
            outcome=HIT if result.cache_hit else MISS,
            similarity=result.similarity,
            matched_question=result.matched_question,
            latency_ms=result.latency_ms,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            saved_usd=result.saved_usd,
            reuse_check=result.reuse_check,
            search_attempts=result.search_attempts,
        )
        return result

    def _record(self, question: str, **fields) -> None:
        if self.request_log is None:
            return
        fields.setdefault("similarity", None)
        fields.setdefault("matched_question", None)
        fields.setdefault("saved_usd", 0.0)
        self.request_log.record(
            RequestRecord(
                asked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                question=question,
                threshold=self.threshold,
                **fields,
            )
        )

    def _answer(self, question: str, started: float) -> AskResult:
        vector = self.embedder.embed([question])[0]
        match = self.cache.nearest(vector)
        similarity = match.similarity if match else None
        spent = _Spent()
        check = None

        if match and match.similarity >= self.threshold:
            check = self._second_check(question, match.entry.question, spent)
            if check in (None, CHECK_PASSED):
                return AskResult(
                    question=question,
                    answer=match.entry.answer,
                    cache_hit=True,
                    similarity=similarity,
                    matched_question=match.entry.question,
                    latency_ms=_milliseconds_since(started),
                    model=match.entry.model,
                    input_tokens=spent.input_tokens,
                    output_tokens=spent.output_tokens,
                    cost_usd=spent.cost_usd,
                    saved_usd=match.entry.cost_usd - spent.cost_usd,
                    reuse_check=check,
                )

        first = final = None
        attempts = 0
        for chunks in self.retriever.batches(question, vector, self.top_k):
            attempts += 1
            try:
                generation = self.answerer.answer(question, chunks)
            except Exception as error:
                spent.add_to(error)
                raise
            spent.add(generation)
            first = first or generation
            # A "not covered" answer may only mean that the search looked in the wrong place.
            if generation.answer.supported:
                final = generation
                break
        final = final or first
        final = replace(
            final, input_tokens=spent.input_tokens, output_tokens=spent.output_tokens, cost_usd=spent.cost_usd
        )
        self.cache.store(question, vector, final)
        return AskResult(
            question=question,
            answer=final.answer,
            cache_hit=False,
            similarity=similarity,
            matched_question=None,
            latency_ms=_milliseconds_since(started),
            model=final.model,
            input_tokens=final.input_tokens,
            output_tokens=final.output_tokens,
            cost_usd=final.cost_usd,
            saved_usd=0.0,
            reuse_check=check,
            search_attempts=attempts,
            dropped_citations=final.dropped_citations,
        )

    def _second_check(self, question: str, cached_question: str, spent: "_Spent") -> str | None:
        """Asks the reuse checker; returns None when no check is needed."""
        if self.reuse_checker is None or _same_text(question, cached_question):
            return None
        try:
            verdict = self.reuse_checker.check(question, cached_question)
        except Exception as error:
            # Without a verdict the cached answer is not trusted; the question is answered afresh.
            spent.add(error)
            return CHECK_FAILED
        spent.add(verdict)
        return CHECK_PASSED if verdict.same else CHECK_REJECTED


class _Spent:
    """Adds up the tokens and cost of every LLM call made for one question."""

    def __init__(self):
        self.input_tokens = 0
        self.output_tokens = 0
        self.cost_usd = 0.0

    def add(self, used) -> None:
        self.input_tokens += getattr(used, "input_tokens", 0)
        self.output_tokens += getattr(used, "output_tokens", 0)
        self.cost_usd += getattr(used, "cost_usd", 0.0)

    def add_to(self, error: Exception) -> None:
        """Makes a failure report everything spent on the question, not only its own call."""
        self.add(error)
        try:
            error.input_tokens, error.output_tokens, error.cost_usd = (
                self.input_tokens, self.output_tokens, self.cost_usd,
            )
        except AttributeError:
            pass


def _same_text(first: str, second: str) -> bool:
    return " ".join(first.split()).casefold() == " ".join(second.split()).casefold()


def _milliseconds_since(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def create_assistant(settings: Settings) -> Assistant:
    answerer = create_answerer(settings)
    embedder = Embedder(settings.embedding_model)
    index = ensure_index(settings, embedder)
    cache = SemanticCache(settings.db_path, cache_namespace(index.fingerprint))
    checker = ReuseChecker(answerer.client, settings.llm_model) if settings.reuse_check else None
    return Assistant(
        embedder,
        index,
        cache,
        answerer,
        settings.similarity_threshold,
        settings.top_k,
        RequestLog(settings.db_path),
        reuse_checker=checker,
        search_attempts=settings.search_attempts,
    )


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not argv:
        raise SystemExit('Usage: python -m app.assistant "first question" "second question" ...')
    try:
        assistant = create_assistant(Settings.from_env())
    except MissingAPIKeyError as error:
        raise SystemExit(str(error))
    # The first embedding is slow because the model warms up; keep that out of the timings.
    assistant.embedder.embed(["warm up"])
    print(f"Threshold {assistant.threshold}, {len(assistant.cache)} answers in the cache\n")

    for question in argv:
        result = assistant.ask(question)
        print(f"Q: {result.question}")
        closest = "cache was empty" if result.similarity is None else f"{result.similarity:.3f}"
        check = f", second check {result.reuse_check}" if result.reuse_check else ""
        if result.cache_hit:
            print(f"   HIT   similarity {closest} with: {result.matched_question}{check}")
            print(f"   {result.latency_ms:.0f} ms, ${result.cost_usd:.6f} (saved ${result.saved_usd:.6f})")
        else:
            print(f"   MISS  closest cached question: {closest}{check}")
            print(
                f"   {result.latency_ms:.0f} ms, {result.input_tokens} + {result.output_tokens} tokens, "
                f"${result.cost_usd:.6f}, {result.search_attempts} search attempt(s)"
            )
        first_line = result.answer.text.strip().splitlines()[0]
        print(f"   A: {first_line[:150]}")
        print(f"   supported: {'yes' if result.answer.supported else 'no'}")
        for citation in result.answer.citations:
            print(f"   [{citation.number}] {citation.chunk_id}: \"{citation.quote}\"")
        print()


if __name__ == "__main__":
    main(sys.argv[1:])
