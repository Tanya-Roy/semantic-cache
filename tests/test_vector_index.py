import numpy as np
import pytest

from app.embeddings import cosine_similarity
from app.vector_index import KINDS, ExactIndex, HNSWIndex, create_vector_index


def rows(*vectors) -> np.ndarray:
    return np.array(vectors, dtype=np.float32)


def vec(*numbers) -> np.ndarray:
    return np.array(numbers, dtype=np.float32)


def random_vectors(count: int, dimensions: int = 16, seed: int = 3) -> np.ndarray:
    return np.random.default_rng(seed).normal(size=(count, dimensions)).astype(np.float32)


@pytest.fixture(params=KINDS)
def index(request):
    return create_vector_index(request.param)


def test_an_empty_index_finds_nothing(index):
    positions, scores = index.search(vec(1, 0), 3)
    assert len(index) == 0
    assert (len(positions), len(scores)) == (0, 0)


def test_the_most_similar_vectors_come_first_with_their_cosine_similarity(index):
    # Lengths differ on purpose: similarity is about direction only.
    index.add(rows([0, 5], [3, 0], [1, 1], [-1, 0]))

    positions, scores = index.search(vec(2, 0), 3)

    assert positions.tolist() == [1, 2, 0]
    assert scores.tolist() == pytest.approx([1.0, 0.7071, 0.0], abs=1e-4)


def test_asking_for_more_than_there_is_returns_everything(index):
    index.add(rows([1, 0], [0, 1]))
    positions, _ = index.search(vec(1, 0.1), 10)
    assert positions.tolist() == [0, 1]


def test_vectors_added_one_at_a_time_are_found_like_vectors_added_together(index):
    vectors = random_vectors(150)
    together = create_vector_index(index.kind)
    together.add(vectors)
    for vector in vectors:
        index.add(vector)
    query = random_vectors(1, seed=4)[0]

    assert len(index) == 150
    assert index.search(query, 5)[0].tolist() == together.search(query, 5)[0].tolist()
    assert index.search(query, 5)[1].tolist() == pytest.approx(together.search(query, 5)[1].tolist(), abs=1e-5)


def test_clear_empties_the_index_and_it_can_be_filled_again(index):
    index.add(rows([1, 0], [0, 1]))
    index.clear()
    assert len(index) == 0
    assert len(index.search(vec(1, 0), 1)[0]) == 0

    index.add(rows([0, 1, 0]))
    assert index.search(vec(0, 1, 0), 1)[0].tolist() == [0]


def test_a_vector_of_zeros_scores_zero(index):
    index.add(rows([0, 0], [1, 0]))
    positions, scores = index.search(vec(1, 0), 2)
    assert positions.tolist() == [1, 0]
    assert scores.tolist() == pytest.approx([1.0, 0.0])


def test_the_exact_index_gives_the_scores_of_the_similarity_function():
    vectors, query = random_vectors(300), random_vectors(1, seed=4)[0]
    index = ExactIndex()
    index.add(vectors)

    expected = cosine_similarity(query, vectors)
    positions, scores = index.search(query, 7)

    assert positions.tolist() == np.argsort(-expected, kind="stable")[:7].tolist()
    assert scores.tolist() == expected[positions].tolist()


def test_equal_scores_keep_the_order_in_which_they_were_added():
    index = ExactIndex()
    index.add(rows([0, 1], [1, 0], [2, 0], [0, 1], [3, 0], [1, 1]))
    assert index.search(vec(1, 0), 2)[0].tolist() == [1, 2]
    assert index.search(vec(1, 0), 3)[0].tolist() == [1, 2, 4]
    assert index.search(vec(1, 0), 6)[0].tolist() == [1, 2, 4, 5, 0, 3]


def test_the_exact_index_does_not_change_the_vectors_it_was_given():
    vectors = random_vectors(4)
    before = vectors.copy()
    index = ExactIndex()
    index.add(vectors)
    index.add(random_vectors(3, seed=9))
    assert np.array_equal(vectors, before)
    assert len(index) == 7


def test_the_approximate_index_finds_nearly_all_true_neighbours():
    vectors, queries = random_vectors(2000), random_vectors(50, seed=4)
    exact, approximate = ExactIndex(), HNSWIndex()
    exact.add(vectors)
    approximate.add(vectors)

    found = 0
    for query in queries:
        truth = set(exact.search(query, 5)[0].tolist())
        found += len(truth & set(approximate.search(query, 5)[0].tolist()))

    assert found / (50 * 5) >= 0.95


def test_an_unknown_kind_of_index_is_refused():
    assert [create_vector_index(kind).kind for kind in KINDS] == ["exact", "hnsw"]
    with pytest.raises(ValueError, match="exact, hnsw"):
        create_vector_index("annoy")
