import numpy as np
import pytest

from app.vector_index import ExactIndex, HNSWIndex
from scripts.benchmark_vector_index import (
    LookupBeforeStep18,
    benchmark_size,
    format_rows,
    load_vectors,
    recall,
    time_build,
    time_lookups,
)


def random_vectors(count: int, seed: int = 5) -> np.ndarray:
    return np.random.default_rng(seed).normal(size=(count, 16)).astype(np.float32)


def test_recall_is_the_share_of_true_neighbours_that_were_found():
    found = [np.array([0, 1, 2]), np.array([7, 8, 9])]
    truth = [np.array([0, 2, 5]), np.array([7, 8, 9])]
    assert recall(found, truth, 1) == 1.0
    assert recall(found, truth, 3) == pytest.approx(5 / 6)


def test_lookups_are_made_one_by_one_and_timed():
    index = ExactIndex()
    index.add(random_vectors(50))
    queries = random_vectors(8, seed=6)

    found, timing = time_lookups(index, queries, 3)

    assert [positions.tolist() for positions in found] == [index.search(query, 3)[0].tolist() for query in queries]
    assert set(timing) == {"average_ms", "median_ms", "p95_ms"}
    assert 0 < timing["median_ms"] <= timing["p95_ms"]


@pytest.mark.parametrize("index", [ExactIndex(), HNSWIndex()])
def test_building_puts_every_vector_into_the_index(index):
    timing = time_build(index, random_vectors(120), single_inserts=20)
    assert len(index) == 120
    assert set(timing) == {"build_seconds", "insert_ms"}


def test_the_lookup_from_before_finds_the_same_closest_vector_as_the_exact_index():
    vectors, queries = random_vectors(200), random_vectors(20, seed=6)
    exact = ExactIndex()
    exact.add(vectors)
    before = LookupBeforeStep18(vectors)
    for query in queries:
        assert before.search(query, 1)[0].tolist() == exact.search(query, 1)[0].tolist()
        assert before.search(query, 1)[1].tolist() == exact.search(query, 1)[1].tolist()


def test_one_size_is_measured_for_all_three_lookups():
    row = benchmark_size(random_vectors(400), random_vectors(30, seed=6), k=3, before_queries=5)

    assert row["vectors"] == 400
    assert {"average_ms", "median_ms", "p95_ms", "build_seconds", "insert_ms"} <= set(row["exact"])
    assert row["hnsw"]["recall_at_1"] >= 0.9
    assert 0.9 <= row["hnsw"]["recall_at_3"] <= 1.0
    assert row["before"]["average_ms"] > 0
    report = format_rows([row], 3)
    assert "400" in report and "top 3 found" in report


def test_vectors_that_were_embedded_before_are_read_from_their_file(tmp_path):
    stored = random_vectors(30)
    np.save(tmp_path / "quora-some--model.npy", stored)

    vectors = load_vectors("some/model", 20, directory=tmp_path)

    assert vectors.shape == (20, 16)
    assert np.array_equal(vectors, stored[:20])
