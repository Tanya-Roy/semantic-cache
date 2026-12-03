"""The second check before reuse, and the search that looks further after "not covered"."""

import sqlite3
from contextlib import closing

import pytest

from app.answering import Answer, Citation, Generation, LLMResponseError
from app.assistant import Assistant
from app.cache import SemanticCache
from app.config import Settings
from app.request_log import RequestLog
from app.reuse_check import ReuseVerdict
from fakes import FakeAnswerer, FakeEmbedder, make_index


class FakeChecker:
    model = "claude-haiku-5-5"

    def __init__(self, same: bool = True, failure: Exception | None = None):
        self.same = same
        self.failure = failure
        self.calls: list[tuple[str, str]] = []

    def check(self, new_question: str, cached_question: str) -> ReuseVerdict:
        self.calls.append((new_question, cached_question))
        if self.failure:
            raise self.failure
        return ReuseVerdict(self.same, input_tokens=600, output_tokens=8, cost_usd=0.000064)


class NotCoveredAtFirst(FakeAnswerer):
    """Says "not covered" until the batch contains a chosen chunk."""

    def __init__(self, needed_chunk: str | None):
        super().__init__()
        self.needed_chunk = needed_chunk

    def answer(self, question, chunks):
        generation = super().answer(question, chunks)
        if self.needed_chunk in [chunk.chunk_id for chunk in chunks]:
            return generation
        answer = Answer(text="The excerpts do not cover this.", supported=False, citations=[])
        return Generation(answer, generation.model, 1000, 60, 0.00013, generation.sources)


def make_assistant(tmp_path, answerer=None, checker=None, attempts=1) -> Assistant:
    database = tmp_path / "checks.db"
    return Assistant(
        FakeEmbedder(), make_index(), SemanticCache(database, "docs-v1"), answerer or FakeAnswerer(),
        threshold=0.85, top_k=2, request_log=RequestLog(database), reuse_checker=checker,
        search_attempts=attempts,
    )


def test_a_reuse_that_passes_the_check_is_a_hit_that_costs_only_the_check(tmp_path):
    checker = FakeChecker(same=True)
    assistant = make_assistant(tmp_path, checker=checker)
    assistant.ask("How do I declare a path?")

    result = assistant.ask("What is the way to declare a path?")

    assert result.cache_hit is True
    assert result.reuse_check == "passed"
    assert checker.calls == [("What is the way to declare a path?", "How do I declare a path?")]
    assert (result.input_tokens, result.output_tokens) == (600, 8)
    assert result.cost_usd == pytest.approx(0.000064)
    assert result.saved_usd == pytest.approx(0.0003 - 0.000064)
    assert result.search_attempts == 0
    assert len(assistant.answerer.calls) == 1


def test_a_reuse_that_fails_the_check_is_answered_afresh_and_stored(tmp_path):
    assistant = make_assistant(tmp_path, checker=FakeChecker(same=False))
    assistant.ask("How do I declare a path?")

    result = assistant.ask("What is the way to declare a path?")

    assert result.cache_hit is False
    assert result.reuse_check == "rejected"
    assert result.similarity == pytest.approx(0.95, abs=1e-4)
    assert result.matched_question is None
    assert result.answer.text == "Answer to: What is the way to declare a path? [1]"
    # The check and the new answer were both paid for.
    assert (result.input_tokens, result.output_tokens) == (1800, 308)
    assert result.cost_usd == pytest.approx(0.0003 + 0.000064)
    assert len(assistant.cache) == 2


def test_an_exact_repeat_needs_no_check(tmp_path):
    checker = FakeChecker(same=False)
    assistant = make_assistant(tmp_path, checker=checker)
    assistant.ask("How do I declare a path?")

    result = assistant.ask("  How do I declare a path?  ")

    assert result.cache_hit is True
    assert result.reuse_check is None
    assert checker.calls == []
    assert result.cost_usd == 0.0


def test_no_check_is_made_below_the_threshold(tmp_path):
    checker = FakeChecker()
    assistant = make_assistant(tmp_path, checker=checker)
    assistant.ask("How do I declare a path?")

    result = assistant.ask("How do I declare a query?")

    assert (result.cache_hit, result.reuse_check) == (False, None)
    assert checker.calls == []


def test_when_the_check_itself_fails_the_cached_answer_is_not_trusted(tmp_path):
    failure = LLMResponseError("The reuse check gave no usable reply", 600, 8, 0.000064)
    assistant = make_assistant(tmp_path, checker=FakeChecker(failure=failure))
    assistant.ask("How do I declare a path?")

    result = assistant.ask("What is the way to declare a path?")

    assert (result.cache_hit, result.reuse_check) == (False, "failed")
    assert result.cost_usd == pytest.approx(0.0003 + 0.000064)


def test_the_check_and_its_verdict_are_logged(tmp_path):
    checker = FakeChecker(same=True)
    assistant = make_assistant(tmp_path, checker=checker)
    assistant.ask("How do I declare a path?")
    assistant.ask("What is the way to declare a path?")
    checker.same = False
    assistant.cache.clear()
    assistant.ask("How do I declare a path?")
    assistant.ask("What is the way to declare a path?")

    records = assistant.request_log.recent()
    assert [(record.outcome, record.reuse_check) for record in records] == [
        ("miss", None), ("hit", "passed"), ("miss", None), ("miss", "rejected"),
    ]
    stats = assistant.request_log.stats()
    assert (stats.reuse_checks_passed, stats.reuse_checks_rejected, stats.reuse_checks_failed) == (1, 1, 0)


