import math

import numpy as np

from fakes import at_angle
from scripts.compare_embedding_models import compare_model, format_model, simulate
from scripts.replay import Question

QUESTIONS = [
    Question("q1", "path", "new", None, "How do I declare a path?"),
    Question("q2", "path", "paraphrase", "q1", "What is the way to declare a path?"),
    Question("q3", "query", "lookalike", "q1", "How do I declare a query?"),
    Question("q4", "deploy", "new", None, "How do I deploy?"),
    Question("q5", "query", "paraphrase", "q3", "How can a query be declared?"),
]
# The last question is closest to the path question (0.985) and second closest to its
# own original, the query question (0.892).
VECTORS = np.array(
    [[1, 0], at_angle(0.95), at_angle(0.80), [0, 1], at_angle(math.cos(math.radians(10)))], dtype=np.float32
)


def test_with_the_threshold_alone_a_lookalike_above_it_is_a_wrong_reuse():
    result = simulate(QUESTIONS, VECTORS, threshold=0.75, perfect_check=False)
    # The paraphrase, the lookalike and the last question all reuse the path answer.
    assert (result["hits"], result["wrong_reuses"], result["paraphrase_hits"]) == (3, 2, 1)
    assert result["checks"] == 0


def test_a_higher_threshold_alone_loses_the_wrong_reuse_of_the_lookalike_only():
    result = simulate(QUESTIONS, VECTORS, threshold=0.90, perfect_check=False)
    assert (result["hits"], result["wrong_reuses"]) == (2, 1)


def test_a_perfect_check_rejects_other_intents_and_stores_those_questions():
    result = simulate(QUESTIONS, VECTORS, threshold=0.75, max_candidates=1)
    # Checked: paraphrase (accepted), lookalike (rejected), last question against the path question (rejected).
    assert (result["hits"], result["checks"], result["rejected_checks"]) == (1, 3, 2)
    assert result["wrong_reuses"] == 0


def test_with_several_candidates_the_next_closest_question_gets_its_chance():
    result = simulate(QUESTIONS, VECTORS, threshold=0.75, max_candidates=3)
    assert (result["hits"], result["paraphrase_hits"]) == (2, 2)
    assert (result["checks"], result["rejected_checks"]) == (4, 2)


def test_a_threshold_nothing_reaches_gives_no_hits_and_no_checks():
    result = simulate(QUESTIONS, VECTORS, threshold=0.999, max_candidates=3)
    assert (result["hits"], result["checks"]) == (0, 0)


def test_the_comparison_has_one_row_per_threshold_and_can_be_printed():
    rows = compare_model(QUESTIONS, VECTORS, thresholds=(0.75, 0.90), max_candidates=3)

    assert [row["threshold"] for row in rows] == [0.75, 0.90]
    assert rows[0]["threshold_alone"] == {"hits": 3, "wrong_reuses": 2}
    assert rows[0]["check_closest"] == {"hits": 1, "checks": 3, "rejected_checks": 2}
    assert rows[0]["check_several"] == {"hits": 2, "checks": 4, "rejected_checks": 2}
    report = format_model("some-model", rows, milliseconds=12.3, dimensions=2, max_candidates=3)
    assert "some-model: 2 numbers per text, 12 ms per question" in report
    assert "perfect check, best 3" in report
