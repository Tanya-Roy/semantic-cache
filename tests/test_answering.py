import json
from types import SimpleNamespace

import pytest

from app.answering import (
    ANSWER_SCHEMA,
    SYSTEM_PROMPT,
    Answerer,
    Citation,
    LLMResponseError,
    build_user_message,
    create_answerer,
    estimate_cost,
    parse_answer,
    quote_is_in_source,
)
from app.chunking import Chunk
from app.config import MissingAPIKeyError, Settings

CHUNKS = [
    Chunk("guide.md#1", "guide.md", "https://example.com/guide/#paths", "Guide > Paths",
          "Declare a path parameter with braces in the path, like `/items/{item_id}`."),
    Chunk("guide.md#2", "guide.md", "https://example.com/guide/#queries", "Guide > Queries",
          "A query parameter with a default value is **optional**."),
    Chunk("deploy.md#1", "deploy.md", "https://example.com/deploy/", "Deploy",
          "Build a container image and run it with Docker."),
]
QUOTES = {
    1: "Declare a path parameter with braces in the path",
    2: "A query parameter with a default value is optional",
    3: "Build a container image and run it with Docker.",
}


def cite(number: int, quote: str | None = None) -> dict:
    return {"source": number, "quote": QUOTES.get(number, "made up") if quote is None else quote}


def reply(supported=True, answer="Use braces [1].", citations=(1,)) -> str:
    cited = [item if isinstance(item, dict) else cite(item) for item in citations]
    return json.dumps({"supported": supported, "answer": answer, "citations": cited})


class FakeClient:
    """Stands in for the Anthropic client: records the request and returns a prepared reply."""

    def __init__(self, text: str | list[str], stop_reason: str = "end_turn", input_tokens=1200, output_tokens=300):
        self.requests: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)
        self._texts = [text] if isinstance(text, str) else list(text)
        self._stop_reason = stop_reason
        self._usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)

    def _create(self, **request):
        self.requests.append(request)
        # The last prepared reply is repeated if more requests arrive.
        text = self._texts.pop(0) if len(self._texts) > 1 else self._texts[0]
        return SimpleNamespace(
            stop_reason=self._stop_reason,
            content=[
                SimpleNamespace(type="thinking", thinking="..."),
                SimpleNamespace(type="text", text=text),
            ],
            usage=self._usage,
        )


def test_cost_is_tokens_times_the_price_per_million():
    assert estimate_cost("claude-haiku-5-5", 1_000_000, 0) == pytest.approx(0.10)
    assert estimate_cost("claude-haiku-5-5", 0, 1_000_000) == pytest.approx(0.50)
    assert estimate_cost("claude-sonnet-5-5", 1200, 300) == pytest.approx(0.0054)


def test_cost_of_an_unknown_model_is_an_error():
    with pytest.raises(ValueError, match="claude-haiku-5-5"):
        estimate_cost("some-other-model", 10, 10)


def test_user_message_numbers_the_sources_and_ends_with_the_question():
    message = build_user_message("How do I declare a path?", CHUNKS[:2])
    assert message == (
        "<sources>\n"
        f'<source number="1" section="Guide > Paths">\n{CHUNKS[0].text}\n</source>\n'
        f'<source number="2" section="Guide > Queries">\n{CHUNKS[1].text}\n</source>\n'
        "</sources>\n\n"
        "<question>\nHow do I declare a path?\n</question>"
    )


def test_citations_with_a_quote_found_in_the_source_become_chunk_references():
    answer, dropped = parse_answer(reply(answer="Use braces [1] and docker [3].", citations=[3, 1, 3]), CHUNKS)
    assert answer.supported is True
    assert answer.text == "Use braces [1] and docker [3]."
    assert answer.citations == [
        Citation(1, "guide.md#1", "Guide > Paths", "https://example.com/guide/#paths", QUOTES[1]),
        Citation(3, "deploy.md#1", "Deploy", "https://example.com/deploy/", QUOTES[3]),
    ]
    assert dropped == 0