def test_the_search_looks_further_when_the_first_chunks_have_no_answer(tmp_path):
    # With k=2 the first batch is chunks 1 and 2; chunk 5 only comes up in a later batch.
    answerer = NotCoveredAtFirst(needed_chunk="guide.md#5")
    assistant = make_assistant(tmp_path, answerer=answerer, attempts=3)

    result = assistant.ask("How do I declare a path?")

    assert result.answer.supported is True
    assert result.search_attempts == len(answerer.calls) > 1
    assert "guide.md#5" in [chunk.chunk_id for chunk in answerer.calls[-1][1]]
    # All attempts are paid for and reported together.
    failed_attempts = result.search_attempts - 1
    assert result.input_tokens == failed_attempts * 1000 + 1200
    assert result.cost_usd == pytest.approx(failed_attempts * 0.00013 + 0.0003)
    entry = assistant.cache.entries()[0]
    assert entry.cost_usd == pytest.approx(result.cost_usd)
    assert "guide.md#5" in entry.sources
    assert assistant.request_log.recent()[0].search_attempts == result.search_attempts
    assert assistant.request_log.stats().searches_repeated == 1


def test_when_no_attempt_finds_an_answer_the_first_not_covered_reply_is_kept(tmp_path):
    answerer = NotCoveredAtFirst(needed_chunk=None)
    assistant = make_assistant(tmp_path, answerer=answerer, attempts=3)

    result = assistant.ask("How do I declare a path?")

    assert result.answer.supported is False
    assert result.search_attempts == 3
    assert result.cost_usd == pytest.approx(3 * 0.00013)
    assert assistant.cache.entries()[0].sources == ("guide.md#1", "guide.md#2")


def test_with_one_attempt_nothing_is_retried(tmp_path):
    answerer = NotCoveredAtFirst(needed_chunk="guide.md#5")
    result = make_assistant(tmp_path, answerer=answerer, attempts=1).ask("How do I declare a path?")
    assert (result.answer.supported, result.search_attempts, len(answerer.calls)) == (False, 1, 1)


def test_a_failure_in_a_later_attempt_reports_everything_spent(tmp_path):
    class FailsSecondTime(NotCoveredAtFirst):
        def answer(self, question, chunks):
            if len(self.calls) == 1:
                self.calls.append((question, chunks))
                raise LLMResponseError("The model stopped early: max_tokens", 900, 2000, 0.00109)
            return super().answer(question, chunks)

    assistant = make_assistant(tmp_path, answerer=FailsSecondTime(needed_chunk=None), attempts=3)
    with pytest.raises(LLMResponseError) as caught:
        assistant.ask("How do I declare a path?")

    assert caught.value.cost_usd == pytest.approx(0.00013 + 0.00109)
    record = assistant.request_log.recent()[0]
    assert (record.outcome, record.input_tokens) == ("error", 1900)
    assert len(assistant.cache) == 0


def test_sources_of_an_answer_are_stored_and_survive_a_restart(tmp_path):
    assistant = make_assistant(tmp_path)
    assistant.ask("How do I declare a path?")
    reopened = SemanticCache(tmp_path / "checks.db", "docs-v1")
    assert reopened.entries()[0].sources == ("guide.md#1", "guide.md#2")


def test_a_database_from_before_these_steps_still_opens(tmp_path):
    database = tmp_path / "old.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE cache_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, index_fingerprint TEXT NOT NULL,
                question TEXT NOT NULL, embedding BLOB NOT NULL, answer_text TEXT NOT NULL, supported INTEGER NOT NULL,
                citations TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL, cost_usd REAL NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE request_log (id INTEGER PRIMARY KEY AUTOINCREMENT, asked_at TEXT NOT NULL,
                question TEXT NOT NULL, outcome TEXT NOT NULL, threshold REAL NOT NULL, similarity REAL,
                matched_question TEXT, latency_ms REAL NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL, cost_usd REAL NOT NULL, saved_usd REAL NOT NULL, error TEXT);
            INSERT INTO request_log (asked_at, question, outcome, threshold, latency_ms, model, input_tokens,
                output_tokens, cost_usd, saved_usd) VALUES ('2026-12-03T10:00:00+00:00', 'old question', 'miss',
                0.85, 2000, 'claude-haiku-5-5', 1200, 300, 0.0003, 0);
            INSERT INTO cache_entries (index_fingerprint, question, embedding, answer_text, supported, citations,
                model, input_tokens, output_tokens, cost_usd, created_at) VALUES ('docs-v1', 'old question', x'0000803f00000000',
                'Old answer [1].', 1, '[{"number": 1, "chunk_id": "guide.md#1", "heading": "Guide", "url": "https://example.com/"}]',
                'claude-haiku-5-5', 1200, 300, 0.0003, '2026-12-03T10:00:00+00:00');
            """
        )

    cache = SemanticCache(database, "docs-v1")
    log = RequestLog(database)

    entry = cache.entries()[0]
    assert (entry.question, entry.sources) == ("old question", ())
    assert entry.answer.citations == [Citation(1, "guide.md#1", "Guide", "https://example.com/")]
    old = log.recent()[0]
    assert (old.question, old.reuse_check, old.search_attempts) == ("old question", None, 0)
    assert log.stats().requests == 1


def test_the_two_new_settings_have_defaults_and_can_be_set():
    assert (Settings().reuse_check, Settings().search_attempts) == (True, 3)
    settings = Settings.from_env({"SEMCACHE_REUSE_CHECK": "off", "SEMCACHE_SEARCH_ATTEMPTS": "1"})
    assert (settings.reuse_check, settings.search_attempts) == (False, 1)
    assert Settings.from_env({"SEMCACHE_REUSE_CHECK": "ON"}).reuse_check is True
    with pytest.raises(ValueError, match="'on' or 'off'"):
        Settings.from_env({"SEMCACHE_REUSE_CHECK": "maybe"})
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env({"SEMCACHE_SEARCH_ATTEMPTS": "0"})
