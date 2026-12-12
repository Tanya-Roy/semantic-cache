import numpy as np
import pytest

from app.answering import Answer, Citation, Generation
from app.cache import SemanticCache, cache_namespace


def vector(*numbers) -> np.ndarray:
    return np.array(numbers, dtype=np.float32)


def make_generation(text="Use braces [1].", supported=True, cost=0.0003) -> Generation:
    citations = (
        [Citation(1, "guide.md#1", "Guide > Paths", "https://example.com/guide/#paths")]
        if supported
        else []
    )
    return Generation(
        answer=Answer(text=text, supported=supported, citations=citations),
        model="claude-haiku-5-5",
        input_tokens=1200,
        output_tokens=300,
        cost_usd=cost,
    )


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "nested" / "cache.db"


def test_an_empty_cache_has_no_nearest_entry(db_path):
    cache = SemanticCache(db_path, "docs-v1")
    assert len(cache) == 0
    assert cache.nearest(vector(1, 0)) is None


def test_a_stored_answer_comes_back_complete(db_path):
    cache = SemanticCache(db_path, "docs-v1")
    generation = make_generation()

    stored = cache.store("How do I declare a path?", vector(1, 0), generation)
    match = cache.nearest(vector(1, 0))

    assert match.similarity == pytest.approx(1.0)
    assert match.entry == stored
    assert match.entry.question == "How do I declare a path?"
    assert match.entry.answer == generation.answer
    assert match.entry.model == "claude-haiku-5-5"
    assert (match.entry.input_tokens, match.entry.output_tokens) == (1200, 300)
    assert match.entry.cost_usd == pytest.approx(0.0003)


def test_nearest_picks_the_most_similar_question(db_path):
    cache = SemanticCache(db_path, "docs-v1")
    cache.store("about paths", vector(1, 0), make_generation("paths"))
    cache.store("about queries", vector(0, 1), make_generation("queries"))
    cache.store("about both", vector(1, 1), make_generation("both"))

    match = cache.nearest(vector(0.1, 1))

    assert match.entry.question == "about queries"
    assert match.similarity == pytest.approx(0.995, abs=1e-3)


def test_entries_are_still_there_after_a_restart(db_path):
    SemanticCache(db_path, "docs-v1").store("about paths", vector(1, 0), make_generation())

    reopened = SemanticCache(db_path, "docs-v1")

    assert len(reopened) == 1
    match = reopened.nearest(vector(1, 0))
    assert match.entry.question == "about paths"
    assert match.entry.answer == make_generation().answer
    assert match.similarity == pytest.approx(1.0)


def test_an_answer_that_says_not_covered_is_stored_without_citations(db_path):
    cache = SemanticCache(db_path, "docs-v1")
    cache.store("about kafka", vector(1, 0), make_generation("Not covered.", supported=False))

    entry = SemanticCache(db_path, "docs-v1").nearest(vector(1, 0)).entry

    assert entry.answer.supported is False
    assert entry.answer.citations == []


def test_entries_from_another_index_are_ignored_but_kept(db_path):
    SemanticCache(db_path, "docs-v1").store("about paths", vector(1, 0), make_generation())

    other = SemanticCache(db_path, "docs-v2")
    assert len(other) == 0
    assert other.nearest(vector(1, 0)) is None

    assert len(SemanticCache(db_path, "docs-v1")) == 1


def test_clear_removes_only_the_entries_of_this_index(db_path):
    SemanticCache(db_path, "docs-v1").store("old docs", vector(1, 0), make_generation())
    cache = SemanticCache(db_path, "docs-v2")
    cache.store("new docs", vector(1, 0), make_generation())
    cache.store("new docs again", vector(0, 1), make_generation())

    assert cache.clear() == 2

    assert len(cache) == 0
    assert cache.nearest(vector(1, 0)) is None
    assert len(SemanticCache(db_path, "docs-v2")) == 0
    assert len(SemanticCache(db_path, "docs-v1")) == 1


@pytest.mark.parametrize("kind", ["exact", "hnsw"])
def test_candidates_are_the_most_similar_questions_best_first(db_path, kind):
    cache = SemanticCache(db_path, "docs-v1", vector_index=kind)
    cache.store("about paths", vector(1, 0), make_generation("paths"))
    cache.store("about queries", vector(0, 1), make_generation("queries"))
    cache.store("about both", vector(1, 1), make_generation("both"))

    matches = cache.candidates(vector(1, 0.1), 2)

    assert [match.entry.question for match in matches] == ["about paths", "about both"]
    assert [match.similarity for match in matches] == pytest.approx([0.995, 0.774], abs=1e-3)
    assert len(cache.candidates(vector(1, 0.1), 10)) == 3
    # After a restart the index is filled from the database.
    reopened = SemanticCache(db_path, "docs-v1", vector_index=kind)
    assert [match.entry.question for match in reopened.candidates(vector(1, 0.1), 2)] == ["about paths", "about both"]


def test_the_same_text_is_found_without_a_vector_whatever_its_case_and_spacing(db_path):
    cache = SemanticCache(db_path, "docs-v1")
    stored = cache.store("How do I declare a path?", vector(1, 0), make_generation())
    cache.store("how do i  declare a PATH?", vector(0, 1), make_generation("a later duplicate"))

    assert cache.exact("  how do I declare   a path? ") == stored
    assert cache.exact("How do I declare a path") is None
    assert SemanticCache(db_path, "docs-v1").exact("HOW DO I DECLARE A PATH?") == stored

    cache.clear()
    assert cache.exact("How do I declare a path?") is None


def test_answers_are_tied_to_the_model_that_embedded_their_questions():
    assert cache_namespace("abc") == "abc/answers-v2"
    assert cache_namespace("abc", "some/model") == "abc/answers-v2/questions-some/model"
