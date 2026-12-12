"""Repeats of the same text, several candidates for reuse, and a cache with its own embedding model."""

import numpy as np
import pytest

from app.answering import LLMResponseError
from app.assistant import Assistant
from app.cache import SemanticCache
from app.config import Settings
from app.request_log import RequestLog
from app.reuse_check import ReuseVerdict
from fakes import VECTORS, FakeAnswerer, at_angle, make_index

PATH, PATH_AGAIN, _, DEPLOY = VECTORS
# Close to both path questions: 0.99 to the first, about 0.985 to the second.
PATH_THIRD = "How can a path be declared?"


class CountingEmbedder:
    def __init__(self, vectors: dict[str, list[float]], model_name: str = "fake-model"):
        self.vectors = vectors
        self.model_name = model_name
        self.texts: list[str] = []

    def embed(self, texts: list[str]) -> np.ndarray:
        self.texts += texts
        return np.array([self.vectors[text] for text in texts], dtype=np.float32)


class PickyChecker:
    """Accepts a reuse only when the cached question is one of the chosen ones."""

    def __init__(self, accepted: set[str], failure: Exception | None = None):
        self.accepted = accepted
        self.failure = failure
        self.calls: list[tuple[str, str]] = []

    def check(self, new_question: str, cached_question: str) -> ReuseVerdict:
        self.calls.append((new_question, cached_question))
        if self.failure:
            raise self.failure
        return ReuseVerdict(cached_question in self.accepted, input_tokens=600, output_tokens=8, cost_usd=0.000064)


def make_assistant(tmp_path, checker=None, candidates=3, cache_embedder=None, embedder=None) -> Assistant:
    database = tmp_path / "candidates.db"
    return Assistant(
        embedder or CountingEmbedder({**VECTORS, PATH_THIRD: at_angle(0.99)}), make_index(),
        SemanticCache(database, "docs-v1"), FakeAnswerer(), threshold=0.85, top_k=2,
        request_log=RequestLog(database), reuse_checker=checker, cache_embedder=cache_embedder,
        reuse_candidates=candidates,
    )


def with_two_path_questions_cached(assistant: Assistant) -> None:
    # The checker accepts neither for the other, so both get an entry of their own.
    assistant.ask(PATH)
    assistant.ask(PATH_AGAIN)
    assert len(assistant.cache) == 2


def test_the_same_text_again_is_a_hit_without_an_embedding(tmp_path):
    assistant = make_assistant(tmp_path, checker=PickyChecker(set()))
    assistant.ask(PATH)
    embedded = list(assistant.embedder.texts)

    result = assistant.ask("  how do I declare a  PATH? ")

    assert result.cache_hit is True
    assert (result.similarity, result.matched_question) == (1.0, PATH)
    assert (result.reuse_check, result.checks_made, result.cost_usd) == (None, 0, 0.0)
    assert assistant.embedder.texts == embedded
    assert assistant.reuse_checker.calls == []
    assert len(assistant.answerer.calls) == 1


def test_when_the_closest_question_is_rejected_the_next_closest_is_tried(tmp_path):
    checker = PickyChecker(accepted={PATH_AGAIN})
    assistant = make_assistant(tmp_path, checker=checker)
    with_two_path_questions_cached(assistant)
    checker.calls.clear()

    result = assistant.ask(PATH_THIRD)

    assert checker.calls == [(PATH_THIRD, PATH), (PATH_THIRD, PATH_AGAIN)]
    assert result.cache_hit is True
    assert result.matched_question == PATH_AGAIN
    # The similarity reported is the one to the question whose answer is reused.
    assert result.similarity == pytest.approx(0.9846, abs=1e-3)
    assert (result.reuse_check, result.checks_made) == ("passed", 2)
    # Both checks are paid for.
    assert result.cost_usd == pytest.approx(2 * 0.000064)
    assert result.saved_usd == pytest.approx(0.0003 + 0.000064 - 2 * 0.000064)
    assert len(assistant.cache) == 2


def test_with_one_candidate_a_rejection_is_final(tmp_path):
    checker = PickyChecker(accepted={PATH_AGAIN})
    assistant = make_assistant(tmp_path, checker=checker, candidates=1)
    with_two_path_questions_cached(assistant)
    checker.calls.clear()

    result = assistant.ask(PATH_THIRD)

    assert checker.calls == [(PATH_THIRD, PATH)]
    assert (result.cache_hit, result.reuse_check, result.checks_made) == (False, "rejected", 1)
    assert result.similarity == pytest.approx(0.99, abs=1e-4)


def test_when_every_candidate_is_rejected_the_question_is_answered_afresh(tmp_path):
    checker = PickyChecker(accepted=set())
    assistant = make_assistant(tmp_path, checker=checker)
    with_two_path_questions_cached(assistant)

    result = assistant.ask(PATH_THIRD)

    assert (result.cache_hit, result.reuse_check, result.checks_made) == (False, "rejected", 2)
    assert result.cost_usd == pytest.approx(0.0003 + 2 * 0.000064)
    assert len(assistant.cache) == 3
    assert assistant.request_log.recent()[-1].reuse_check == "rejected"


