import pytest

from app.request_log import RequestLog, RequestRecord


def record(outcome: str, latency_ms: float, **changes) -> RequestRecord:
    fields = dict(
        asked_at="2026-12-03T10:00:00+00:00",
        question="How do I declare a path?",
        outcome=outcome,
        threshold=0.85,
        similarity=None,
        matched_question=None,
        latency_ms=latency_ms,
        model="claude-haiku-5-5",
        input_tokens=0,
        output_tokens=0,
        cost_usd=0.0,
        saved_usd=0.0,
    )
    fields.update(changes)
    return RequestRecord(**fields)


@pytest.fixture
def log(tmp_path):
    return RequestLog(tmp_path / "nested" / "log.db")


def test_an_empty_log_has_no_rates_or_averages(log):
    stats = log.stats()
    assert (stats.requests, stats.hits, stats.misses, stats.errors) == (0, 0, 0, 0)
    assert stats.hit_rate is None
    assert stats.average_hit_latency_ms is None
    assert stats.average_miss_latency_ms is None
    assert (stats.input_tokens, stats.output_tokens, stats.cost_usd, stats.saved_usd) == (0, 0, 0, 0)
    assert stats.first_request_at is None


def test_records_come_back_in_the_order_they_were_written(log):
    first = record("miss", 2000, question="first", input_tokens=1200, output_tokens=300, cost_usd=0.0003)
    second = record("hit", 20, question="second", similarity=0.91, matched_question="first", saved_usd=0.0003)
    log.record(first)
    log.record(second)
    assert log.recent() == [first, second]
    assert log.recent(limit=1) == [second]


def test_stats_add_up_hits_misses_tokens_cost_and_savings(log):
    log.record(record("miss", 2000, input_tokens=1200, output_tokens=300, cost_usd=0.0003, asked_at="2026-12-03T10:00:00+00:00"))
    log.record(record("miss", 3000, input_tokens=1000, output_tokens=200, cost_usd=0.0002, asked_at="2026-12-03T10:01:00+00:00"))
    log.record(record("hit", 20, saved_usd=0.0003, asked_at="2026-12-03T10:02:00+00:00"))
    log.record(record("hit", 40, saved_usd=0.0002, asked_at="2026-12-03T10:03:00+00:00"))
    log.record(record("hit", 30, saved_usd=0.0003, asked_at="2026-12-03T10:04:00+00:00"))

    stats = log.stats()

    assert (stats.requests, stats.hits, stats.misses, stats.errors) == (5, 3, 2, 0)
    assert stats.hit_rate == pytest.approx(0.6)
    assert stats.average_hit_latency_ms == pytest.approx(30)
    assert stats.average_miss_latency_ms == pytest.approx(2500)
    assert (stats.input_tokens, stats.output_tokens) == (2200, 500)
    assert stats.cost_usd == pytest.approx(0.0005)
    assert stats.saved_usd == pytest.approx(0.0008)
    assert stats.first_request_at == "2026-12-03T10:00:00+00:00"
    assert stats.last_request_at == "2026-12-03T10:04:00+00:00"


def test_errors_are_counted_but_left_out_of_the_hit_rate_and_their_cost_is_included(log):
    log.record(record("miss", 2000, cost_usd=0.0003))
    log.record(record("hit", 20))
    log.record(record("error", 1500, input_tokens=1100, output_tokens=200, cost_usd=0.0002, error="LLMResponseError: no citation"))

    stats = log.stats()

    assert (stats.requests, stats.errors) == (3, 1)
    assert stats.hit_rate == pytest.approx(0.5)
    assert stats.average_miss_latency_ms == pytest.approx(2000)
    assert stats.cost_usd == pytest.approx(0.0005)


def test_the_log_survives_a_restart_and_can_be_emptied(tmp_path):
    path = tmp_path / "log.db"
    RequestLog(path).record(record("miss", 2000))

    reopened = RequestLog(path)
    assert reopened.stats().requests == 1

    reopened.clear()
    assert reopened.stats().requests == 0
    assert reopened.recent() == []


def test_each_request_writes_one_log_line(log, caplog):
    with caplog.at_level("INFO", logger="app.request_log"):
        log.record(record("hit", 23.4, similarity=0.912, saved_usd=0.0003))
    assert caplog.messages == [
        "HIT similarity=0.912 latency_ms=23 input_tokens=0 output_tokens=0 "
        "cost_usd=0.000000 saved_usd=0.000300 question='How do I declare a path?'"
    ]
