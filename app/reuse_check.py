import json
from dataclasses import dataclass

from app.answering import LLMResponseError, estimate_cost

MAX_OUTPUT_TOKENS = 500

REUSE_CHECK_PROMPT = """\
You guard a cache of answers about a software library's documentation. A new \
question has come in, and the cache holds an answer that was written for an \
earlier question with similar wording. Decide whether that earlier answer can \
be given to the person asking the new question.

Say `same: true` only when both questions ask for the same thing, so that one \
correct and complete answer serves both. Different wording, word order or \
level of detail does not matter.

Say `same: false` when the two would need different answers, however alike \
they look. Typical cases:
- one is the opposite of the other, including through a "not", "without" or \
"dis-": enabling a feature versus disabling it
- they are about different things of the same kind: reading a value versus \
writing it, one format versus another
- they differ in scope: one item versus all items, one part versus the whole
- one asks for more than the other: the earlier answer would cover only part \
of the new question

A wrong `true` gives a developer a confident answer to a question they did not \
ask. A wrong `false` only costs a second of waiting. When you are unsure, say \
`false`.\
"""

REUSE_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "same": {
            "type": "boolean",
            "description": "true only if one answer is correct and complete for both questions",
        }
    },
    "required": ["same"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class ReuseVerdict:
    same: bool
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ReuseChecker:
    """Asks the LLM whether a cached answer fits a new question, before it is reused."""

    def __init__(self, client, model: str):
        estimate_cost(model, 0, 0)
        self.client = client
        self.model = model

    def check(self, new_question: str, cached_question: str) -> ReuseVerdict:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=MAX_OUTPUT_TOKENS,
            system=REUSE_CHECK_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"<earlier_question>\n{cached_question}\n</earlier_question>\n\n"
                        f"<new_question>\n{new_question}\n</new_question>"
                    ),
                }
            ],
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": REUSE_CHECK_SCHEMA},
            },
        )
        usage = response.usage
        cost = estimate_cost(self.model, usage.input_tokens, usage.output_tokens)
        raw = "".join(block.text for block in response.content if block.type == "text")
        try:
            if response.stop_reason != "end_turn":
                raise ValueError(response.stop_reason)
            same = json.loads(raw)["same"]
            if not isinstance(same, bool):
                raise TypeError(same)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise LLMResponseError(
                f"The reuse check gave no usable reply: {raw[:100] or response.stop_reason}",
                usage.input_tokens, usage.output_tokens, cost,
            ) from error
        return ReuseVerdict(same, usage.input_tokens, usage.output_tokens, cost)