def test_candidates_below_the_threshold_are_not_checked(tmp_path):
    checker = PickyChecker(accepted=set())
    assistant = make_assistant(tmp_path, checker=checker)
    assistant.ask(PATH)
    assistant.ask(DEPLOY)
    checker.calls.clear()

    # 0.95 to the path question and 0.31 to the other one, which is below 0.85.
    result = assistant.ask(PATH_AGAIN)

    assert checker.calls == [(PATH_AGAIN, PATH)]
    assert result.checks_made == 1


def test_a_check_that_fails_is_not_repeated_on_the_next_candidate(tmp_path):
    checker = PickyChecker(accepted=set())
    assistant = make_assistant(tmp_path, checker=checker)
    with_two_path_questions_cached(assistant)
    checker.calls.clear()
    checker.failure = LLMResponseError("The reuse check gave no usable reply", 600, 8, 0.000064)

    result = assistant.ask(PATH_THIRD)

    assert len(checker.calls) == 1
    assert (result.cache_hit, result.reuse_check, result.checks_made) == (False, "failed", 1)


def test_without_a_checker_the_closest_candidate_is_reused(tmp_path):
    assistant = make_assistant(tmp_path, checker=None)
    assistant.ask(PATH)

    result = assistant.ask(PATH_THIRD)

    assert (result.cache_hit, result.matched_question, result.checks_made) == (True, PATH, 0)


def test_the_cache_can_compare_questions_with_a_model_of_its_own(tmp_path):
    # For the search model the two questions are far apart, for the cache model they are close.
    search = CountingEmbedder({PATH: [1.0, 0.0], PATH_AGAIN: [0.0, 1.0]}, "search-model")
    cache_model = CountingEmbedder({PATH: [1.0, 0.0, 0.0], PATH_AGAIN: [0.9, 0.1, 0.0]}, "cache-model")
    assistant = make_assistant(tmp_path, embedder=search, cache_embedder=cache_model)

    first = assistant.ask(PATH)
    second = assistant.ask(PATH_AGAIN)

    assert (first.cache_hit, second.cache_hit) == (False, True)
    assert second.similarity == pytest.approx(0.994, abs=1e-3)
    # The search embedded only the question that had to be answered from the docs.
    assert search.texts == [PATH]
    assert cache_model.texts == [PATH, PATH_AGAIN]
    # The chunks came from the search model's vector: chunk 1 is closest to [1, 0].
    assert [chunk.chunk_id for chunk in assistant.answerer.calls[0][1]] == ["guide.md#1", "guide.md#2"]
    assert SemanticCache(tmp_path / "candidates.db", "docs-v1").candidates(np.array([1, 0, 0]), 1)[0].similarity == 1.0


def test_with_one_model_the_question_is_embedded_once(tmp_path):
    assistant = make_assistant(tmp_path)
    assistant.ask(PATH)
    assert assistant.embedder.texts == [PATH]
    assert assistant.cache_embedder is assistant.embedder


def test_warming_up_uses_each_model_once(tmp_path):
    vectors = {"warm up": [1.0, 0.0]}
    search, cache_model = CountingEmbedder(vectors), CountingEmbedder(vectors)
    make_assistant(tmp_path, embedder=search, cache_embedder=cache_model).warm_up()
    make_assistant(tmp_path, embedder=search).warm_up()
    assert (search.texts, cache_model.texts) == (["warm up", "warm up"], ["warm up"])


def test_the_new_settings_have_defaults_and_can_be_set():
    defaults = Settings()
    assert (defaults.reuse_candidates, defaults.vector_index) == (3, "exact")
    settings = Settings.from_env(
        {"SEMCACHE_REUSE_CANDIDATES": "1", "SEMCACHE_VECTOR_INDEX": "HNSW", "SEMCACHE_CACHE_EMBEDDING_MODEL": "other"}
    )
    assert (settings.reuse_candidates, settings.vector_index, settings.cache_embedding_model) == (1, "hnsw", "other")
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env({"SEMCACHE_REUSE_CANDIDATES": "0"})
    with pytest.raises(ValueError, match="exact, hnsw"):
        Settings.from_env({"SEMCACHE_VECTOR_INDEX": "fast"})


def test_the_cache_has_a_model_of_its_own_only_when_it_differs_from_the_search_model():
    assert Settings(embedding_model="a", cache_embedding_model="b").separate_cache_model == "b"
    assert Settings(embedding_model="a", cache_embedding_model="a").separate_cache_model is None
    assert Settings(embedding_model="a", cache_embedding_model=None).separate_cache_model is None
