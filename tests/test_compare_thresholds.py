import pytest

from fakes import FakeEmbedder
from scripts.compare_thresholds import (
    answer_stability,
    compare_run,
    count_pairs_at,
    format_comparison,
    pair_similarities,
)
from scripts.replay import Question

QUESTIONS = [
    Question("q1", "path", "new", None, "How do I declare a path?"),
    Question("q2", "path", "paraphrase", "q1", "What is the way to declare a path?"),
    Question("q3", "query", "lookalike", "q1", "How do I declare a query?"),
    Question("q4", "deploy", "new", None, "How do I deploy?"),
    Question("q5", "kafka", "new", None, "Kafka?", in_docs=False),
    Question("q6", "kafka", "paraphrase", "q5", "Kafka again?", in_docs=False),
    Question("q7", "path", "paraphrase", "q1", "Path once more?"),
    Question("q8", "query", "paraphrase", "q3", "Query once more?"),
]


def result(question_id, kind, outcome, correct_reuse=None, supported=True, latency=2000.0, cost=0.0003, saved=0.0):
    hit = outcome == "hit"
    return {
        "id": question_id, "kind": kind, "outcome": outcome, "correct_reuse": correct_reuse,
        "supported": supported, "latency_ms": 20.0 if hit else latency,
        "cost_usd": 0.0 if hit else cost, "saved_usd": saved,
    }


def make_run(threshold, results) -> dict:
    return {"summary": {"threshold": threshold}, "results": results}


RUN = make_run(
    0.85,
    [
        result("q1", "new", "miss", supported=False),  # the docs cover it, but the LLM said "not covered"
        result("q2", "paraphrase", "hit", correct_reuse=True, supported=False, saved=0.0003),
        result("q3", "lookalike", "hit", correct_reuse=False, supported=False, saved=0.0003),
        result("q4", "new", "miss", latency=3000.0),
        result("q5", "new", "miss", supported=False),
        result("q6", "paraphrase", "hit", correct_reuse=True, supported=False, saved=0.0003),
        result("q7", "paraphrase", "miss"),
        result("q8", "paraphrase", "hit", correct_reuse=False, supported=False, saved=0.0003),
    ],
)


def test_counts_rates_latency_and_money_for_one_run():
    row = compare_run(RUN, QUESTIONS)

    assert (row["questions"], row["hits"], row["misses"], row["errors"]) == (8, 4, 4, 0)
    assert row["hit_rate"] == pytest.approx(0.5)
    assert (row["correct_reuses"], row["wrong_reuses"]) == (2, 2)
    assert row["wrong_share_of_hits"] == pytest.approx(0.5)
    assert (row["lookalikes"], row["lookalike_hits"]) == (1, 1)
    assert row["average_hit_latency_ms"] == pytest.approx(20)
    assert row["average_miss_latency_ms"] == pytest.approx(2250)
    assert row["cost_usd"] == pytest.approx(0.0012)
    assert row["saved_usd"] == pytest.approx(0.0012)
    assert row["saved_by_correct_reuses_usd"] == pytest.approx(0.0006)


def test_a_reused_answer_is_still_correct_only_for_the_right_topic_and_a_real_answer():
    row = compare_run(RUN, QUESTIONS)

    assert (row["paraphrases"], row["paraphrase_hits"]) == (4, 3)
    # q2 and q6 reused an answer of their own topic; q8 reused the answer of another topic.
    assert row["paraphrase_hits_right_topic"] == 2
    # q2 reused a wrong "not covered"; q6 reused a "not covered" that is right, because
    # the docs do not cover Kafka.
    assert row["paraphrase_hits_still_correct"] == 1
    assert row["paraphrase_still_correct_share"] == pytest.approx(1 / 3)


def test_a_run_without_hits_has_no_shares():
    run = make_run(0.95, [result("q1", "new", "miss"), result("q2", "paraphrase", "miss")])
    row = compare_run(run, QUESTIONS)
    assert (row["hits"], row["hit_rate"]) == (0, 0.0)
    assert row["wrong_share_of_hits"] is None
    assert row["paraphrase_still_correct_share"] is None
    assert row["average_hit_latency_ms"] is None


def test_stability_finds_questions_whose_reply_changed_between_runs():
    first = make_run(0.80, [result("q1", "new", "miss", supported=True), result("q4", "new", "miss"), result("q7", "paraphrase", "hit", correct_reuse=True)])
    second = make_run(0.90, [result("q1", "new", "miss", supported=False), result("q4", "new", "miss"), result("q7", "paraphrase", "miss")])

    stability = answer_stability([first, second])

    assert stability == {"questions_answered_more_than_once": 2, "changed_between_runs": ["q1"]}


def test_pairs_are_scored_against_the_question_they_refer_to():
    pairs = pair_similarities(QUESTIONS[:4], FakeEmbedder())

    assert [(pair["id"], pair["refers_to"], pair["kind"]) for pair in pairs] == [
        ("q2", "q1", "paraphrase"),
        ("q3", "q1", "lookalike"),
    ]
    assert [pair["similarity"] for pair in pairs] == pytest.approx([0.95, 0.80], abs=1e-4)

    counts = count_pairs_at(pairs, thresholds=(0.75, 0.85, 0.99))
    assert [(row["paraphrases_at_or_above"], row["lookalikes_at_or_above"]) for row in counts] == [
        (1, 1), (1, 0), (0, 0),
    ]


def test_the_comparison_table_has_one_line_per_threshold():
    table = format_comparison([compare_run(RUN, QUESTIONS), compare_run(make_run(0.95, [result("q1", "new", "miss")]), QUESTIONS)])
    lines = table.splitlines()
    assert lines[1].split()[:6] == ["0.85", "50%", "4", "2", "2", "50%"]
    assert lines[2].split()[:2] == ["0.95", "0%"]
    assert "$0.0012" in table
