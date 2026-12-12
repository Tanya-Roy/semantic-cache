import json
from collections import Counter

import pytest

from app.assistant import Assistant
from app.cache import SemanticCache, cache_namespace
from app.request_log import RequestLog
from app.reuse_check import ReuseVerdict
from fakes import FakeAnswerer, FakeEmbedder, make_index, uncited_reply_error
from scripts.replay import (
    DryRunAnswerer,
    Question,
    format_report,
    load_questions,
    order_questions,
    prepare_database,
    run_replay,
    summarize,
)

QUESTIONS = [
    Question("q1", "path", "new", None, "How do I declare a path?"),
    Question("q2", "path", "paraphrase", "q1", "What is the way to declare a path?"),
    Question("q3", "query", "lookalike", "q1", "How do I declare a query?"),
    Question("q4", "deploy", "new", None, "How do I deploy?"),
]


def make_assistant(tmp_path, threshold: float, answerer=None) -> Assistant:
    database = tmp_path / f"replay-{threshold}.db"
    return Assistant(
        FakeEmbedder(), make_index(), SemanticCache(database, "docs-v1"), answerer or FakeAnswerer(),
        threshold=threshold, top_k=4, request_log=RequestLog(database),
    )


def write_questions(tmp_path, items: list[dict]):
    path = tmp_path / "questions.json"
    path.write_text(json.dumps(items), encoding="utf-8")
    return path


def item(question_id, intent, kind, refers_to, text) -> dict:
    return {"id": question_id, "intent": intent, "kind": kind, "refers_to": refers_to, "question": text}


def test_the_question_set_has_100_questions_of_which_40_are_paraphrases():
    questions = load_questions()
    kinds = Counter(question.kind for question in questions)
    assert len(questions) == 100
    assert kinds == {"new": 45, "paraphrase": 40, "lookalike": 15}
    assert len({question.intent for question in questions}) == 60
    assert {q.intent for q in questions if not q.in_docs} == {"kafka", "rate-limiting", "cron-job"}


@pytest.mark.parametrize(
    "items, message",
    [
        ([item("a", "x", "new", None, "one"), item("a", "y", "new", None, "two")], "same id"),
        ([item("a", "x", "new", None, "one"), item("b", "y", "new", None, "one")], "same text"),
        ([item("a", "x", "strange", None, "one")], "unknown kind"),
        ([item("a", "x", "new", None, "one"), item("b", "x", "new", None, "two")], "first of its intent"),
        ([item("a", "x", "new", None, "one"), item("b", "x", "paraphrase", "zz", "two")], "comes before"),
        ([item("b", "x", "paraphrase", "a", "two"), item("a", "x", "new", None, "one")], "comes before"),
        ([item("a", "x", "new", None, "one"), item("b", "y", "paraphrase", "a", "two")], "intent of its original"),
        ([item("a", "x", "new", None, "one"), item("b", "x", "lookalike", "a", "two")], "new intent"),
        ([item("a", "x", "new", None, "one"), {**item("b", "x", "paraphrase", "a", "two"), "in_docs": False}], "in_docs"),
    ],
    ids=["duplicate id", "duplicate text", "unknown kind", "second new of an intent", "unknown reference",
         "reference comes later", "paraphrase with another intent", "lookalike with the same intent",
         "in_docs differs within an intent"],
)
def test_a_question_file_with_a_mistake_is_rejected(tmp_path, items, message):
    with pytest.raises(ValueError, match=message):
        load_questions(write_questions(tmp_path, items))


def test_the_order_is_random_but_repeatable_and_keeps_references_first():
    questions = load_questions()

    ordered = order_questions(questions, seed=7)

    assert ordered == order_questions(questions, seed=7)
    assert ordered != order_questions(questions, seed=8)
    assert ordered != questions
    assert sorted(question.id for question in ordered) == sorted(question.id for question in questions)
    place = {question.id: number for number, question in enumerate(ordered)}
    assert all(place[q.refers_to] < place[q.id] for q in ordered if q.refers_to)


def test_replay_reports_hits_misses_and_whether_a_reuse_was_correct(tmp_path):
    results = run_replay(make_assistant(tmp_path, 0.85), QUESTIONS)

    assert [result.outcome for result in results] == ["miss", "hit", "miss", "miss"]
    paraphrase = results[1]
    assert (paraphrase.matched_id, paraphrase.matched_intent, paraphrase.correct_reuse) == ("q1", "path", True)
    assert paraphrase.similarity == pytest.approx(0.95, abs=1e-4)
    assert (paraphrase.cost_usd, paraphrase.saved_usd) == (0.0, pytest.approx(0.0003))
    assert results[2].correct_reuse is None
    assert results[2].similarity == pytest.approx(0.80, abs=1e-4)
    assert results[0].answer == "Answer to: How do I declare a path? [1]"

    summary = summarize(results, 0.85)
    assert (summary["questions"], summary["hits"], summary["misses"], summary["errors"]) == (4, 1, 3, 0)
    assert summary["hit_rate"] == pytest.approx(0.25)
    assert (summary["correct_reuses"], summary["wrong_reuses"]) == (1, 0)
    assert summary["cost_usd"] == pytest.approx(0.0009)
    assert summary["saved_usd"] == pytest.approx(0.0003)
    assert (summary["input_tokens"], summary["output_tokens"]) == (3600, 900)
    assert summary["by_kind"]["paraphrase"] == {"questions": 1, "hits": 1, "correct_reuses": 1, "wrong_reuses": 0}
    assert summary["by_kind"]["lookalike"] == {"questions": 1, "hits": 0, "correct_reuses": 0, "wrong_reuses": 0}


