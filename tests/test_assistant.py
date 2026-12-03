import pytest

from app.answering import LLMResponseError
from app.assistant import Assistant
from app.cache import SemanticCache
from app.request_log import RequestLog
from fakes import FakeAnswerer, FakeEmbedder, make_index, uncited_reply_error


@pytest.fixture
def answerer():
    return FakeAnswerer()


@pytest.fixture
def assistant(tmp_path, answerer):
    cache = SemanticCache(tmp_path / "cache.db", "docs-v1")
    log = RequestLog(tmp_path / "cache.db")
    return Assistant(FakeEmbedder(), make_index(), cache, answerer, threshold=0.85, top_k=4, request_log=log)


def test_a_new_question_is_a_miss_that_calls_the_llm_and_stores_the_answer(assistant, answerer):
    result = assistant.ask("How do I declare a path?")

    assert result.cache_hit is False
    assert result.similarity is None
    assert result.matched_question is None
    assert result.answer.text == "Answer to: How do I declare a path? [1]"
    assert (result.input_tokens, result.output_tokens) == (1200, 300)
    assert result.cost_usd == pytest.approx(0.0003)
    assert result.saved_usd == 0.0
    assert result.latency_ms >= 0
    assert len(answerer.calls) == 1
    assert len(assistant.cache) == 1


def test_the_llm_gets_the_four_most_similar_chunks(assistant, answerer):
    assistant.ask("How do I declare a path?")
    _, chunks = answerer.calls[0]
    assert [chunk.chunk_id for chunk in chunks] == ["guide.md#1", "guide.md#2", "guide.md#3", "guide.md#4"]


def test_the_same_question_again_is_a_hit_without_an_llm_call(assistant, answerer):
    first = assistant.ask("How do I declare a path?")
    second = assistant.ask("How do I declare a path?")

    assert second.cache_hit is True
    assert second.answer == first.answer
    assert second.similarity == pytest.approx(1.0)
    assert second.matched_question == "How do I declare a path?"
    assert (second.input_tokens, second.output_tokens, second.cost_usd) == (0, 0, 0.0)
    assert second.saved_usd == pytest.approx(0.0003)
    assert len(answerer.calls) == 1
    assert len(assistant.cache) == 1


def test_a_paraphrase_above_the_threshold_reuses_the_stored_answer(assistant, answerer):
    assistant.ask("How do I declare a path?")
    result = assistant.ask("What is the way to declare a path?")

    assert result.cache_hit is True
    assert result.similarity == pytest.approx(0.95, abs=1e-4)
    assert result.matched_question == "How do I declare a path?"
    assert result.answer.text == "Answer to: How do I declare a path? [1]"
    assert len(answerer.calls) == 1


def test_a_question_below_the_threshold_is_a_miss_and_reports_how_close_it_was(assistant, answerer):
    assistant.ask("How do I declare a path?")
    result = assistant.ask("How do I declare a query?")

    assert result.cache_hit is False
    assert result.similarity == pytest.approx(0.80, abs=1e-4)
    assert result.matched_question is None
    assert result.answer.text == "Answer to: How do I declare a query? [1]"
    assert len(answerer.calls) == 2
    assert len(assistant.cache) == 2


def test_the_threshold_decides_between_hit_and_miss(assistant, answerer):
    assistant.ask("How do I declare a path?")

    assistant.threshold = 0.96
    assert assistant.ask("What is the way to declare a path?").cache_hit is False

    assistant.cache.clear()
    assistant.ask("How do I declare a path?")
    assistant.threshold = 0.94
    assert assistant.ask("What is the way to declare a path?").cache_hit is True


def test_a_similarity_equal_to_the_threshold_is_a_hit(assistant):
    assistant.threshold = 1.0
    assistant.ask("How do I deploy?")
    assert assistant.ask("How do I deploy?").cache_hit is True


def test_a_failed_llm_call_is_not_cached(assistant, answerer):
    answerer.failure = uncited_reply_error()
    with pytest.raises(LLMResponseError):
        assistant.ask("How do I declare a path?")
    assert len(assistant.cache) == 0

    answerer.failure = None
    assert assistant.ask("How do I declare a path?").cache_hit is False


def test_spaces_around_the_question_are_ignored_and_an_empty_question_is_rejected(assistant, answerer):
    assert assistant.ask("  How do I declare a path?\n").question == "How do I declare a path?"
    with pytest.raises(ValueError, match="empty"):
        assistant.ask("   ")
    assert len(answerer.calls) == 1


def test_every_request_is_logged_with_outcome_latency_tokens_and_cost(assistant):
    assistant.ask("How do I declare a path?")
    assistant.ask("What is the way to declare a path?")
    assistant.ask("How do I declare a query?")

    first, second, third = assistant.request_log.recent()

    assert (first.outcome, first.similarity, first.matched_question) == ("miss", None, None)
    assert (first.input_tokens, first.output_tokens) == (1200, 300)
    assert first.cost_usd == pytest.approx(0.0003)
    assert first.saved_usd == 0.0
    assert first.question == "How do I declare a path?"
    assert first.threshold == 0.85
    assert first.model == "claude-haiku-5-5"
    assert first.latency_ms >= 0
    assert first.error is None

    assert second.outcome == "hit"
    assert second.similarity == pytest.approx(0.95, abs=1e-4)
    assert second.matched_question == "How do I declare a path?"
    assert (second.input_tokens, second.output_tokens, second.cost_usd) == (0, 0, 0.0)
    assert second.saved_usd == pytest.approx(0.0003)

    assert third.outcome == "miss"
    assert third.similarity == pytest.approx(0.80, abs=1e-4)


def test_a_failed_request_is_logged_with_what_the_rejected_reply_cost(assistant, answerer):
    answerer.failure = uncited_reply_error()
    with pytest.raises(LLMResponseError):
        assistant.ask("How do I declare a path?")

    (record,) = assistant.request_log.recent()

    assert record.outcome == "error"
    assert "without citing" in record.error
    assert (record.input_tokens, record.output_tokens) == (1100, 200)
    assert record.cost_usd == pytest.approx(0.00021)


def test_a_failure_before_any_reply_is_logged_with_no_cost(assistant, answerer):
    answerer.failure = ConnectionError("network down")
    with pytest.raises(ConnectionError):
        assistant.ask("How do I declare a path?")

    (record,) = assistant.request_log.recent()

    assert record.outcome == "error"
    assert record.error == "ConnectionError: network down"
    assert (record.input_tokens, record.output_tokens, record.cost_usd) == (0, 0, 0.0)
