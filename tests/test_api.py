import pytest
from fastapi.testclient import TestClient

from app.api import MAX_QUESTION_CHARS, create_app
from app.assistant import Assistant
from app.cache import SemanticCache
from app.request_log import RequestLog
from fakes import FakeAnswerer, FakeEmbedder, make_index, uncited_reply_error


@pytest.fixture
def answerer():
    return FakeAnswerer()


@pytest.fixture
def client(tmp_path, answerer):
    cache = SemanticCache(tmp_path / "api.db", "docs-v1")
    log = RequestLog(tmp_path / "api.db")
    assistant = Assistant(FakeEmbedder(), make_index(), cache, answerer, threshold=0.85, top_k=4, request_log=log)
    with TestClient(create_app(assistant)) as test_client:
        yield test_client


def test_first_question_is_a_miss_with_answer_citations_tokens_and_cost(client):
    response = client.post("/ask", json={"question": "How do I declare a path?"})

    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "Answer to: How do I declare a path? [1]"
    assert body["supported"] is True
    assert body["citations"] == [
        {"number": 1, "chunk_id": "guide.md#1", "heading": "Guide > Part 1", "url": "https://example.com/#1",
         "quote": "Text 1."}
    ]
    assert body["cache_hit"] is False
    assert body["similarity"] is None
    assert body["matched_question"] is None
    assert (body["input_tokens"], body["output_tokens"]) == (1200, 300)
    assert body["cost_usd"] == pytest.approx(0.0003)
    assert body["saved_usd"] == 0
    assert body["model"] == "claude-haiku-5-5"
    assert body["latency_ms"] >= 0


def test_a_paraphrase_is_a_hit_with_the_same_answer_and_no_cost(client, answerer):
    first = client.post("/ask", json={"question": "How do I declare a path?"}).json()
    second = client.post("/ask", json={"question": "What is the way to declare a path?"}).json()

    assert second["cache_hit"] is True
    assert second["answer"] == first["answer"]
    assert second["citations"] == first["citations"]
    assert second["similarity"] == pytest.approx(0.95, abs=1e-4)
    assert second["matched_question"] == "How do I declare a path?"
    assert (second["input_tokens"], second["output_tokens"], second["cost_usd"]) == (0, 0, 0)
    assert second["saved_usd"] == pytest.approx(0.0003)
    assert len(answerer.calls) == 1


def test_stats_start_empty(client):
    body = client.get("/stats").json()
    assert (body["requests"], body["hits"], body["misses"], body["errors"]) == (0, 0, 0, 0)
    assert body["hit_rate"] is None
    assert body["cache_entries"] == 0
    assert body["threshold"] == 0.85


def test_stats_count_what_was_asked(client):
    client.post("/ask", json={"question": "How do I declare a path?"})
    client.post("/ask", json={"question": "What is the way to declare a path?"})
    client.post("/ask", json={"question": "How do I declare a path?"})
    client.post("/ask", json={"question": "How do I deploy?"})

    body = client.get("/stats").json()

    assert (body["requests"], body["hits"], body["misses"], body["errors"]) == (4, 2, 2, 0)
    assert body["hit_rate"] == pytest.approx(0.5)
    assert body["average_hit_latency_ms"] >= 0
    assert body["average_miss_latency_ms"] >= 0
    assert (body["input_tokens"], body["output_tokens"]) == (2400, 600)
    assert body["cost_usd"] == pytest.approx(0.0006)
    assert body["saved_usd"] == pytest.approx(0.0006)
    assert body["cache_entries"] == 2
    assert body["first_request_at"] <= body["last_request_at"]


@pytest.mark.parametrize(
    "body",
    [{"question": ""}, {"question": "   "}, {"question": "x" * (MAX_QUESTION_CHARS + 1)}, {}, {"question": 5}],
    ids=["empty", "only spaces", "too long", "missing", "not text"],
)
def test_an_invalid_question_is_rejected_without_calling_the_llm(client, answerer, body):
    response = client.post("/ask", json=body)
    assert response.status_code == 422
    assert answerer.calls == []
    assert client.get("/stats").json()["requests"] == 0


def test_spaces_around_the_question_are_removed(client):
    client.post("/ask", json={"question": "How do I declare a path?"})
    response = client.post("/ask", json={"question": "  How do I declare a path?  "})
    assert response.json()["cache_hit"] is True


def test_a_rejected_llm_reply_is_a_502_and_is_counted_as_an_error(client, answerer):
    answerer.failure = uncited_reply_error()

    response = client.post("/ask", json={"question": "How do I declare a path?"})

    assert response.status_code == 502
    assert "without citing" in response.json()["detail"]
    stats = client.get("/stats").json()
    assert (stats["requests"], stats["errors"], stats["cache_entries"]) == (1, 1, 0)
    assert stats["cost_usd"] == pytest.approx(0.00021)


def test_an_unexpected_failure_is_logged_and_not_hidden(tmp_path, answerer):
    cache = SemanticCache(tmp_path / "api.db", "docs-v1")
    log = RequestLog(tmp_path / "api.db")
    assistant = Assistant(FakeEmbedder(), make_index(), cache, answerer, threshold=0.85, top_k=4, request_log=log)
    answerer.failure = RuntimeError("bug")

    with TestClient(create_app(assistant), raise_server_exceptions=False) as client:
        response = client.post("/ask", json={"question": "How do I declare a path?"})

    assert response.status_code == 500
    assert log.stats().errors == 1
