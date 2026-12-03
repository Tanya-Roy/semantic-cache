import json
from types import SimpleNamespace

import pytest

from app.answering import LLMResponseError
from app.reuse_check import REUSE_CHECK_PROMPT, REUSE_CHECK_SCHEMA, ReuseChecker


class FakeClient:
    def __init__(self, text: str, stop_reason: str = "end_turn"):
        self.requests: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)
        self._response = SimpleNamespace(
            stop_reason=stop_reason,
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=600, output_tokens=8),
        )

    def _create(self, **request):
        self.requests.append(request)
        return self._response


@pytest.mark.parametrize("same", [True, False])
def test_the_verdict_and_its_cost_are_returned(same):
    client = FakeClient(json.dumps({"same": same}))

    verdict = ReuseChecker(client, "claude-haiku-5-5").check(
        "How do I make a query parameter required?", "How do I make a query parameter optional?"
    )

    assert verdict.same is same
    assert (verdict.input_tokens, verdict.output_tokens) == (600, 8)
    assert verdict.cost_usd == pytest.approx(600 * 0.10 / 1e6 + 8 * 0.50 / 1e6)


def test_both_questions_are_sent_and_labelled():
    client = FakeClient('{"same": true}')
    ReuseChecker(client, "claude-haiku-5-5").check("the new one?", "the earlier one?")

    request = client.requests[0]
    assert request["system"] == REUSE_CHECK_PROMPT
    assert request["output_config"]["format"] == {"type": "json_schema", "schema": REUSE_CHECK_SCHEMA}
    assert request["messages"][0]["content"] == (
        "<earlier_question>\nthe earlier one?\n</earlier_question>\n\n"
        "<new_question>\nthe new one?\n</new_question>"
    )


@pytest.mark.parametrize(
    "text, stop_reason",
    [("not json", "end_turn"), ('{"other": 1}', "end_turn"), ('{"same": "yes"}', "end_turn"), ('{"same": true}', "max_tokens")],
    ids=["not json", "field missing", "not true or false", "cut off"],
)
def test_an_unusable_reply_is_an_error_that_keeps_its_cost(text, stop_reason):
    with pytest.raises(LLMResponseError, match="no usable reply") as caught:
        ReuseChecker(FakeClient(text, stop_reason), "claude-haiku-5-5").check("new?", "earlier?")
    assert caught.value.input_tokens == 600
    assert caught.value.cost_usd > 0


def test_an_unknown_model_is_rejected_before_any_call():
    with pytest.raises(ValueError, match="No price known"):
        ReuseChecker(FakeClient('{"same": true}'), "some-other-model")