def test_a_citation_whose_quote_is_not_in_its_source_is_dropped():
    citations = [cite(1), cite(2, "Query parameters are always required."), cite(3, QUOTES[1])]
    answer, dropped = parse_answer(reply(citations=citations), CHUNKS)
    assert [citation.number for citation in answer.citations] == [1]
    assert dropped == 2


def test_citation_numbers_that_do_not_exist_are_dropped():
    answer, dropped = parse_answer(reply(citations=[cite(0, QUOTES[1]), cite(2), cite(7, QUOTES[1])]), CHUNKS)
    assert [citation.number for citation in answer.citations] == [2]
    assert dropped == 2


def test_one_good_quote_is_enough_for_a_source_that_is_cited_twice():
    answer, dropped = parse_answer(reply(citations=[cite(1, "something invented here"), cite(1)]), CHUNKS)
    assert [(citation.number, citation.quote) for citation in answer.citations] == [(1, QUOTES[1])]
    assert dropped == 0


@pytest.mark.parametrize(
    "quote, found",
    [
        ("Declare a path parameter with braces in the path", True),
        ("declare a PATH parameter   with braces\nin the path", True),
        ("like /items/{item_id}", True),
        ("like `/items/{item_id}`.", True),
        ("Guide > Paths", False),
        ("Declare a path parameter with brackets in the path", False),
        ("Declare a path parameter ... in the path", False),
        ("braces", False),
        ("", False),
    ],
    ids=["exact", "other case and spacing", "without code marks", "with code marks", "too short: only the heading",
         "one word changed", "words left out", "too short", "empty"],
)
def test_a_quote_must_be_word_for_word_but_not_mark_for_mark(quote, found):
    assert quote_is_in_source(quote, CHUNKS[0]) is found


def test_bold_marks_in_the_source_do_not_hide_a_quote():
    assert quote_is_in_source("a default value is optional", CHUNKS[1]) is True


def test_an_answer_without_any_verified_citation_is_rejected():
    with pytest.raises(LLMResponseError, match="without a citation whose quote"):
        parse_answer(reply(citations=[]), CHUNKS)
    with pytest.raises(LLMResponseError, match="without a citation whose quote"):
        parse_answer(reply(citations=[cite(9)]), CHUNKS)
    with pytest.raises(LLMResponseError, match="without a citation whose quote"):
        parse_answer(reply(citations=[cite(1, "This sentence is nowhere in the source.")]), CHUNKS)


def test_an_unsupported_answer_has_no_citations():
    raw = reply(supported=False, answer="The excerpts do not cover this.", citations=[2])
    answer, dropped = parse_answer(raw, CHUNKS)
    assert answer.supported is False
    assert answer.text == "The excerpts do not cover this."
    assert answer.citations == []
    assert dropped == 0


@pytest.mark.parametrize(
    "raw",
    ["not json", '{"answer": "no other fields"}', "[1, 2]", '{"supported": true, "answer": "x", "citations": [1]}'],
    ids=["not json", "fields missing", "a list", "citations without quotes"],
)
def test_a_reply_in_the_wrong_format_is_rejected(raw):
    with pytest.raises(LLMResponseError, match="expected format"):
        parse_answer(raw, CHUNKS)


def test_answerer_sends_the_question_and_sources_and_reports_tokens_and_cost():
    client = FakeClient(reply())
    generation = Answerer(client, "claude-haiku-5-5").answer("How do I declare a path?", CHUNKS)

    request = client.requests[0]
    assert request["model"] == "claude-haiku-5-5"
    assert request["system"] == SYSTEM_PROMPT
    assert request["messages"] == [
        {"role": "user", "content": build_user_message("How do I declare a path?", CHUNKS)}
    ]
    assert request["output_config"]["format"] == {"type": "json_schema", "schema": ANSWER_SCHEMA}

    assert generation.answer.text == "Use braces [1]."
    assert [citation.chunk_id for citation in generation.answer.citations] == ["guide.md#1"]
    assert generation.answer.citations[0].quote == QUOTES[1]
    assert (generation.input_tokens, generation.output_tokens) == (1200, 300)
    assert generation.cost_usd == pytest.approx(1200 * 0.10 / 1e6 + 300 * 0.50 / 1e6)
    assert generation.model == "claude-haiku-5-5"
    assert generation.sources == ("guide.md#1", "guide.md#2", "deploy.md#1")
    assert generation.dropped_citations == 0


