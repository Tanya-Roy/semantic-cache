import json
from types import SimpleNamespace

import pytest

from app.answering import Answer, Citation, LLMResponseError
from app.cache import CacheEntry
from app.chunking import Chunk
from scripts.check_faithfulness import (
    CHECKER_PROMPT,
    JUDGEMENT_SCHEMA,
    build_checker_message,
    check_entries,
    control_partner,
    judge_answer,
    sources_match,
    summarize,
)


def chunk(name: str) -> Chunk:
    return Chunk(f"{name}.md#1", f"{name}.md", f"https://example.com/{name}/", name.title(), f"Text about {name}.")


CHUNKS = [chunk("paths"), chunk("queries")]


def entry(question="How do I declare a path?", text="Use braces [1].", cited=("paths.md#1",)) -> CacheEntry:
    citations = [Citation(number, chunk_id, "Heading", "https://example.com/") for number, chunk_id in enumerate(cited, start=1)]
    answer = Answer(text=text, supported=True, citations=citations)
    return CacheEntry(1, question, answer, "claude-haiku-5-5", 1200, 300, 0.0003, "2026-12-03T10:00:00+00:00")


PROBLEM = {"statement": "It returns 400.", "kind": "not_in_sources", "explanation": "No source mentions 400."}


class FakeClient:
    def __init__(self, replies: list[str], stop_reason: str = "end_turn"):
        self.requests: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)
        self._replies = list(replies)
        self._stop_reason = stop_reason

    def _create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(
            stop_reason=self._stop_reason,
            content=[SimpleNamespace(type="text", text=self._replies.pop(0))],
            usage=SimpleNamespace(input_tokens=1500, output_tokens=400),
        )


def reply(statements=3, problems=()) -> str:
    return json.dumps({"statements": statements, "problems": list(problems)})


def test_the_checker_sees_sources_question_and_answer():
    message = build_checker_message("How do I declare a path?", "Use braces [1].", CHUNKS)
    assert message == (
        "<sources>\n"
        '<source number="1" section="Paths">\nText about paths.\n</source>\n'
        '<source number="2" section="Queries">\nText about queries.\n</source>\n'
        "</sources>\n\n<question>\nHow do I declare a path?\n</question>\n\n"
        "<answer>\nUse braces [1].\n</answer>"
    )


def test_a_judgement_lists_problems_and_reports_tokens_and_cost():
    client = FakeClient([reply(statements=4, problems=[PROBLEM])])

    judgement = judge_answer(client, "claude-haiku-5-5", "Question?", "Answer [1].", CHUNKS)

    assert (judgement.statements, judgement.problems) == (4, [PROBLEM])
    assert (judgement.input_tokens, judgement.output_tokens) == (1500, 400)
    assert judgement.cost_usd == pytest.approx(1500 * 0.10 / 1e6 + 400 * 0.50 / 1e6)
    request = client.requests[0]
    assert request["system"] == CHECKER_PROMPT
    assert request["output_config"]["format"] == {"type": "json_schema", "schema": JUDGEMENT_SCHEMA}
    assert request["messages"][0]["content"] == build_checker_message("Question?", "Answer [1].", CHUNKS)


@pytest.mark.parametrize("raw", ["not json", '{"statements": 2}'])
def test_a_checker_reply_in_the_wrong_format_is_an_error_that_keeps_its_cost(raw):
    with pytest.raises(LLMResponseError, match="expected format") as caught:
        judge_answer(FakeClient([raw]), "claude-haiku-5-5", "Question?", "Answer.", CHUNKS)
    assert caught.value.input_tokens == 1500
    assert caught.value.cost_usd > 0


def test_a_checker_reply_that_stopped_early_is_an_error():
    with pytest.raises(LLMResponseError, match="max_tokens"):
        judge_answer(FakeClient([reply()], stop_reason="max_tokens"), "claude-haiku-5-5", "Q?", "A.", CHUNKS)


def test_sources_match_only_when_the_cited_chunks_are_found_again_in_the_same_place():
    assert sources_match(entry(cited=("paths.md#1", "queries.md#1")), CHUNKS) is True
    assert sources_match(entry(cited=("queries.md#1",)), CHUNKS) is False
    assert sources_match(entry(cited=("paths.md#1", "queries.md#1", "other.md#1")), CHUNKS) is False


def test_each_answer_is_checked_and_one_failure_does_not_stop_the_rest():
    entries = [entry("first"), entry("second", cited=("queries.md#1",)), entry("third"), entry("fourth")]
    client = FakeClient([reply(3), "not json", reply(5, [PROBLEM, PROBLEM])])

    records = check_entries(client, "claude-haiku-5-5", entries, [CHUNKS] * 4)

    assert [record["status"] for record in records] == ["checked", "sources_not_reproduced", "error", "checked"]
    assert len(client.requests) == 3
    assert records[3]["problems"] == [PROBLEM, PROBLEM]
    assert records[0]["sources"] == ["paths.md#1", "queries.md#1"]

    summary = summarize(records)
    assert (summary["answers"], summary["checked"], summary["sources_not_reproduced"], summary["errors"]) == (4, 2, 1, 1)
    assert (summary["fully_supported"], summary["with_problems"]) == (1, 1)
    assert summary["share_with_problems"] == pytest.approx(0.5)
    assert (summary["statements"], summary["problems"]) == (8, 2)
    assert summary["problems_by_kind"] == {"not_in_sources": 2, "contradicts_sources": 0, "cited_wrong_source": 0}
    assert summary["input_tokens"] == 4500
    assert summary["cost_usd"] == pytest.approx(3 * (1500 * 0.10 + 400 * 0.50) / 1e6)


def test_an_empty_run_has_no_share():
    assert summarize([])["share_with_problems"] is None


def test_the_control_uses_sources_that_share_nothing_with_the_answers_own():
    all_chunks = [[chunk("a"), chunk("b")], [chunk("b"), chunk("c")], [chunk("c"), chunk("d")], [chunk("a"), chunk("d")]]
    assert control_partner(0, all_chunks) == 2
    assert control_partner(1, all_chunks) == 3
    assert control_partner(0, [[chunk("a")], [chunk("a")]]) is None
