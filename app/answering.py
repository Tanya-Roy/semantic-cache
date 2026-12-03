import json
import re
import sys
import time
from dataclasses import dataclass

from app.chunking import Chunk
from app.config import MissingAPIKeyError, Settings

# USD per million tokens (input, output), from
# https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-02.
PRICES_PER_MILLION_TOKENS = {
    "claude-haiku-5-5": (0.10, 0.50),  # for prompts up to 100,000 tokens
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

# The limit covers the model's thinking as well as the answer.
MAX_OUTPUT_TOKENS = 2000
REQUEST_TIMEOUT_SECONDS = 60

# Raised whenever the prompt or the reply format changes, so that answers written under
# the old rules are no longer served from the cache.
ANSWER_VERSION = "2"
# A quote shorter than this proves nothing: "the", "FastAPI" or "()" are in every source.
MIN_QUOTE_CHARS = 15
# How often the LLM is asked when its answer has no citation that passes the quote check.
MAX_TRIES = 2

SYSTEM_PROMPT = """\
You answer questions about a software library's documentation. Each request \
gives you a few numbered excerpts from that documentation ("sources") and one \
question from a developer.

Your answers are shown to developers who check them against the cited \
sections, and they are stored and reused for later questions with the same \
meaning. A statement that is not in the sources cannot be checked and may be \
repeated to many people, so everything you say has to come from the sources.

How to answer:
- Use only what the sources state. Leave out anything you know from elsewhere, \
even when you are sure it is correct.
- When a source contains code that answers the question, include that code. \
Copying a code example from a source, or a shortened part of it, is what a \
good answer does.
- What is not allowed is code, parameter names, values or steps that appear in \
no source, not even labelled as "inferred" or "for example". If the sources \
describe an option without showing its code, say what they do show and what \
is missing, and leave it there.
- Give the number of the source in square brackets at the end of the sentence \
it supports, for example [1] or [2][3]. For a code example, put the number at \
the end of the sentence that introduces the code, not on a line of its own.
- For every source you cite, add one entry to `citations` with a quote: a \
short passage copied word for word from that source, about 5 to 25 words, one \
sentence or one line of code, that backs up what you took from it. Copy it \
exactly: no "...", no changed or added words. The quotes are compared with the \
sources automatically, and a citation whose quote is not found is removed.
- Be brief and direct.
- If the sources answer only part of the question, answer that part and say \
which part they do not cover.
- If the sources do not contain the answer, set `supported` to false, leave \
`citations` empty, and say in one or two sentences that the documentation \
excerpts you were given do not cover the question. Do not guess, and do not \
answer from memory.
- Sources can be unrelated to the question. Ignore those.
- Write the answer in Markdown.\
"""

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "supported": {
            "type": "boolean",
            "description": "true if the sources contain the answer or part of it, otherwise false",
        },
        "answer": {
            "type": "string",
            "description": "The answer in Markdown, with source numbers in square brackets",
        },
        "citations": {
            "type": "array",
            "description": "One entry for each source cited in the answer",
            "items": {
                "type": "object",
                "properties": {
                    "source": {"type": "integer", "description": "The number of the source"},
                    "quote": {
                        "type": "string",
                        "description": "A short passage copied word for word from that source",
                    },
                },
                "required": ["source", "quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["supported", "answer", "citations"],
    "additionalProperties": False,
}


class LLMResponseError(RuntimeError):
    def __init__(self, message: str, input_tokens: int = 0, output_tokens: int = 0, cost_usd: float = 0.0):
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd


class UncitedAnswerError(LLMResponseError):
    """The answer has no citation whose quote was found in its source."""


@dataclass(frozen=True)
class Citation:
    number: int
    chunk_id: str
    heading: str
    url: str
    # A passage of the source, copied by the LLM and found in the source by the code.
    quote: str = ""


@dataclass(frozen=True)
class Answer:
    text: str
    supported: bool
    citations: list[Citation]


@dataclass(frozen=True)
class Generation:
    answer: Answer
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    # Ids of the chunks the answer was written from, in the order the LLM saw them.
    sources: tuple[str, ...] = ()
    # Citations the LLM gave whose quote was not found in the source.
    dropped_citations: int = 0


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    if model not in PRICES_PER_MILLION_TOKENS:
        known = ", ".join(sorted(PRICES_PER_MILLION_TOKENS))
        raise ValueError(f"No price known for model {model!r}. Known models: {known}")
    input_price, output_price = PRICES_PER_MILLION_TOKENS[model]
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


def build_user_message(question: str, chunks: list[Chunk]) -> str:
    sources = "\n".join(
        f'<source number="{number}" section="{chunk.heading}">\n{chunk.text}\n</source>'
        for number, chunk in enumerate(chunks, start=1)
    )
    return f"<sources>\n{sources}\n</sources>\n\n<question>\n{question}\n</question>"


def _normalize(text: str) -> str:
    """Removes what may differ between a quote and its source without changing the words."""
    text = text.replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r"[`*_]", "", text)
    return " ".join(text.split()).casefold()


def quote_is_in_source(quote: str, chunk: Chunk) -> bool:
    wanted = _normalize(quote)
    return len(wanted) >= MIN_QUOTE_CHARS and wanted in _normalize(f"{chunk.heading}\n{chunk.text}")


def parse_answer(raw: str, chunks: list[Chunk]) -> tuple[Answer, int]:
    """Returns the answer and the number of citations dropped because their quote was not found."""
    try:
        data = json.loads(raw)
        supported, text = data["supported"], data["answer"]
        cited = [(item["source"], item["quote"]) for item in data["citations"]]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise LLMResponseError(f"The model's reply is not in the expected format: {raw[:200]}") from error

    if not supported:
        return Answer(text=text, supported=False, citations=[]), 0

    verified: dict[int, str] = {}
    for number, quote in cited:
        in_range = isinstance(number, int) and 1 <= number <= len(chunks)
        if in_range and quote_is_in_source(str(quote), chunks[number - 1]):
            verified.setdefault(number, str(quote))
    # A cited source is dropped when none of the quotes given for it was found in it.
    dropped = len({number for number, _ in cited} - set(verified))
    if not verified:
        raise UncitedAnswerError("The model gave an answer without a citation whose quote is in its source.")
    citations = [
        Citation(number, chunks[number - 1].chunk_id, chunks[number - 1].heading, chunks[number - 1].url, quote)
        for number, quote in sorted(verified.items())
    ]
    return Answer(text=text, supported=True, citations=citations), dropped


class Answerer:
    def __init__(self, client, model: str):
        # Fails here, before any paid call, if the cost of this model cannot be estimated.
        estimate_cost(model, 0, 0)
        self.client = client
        self.model = model

    def answer(self, question: str, chunks: list[Chunk]) -> Generation:
        input_tokens = output_tokens = 0
        cost = 0.0
        for attempt in range(1, MAX_TRIES + 1):
            response = self.client.messages.create(
                model=self.model,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": build_user_message(question, chunks)}],
                output_config={
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": ANSWER_SCHEMA},
                },
            )
            usage = response.usage
            input_tokens += usage.input_tokens
            output_tokens += usage.output_tokens
            cost += estimate_cost(self.model, usage.input_tokens, usage.output_tokens)
            try:
                if response.stop_reason != "end_turn":
                    raise LLMResponseError(f"The model stopped early: {response.stop_reason}")
                raw = "".join(block.text for block in response.content if block.type == "text")
                answer, dropped = parse_answer(raw, chunks)
            except UncitedAnswerError as error:
                # The same request often succeeds on a second try; after that it is a failure.
                if attempt < MAX_TRIES:
                    continue
                raise UncitedAnswerError(str(error), input_tokens, output_tokens, cost) from error
            except LLMResponseError as error:
                # A rejected reply was still paid for, so the error carries what it used.
                raise LLMResponseError(str(error), input_tokens, output_tokens, cost) from error
            return Generation(
                answer=answer,
                model=self.model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
                sources=tuple(chunk.chunk_id for chunk in chunks),
                dropped_citations=dropped,
            )


def create_answerer(settings: Settings) -> Answerer:
    api_key = settings.require_api_key()
    # Imported here because it takes a few seconds and most tests never call the API.
    import anthropic

    client = anthropic.Anthropic(api_key=api_key, timeout=REQUEST_TIMEOUT_SECONDS)
    return Answerer(client, settings.llm_model)


def main(argv: list[str]) -> None:
    from app.embeddings import Embedder
    from app.index import ensure_index

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not argv:
        raise SystemExit('Usage: python -m app.answering "your question"')
    settings = Settings.from_env()
    try:
        answerer = create_answerer(settings)
    except MissingAPIKeyError as error:
        raise SystemExit(str(error))
    embedder = Embedder(settings.embedding_model)
    index = ensure_index(settings, embedder)

    question = " ".join(argv)
    results = index.search(embedder.embed([question])[0], settings.top_k)
    started = time.perf_counter()
    generation = answerer.answer(question, [result.chunk for result in results])
    seconds = time.perf_counter() - started

    answer = generation.answer
    print(f"Question: {question}\n")
    print(answer.text)
    print(f"\nSupported by the docs: {'yes' if answer.supported else 'no'}")
    for citation in answer.citations:
        print(f"  [{citation.number}] {citation.heading}\n      {citation.url}\n      \"{citation.quote}\"")
    print(
        f"\n{generation.model}: {generation.input_tokens} input tokens, "
        f"{generation.output_tokens} output tokens, ${generation.cost_usd:.6f}, {seconds:.1f} seconds"
    )


if __name__ == "__main__":
    main(sys.argv[1:])