def test_dropped_citations_are_counted_on_the_generation():
    client = FakeClient(reply(citations=[cite(1), cite(2, "This is not in source two at all.")]))
    generation = Answerer(client, "claude-haiku-5-5").answer("How do I declare a path?", CHUNKS)
    assert [citation.number for citation in generation.answer.citations] == [1]
    assert generation.dropped_citations == 1


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
def test_a_reply_that_stopped_early_is_rejected(stop_reason):
    client = FakeClient(reply(), stop_reason=stop_reason)
    with pytest.raises(LLMResponseError, match=stop_reason):
        Answerer(client, "claude-haiku-5-5").answer("Question?", CHUNKS)


def test_an_answer_without_a_verified_citation_is_asked_for_once_more():
    client = FakeClient([reply(citations=[]), reply()], input_tokens=1100, output_tokens=200)

    generation = Answerer(client, "claude-haiku-5-5").answer("Question?", CHUNKS)

    assert len(client.requests) == 2
    assert [citation.number for citation in generation.answer.citations] == [1]
    # Both calls are paid for and reported.
    assert (generation.input_tokens, generation.output_tokens) == (2200, 400)
    assert generation.cost_usd == pytest.approx(2 * (1100 * 0.10 / 1e6 + 200 * 0.50 / 1e6))


def test_after_the_second_uncited_answer_it_is_an_error_that_reports_both_calls():
    client = FakeClient(reply(citations=[]), input_tokens=1100, output_tokens=200)
    with pytest.raises(LLMResponseError, match="without a citation") as caught:
        Answerer(client, "claude-haiku-5-5").answer("Question?", CHUNKS)
    assert len(client.requests) == 2
    assert (caught.value.input_tokens, caught.value.output_tokens) == (2200, 400)
    assert caught.value.cost_usd == pytest.approx(2 * (1100 * 0.10 / 1e6 + 200 * 0.50 / 1e6))


def test_other_rejected_replies_are_not_asked_for_again():
    client = FakeClient("not json", input_tokens=1100, output_tokens=200)
    with pytest.raises(LLMResponseError, match="expected format") as caught:
        Answerer(client, "claude-haiku-5-5").answer("Question?", CHUNKS)
    assert len(client.requests) == 1
    assert (caught.value.input_tokens, caught.value.output_tokens) == (1100, 200)


def test_an_unknown_model_is_rejected_before_any_call():
    client = FakeClient(reply())
    with pytest.raises(ValueError, match="No price known"):
        Answerer(client, "some-other-model")
    assert client.requests == []


def test_creating_the_answerer_without_a_key_is_an_error():
    with pytest.raises(MissingAPIKeyError):
        create_answerer(Settings())


def test_the_real_client_library_accepts_the_request_and_the_reply():
    """Runs the real Anthropic library against a local stand-in for the server."""
    import httpx2

    seen = {}

    def server(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["key"] = request.headers["x-api-key"]
        seen["body"] = json.loads(request.content)
        return httpx2.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": reply()}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1200, "output_tokens": 300},
            },
        )

    answerer = create_answerer(Settings(anthropic_api_key="test-key"))
    answerer.client = answerer.client.with_options(
        http_client=httpx2.Client(transport=httpx2.MockTransport(server))
    )

    generation = answerer.answer("How do I declare a path?", CHUNKS)

    assert seen["path"] == "/v1/messages"
    assert seen["key"] == "test-key"
    assert seen["body"]["model"] == "claude-haiku-5-5"
    assert seen["body"]["output_config"]["format"]["type"] == "json_schema"
    assert generation.answer.text == "Use braces [1]."
    assert (generation.input_tokens, generation.output_tokens) == (1200, 300)