def test_a_lower_threshold_turns_the_lookalike_into_a_wrong_reuse(tmp_path):
    results = run_replay(make_assistant(tmp_path, 0.75), QUESTIONS)

    assert [result.outcome for result in results] == ["miss", "hit", "hit", "miss"]
    lookalike = results[2]
    assert (lookalike.matched_id, lookalike.matched_intent, lookalike.correct_reuse) == ("q1", "path", False)

    summary = summarize(results, 0.75)
    assert summary["hit_rate"] == pytest.approx(0.5)
    assert (summary["correct_reuses"], summary["wrong_reuses"]) == (1, 1)
    assert summary["by_kind"]["lookalike"] == {"questions": 1, "hits": 1, "correct_reuses": 0, "wrong_reuses": 1}


def test_the_summary_agrees_with_the_request_log(tmp_path):
    assistant = make_assistant(tmp_path, 0.85)
    summary = summarize(run_replay(assistant, QUESTIONS), 0.85)
    stats = assistant.request_log.stats()

    assert (summary["hits"], summary["misses"], summary["errors"]) == (stats.hits, stats.misses, stats.errors)
    assert summary["hit_rate"] == pytest.approx(stats.hit_rate)
    assert summary["cost_usd"] == pytest.approx(stats.cost_usd)
    assert summary["saved_usd"] == pytest.approx(stats.saved_usd)
    assert summary["hit_latency"]["average_ms"] == pytest.approx(stats.average_hit_latency_ms)
    assert summary["miss_latency"]["average_ms"] == pytest.approx(stats.average_miss_latency_ms)


def test_one_failing_question_does_not_stop_the_run(tmp_path):
    class FailsOnQueries(FakeAnswerer):
        def answer(self, question, chunks):
            self.failure = uncited_reply_error() if "query" in question else None
            return super().answer(question, chunks)

    results = run_replay(make_assistant(tmp_path, 0.85, FailsOnQueries()), QUESTIONS)

    assert [result.outcome for result in results] == ["miss", "hit", "error", "miss"]
    assert "without citing" in results[2].error
    summary = summarize(results, 0.85)
    assert summary["errors"] == 1
    assert summary["hit_rate"] == pytest.approx(1 / 3)
    assert summary["cost_usd"] == pytest.approx(0.0003 + 0.00021 + 0.0003)


def test_a_dry_run_makes_the_same_hit_and_miss_decisions_at_no_cost(tmp_path):
    results = run_replay(make_assistant(tmp_path, 0.85, DryRunAnswerer()), QUESTIONS)

    assert [result.outcome for result in results] == ["miss", "hit", "miss", "miss"]
    summary = summarize(results, 0.85)
    assert (summary["cost_usd"], summary["saved_usd"], summary["input_tokens"]) == (0.0, 0.0, 0)


def test_latency_is_summarized_as_average_and_median(tmp_path):
    results = run_replay(make_assistant(tmp_path, 0.85), QUESTIONS)
    summary = summarize(results, 0.85)
    misses = sorted(result.latency_ms for result in results if result.outcome == "miss")
    assert summary["miss_latency"]["median_ms"] == pytest.approx(misses[1])
    assert summary["miss_latency"]["average_ms"] == pytest.approx(sum(misses) / 3)
    assert summarize([], 0.85)["hit_latency"] is None
    assert summarize([], 0.85)["hit_rate"] is None


def test_the_report_names_the_main_numbers(tmp_path):
    summary = summarize(run_replay(make_assistant(tmp_path, 0.75), QUESTIONS), 0.75)
    report = format_report(summary, dry_run=False)
    assert "Threshold 0.75" in report
    assert "Questions: 4  hits: 2  misses: 2  errors: 0" in report
    assert "Hit rate: 50%" in report
    assert "Reuses: 1 correct, 1 wrong" in report
    assert "saved by the cache: $0.000600" in report
    assert "(dry run" in format_report(summary, dry_run=True)


def test_a_replay_database_is_a_copy_with_an_empty_cache_and_log(tmp_path):
    source = tmp_path / "main.db"
    namespace = cache_namespace("docs-v1")
    assistant = Assistant(
        FakeEmbedder(), make_index(), SemanticCache(source, namespace), FakeAnswerer(),
        threshold=0.85, top_k=4, request_log=RequestLog(source),
    )
    assistant.ask("How do I declare a path?")
    target = tmp_path / "runs" / "replay.db"

    prepare_database(source, target, "docs-v1")

    assert len(SemanticCache(target, namespace)) == 0
    assert RequestLog(target).stats().requests == 0
    assert len(SemanticCache(source, namespace)) == 1
    assert RequestLog(source).stats().requests == 1


def test_the_summary_counts_every_check_that_was_made(tmp_path):
    class RejectsEverything:
        def check(self, new_question, cached_question):
            return ReuseVerdict(False, input_tokens=600, output_tokens=8, cost_usd=0.000064)

    database = tmp_path / "checks.db"
    assistant = Assistant(
        FakeEmbedder(), make_index(), SemanticCache(database, "docs-v1"), FakeAnswerer(), threshold=0.75,
        top_k=4, request_log=RequestLog(database), reuse_checker=RejectsEverything(), reuse_candidates=3,
    )

    results = run_replay(assistant, QUESTIONS)
    summary = summarize(results, 0.75)

    # The paraphrase is checked against one cached question, the lookalike against two.
    assert [result.checks_made for result in results] == [0, 1, 2, 0]
    assert summary["reuse_checks"] == {"passed": 0, "rejected": 2, "failed": 0}
    assert summary["checks_made"] == 3
    assert "0 passed, 2 rejected, 0 failed (3 checks made)" in format_report(summary, dry_run=False)
