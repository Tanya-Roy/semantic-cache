import numpy as np
import pytest

from app.embeddings import Embedder, cosine_similarity


def vectors(*rows):
    return np.array(rows, dtype=np.float32)


def test_same_direction_scores_one():
    assert cosine_similarity(vectors(1, 2, 3), vectors([1, 2, 3])) == pytest.approx([1.0])


def test_opposite_direction_scores_minus_one():
    assert cosine_similarity(vectors(1, 2), vectors([-1, -2])) == pytest.approx([-1.0])


def test_unrelated_directions_score_zero():
    assert cosine_similarity(vectors(1, 0), vectors([0, 1])) == pytest.approx([0.0])


def test_length_of_the_vectors_does_not_matter():
    assert cosine_similarity(vectors(1, 1), vectors([10, 10], [0.1, 0.1])) == pytest.approx([1.0, 1.0])


def test_one_score_per_row_in_the_same_order():
    scores = cosine_similarity(vectors(1, 0), vectors([0, 1], [1, 0], [1, 1]))
    assert scores == pytest.approx([0.0, 1.0, 0.7071], abs=1e-4)


def test_a_vector_of_zeros_scores_zero():
    scores = cosine_similarity(vectors(1, 0), vectors([0, 0], [1, 0]))
    assert scores == pytest.approx([0.0, 1.0])


def test_nothing_to_compare_with_gives_no_scores():
    assert cosine_similarity(vectors(1, 0), np.empty((0, 2), dtype=np.float32)).shape == (0,)


@pytest.fixture(scope="module")
def embedder():
    return Embedder("all-MiniLM-L6-v2")


@pytest.mark.model
def test_model_returns_one_vector_of_384_numbers_per_text(embedder):
    result = embedder.embed(["first text", "second text", "third text"])
    assert result.shape == (3, 384)
    assert result.dtype == np.float32


@pytest.mark.model
def test_model_gives_the_same_vector_for_the_same_text(embedder):
    first, second = embedder.embed(["How do I declare a path parameter?"] * 2)
    assert cosine_similarity(first, second[None, :]) == pytest.approx([1.0], abs=1e-5)


@pytest.mark.model
def test_model_scores_a_paraphrase_above_an_unrelated_question(embedder):
    question, paraphrase, unrelated = embedder.embed(
        [
            "How do I declare a path parameter?",
            "What is the way to define a path parameter?",
            "How do I deploy with Docker?",
        ]
    )
    paraphrase_score, unrelated_score = cosine_similarity(question, np.stack([paraphrase, unrelated]))
    assert paraphrase_score > 0.8
    assert unrelated_score < 0.3
