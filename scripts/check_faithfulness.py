"""Checks the stored answers of a replay run against the sources they were written from.

    python -m scripts.check_faithfulness                    answers of the replay run "0.90-final"
    python -m scripts.check_faithfulness --run 0.90-mine    answers of another run (see --label of the replay)
    python -m scripts.check_faithfulness --control 15       also 15 answers paired with the wrong sources,
                                                            to see whether the checker notices
    python -m scripts.check_faithfulness --limit 5          only the first 5 answers

A second LLM call ("the checker") reads each answer next to its sources and lists every
statement that the sources do not support. The checker is an LLM too and can be wrong.
"""

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from app.answering import LLMResponseError, build_user_message, create_answerer, estimate_cost
from app.cache import CacheEntry, SemanticCache, cache_namespace
from app.chunking import Chunk
from app.config import MissingAPIKeyError, Settings
from app.index import ChunkIndex
from scripts.replay import RESULTS_DIR

MAX_OUTPUT_TOKENS = 3000
KINDS = ("not_in_sources", "contradicts_sources", "cited_wrong_source")

CHECKER_PROMPT = """\
You check answers that an assistant wrote about a software library's \
documentation. Each request gives you the numbered documentation excerpts \
("sources") the assistant was given, the developer's question, and the \
assistant's answer. The answer marks where each statement comes from with \
source numbers in square brackets, such as [1] or [2][3].

The assistant was told to use only the sources. Your job is to find every place \
where it did not. Developers act on these answers, and the answers are stored \
and reused, so a statement that the sources do not back up matters even when \
it happens to be true.

Go through the answer statement by statement. Code counts: check what each \
code example shows against the code in the sources. For each statement decide:

- supported: the cited source states it, in the same or other words. A \
shortened or reworded version is fine, and so is code copied or trimmed from \
a source.
- not_in_sources: no source states it. This includes facts you know to be \
true from elsewhere, values or parameters that appear in no source, and \
conclusions the assistant worked out itself.
- contradicts_sources: a source says something different.
- cited_wrong_source: a source does state it, but not the one that is cited.

Do not report: sentences where the answer says that the sources do not cover \
something; headings, greetings and connecting words; differences in wording or \
formatting only.

Judge only against the sources in the request, not against what you know \
about the library. Report every problem you find, and nothing that is merely \
a matter of style. If the answer is fully supported, return an empty list.\
"""

JUDGEMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "statements": {
            "type": "integer",
            "description": "How many separate factual statements and code examples the answer contains",
        },
        "problems": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "statement": {"type": "string", "description": "The statement, quoted from the answer"},
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "explanation": {"type": "string", "description": "One sentence: what the sources say instead"},
                },
                "required": ["statement", "kind", "explanation"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["statements", "problems"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Judgement:
    statements: int
    problems: list[dict]
    input_tokens: int
    output_tokens: int
    cost_usd: float


def build_checker_message(question: str, answer: str, chunks: list[Chunk]) -> str:
    return f"{build_user_message(question, chunks)}\n\n<answer>\n{answer}\n</answer>"


def judge_answer(client, model: str, question: str, answer: str, chunks: list[Chunk]) -> Judgement:
    response = client.messages.create(
        model=model,
        max_tokens=MAX_OUTPUT_TOKENS,
        system=CHECKER_PROMPT,
        messages=[{"role": "user", "content": build_checker_message(question, answer, chunks)}],
        output_config={"format": {"type": "json_schema", "schema": JUDGEMENT_SCHEMA}},
    )
    usage = response.usage
    cost = estimate_cost(model, usage.input_tokens, usage.output_tokens)
    if response.stop_reason != "end_turn":
        raise LLMResponseError(
            f"The checker stopped early: {response.stop_reason}", usage.input_tokens, usage.output_tokens, cost
        )
    raw = "".join(block.text for block in response.content if block.type == "text")
    try:
        data = json.loads(raw)
        statements, problems = int(data["statements"]), list(data["problems"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise LLMResponseError(
            f"The checker's reply is not in the expected format: {raw[:200]}",
            usage.input_tokens, usage.output_tokens, cost,
        ) from error
    return Judgement(statements, problems, usage.input_tokens, usage.output_tokens, cost)


def sources_match(entry: CacheEntry, chunks: list[Chunk]) -> bool:
    """True when the chunks found again are the ones the answer cites, number by number."""
    return all(
        citation.number <= len(chunks) and chunks[citation.number - 1].chunk_id == citation.chunk_id
        for citation in entry.answer.citations
    )


def control_partner(position: int, all_chunks: list[list[Chunk]]) -> int | None:
    """Another answer's sources that share no chunk with this answer's own sources."""
    own = {chunk.chunk_id for chunk in all_chunks[position]}
    count = len(all_chunks)
    for step in range(count // 2, count // 2 + count):
        other = (position + step) % count
        if other != position and not own & {chunk.chunk_id for chunk in all_chunks[other]}:
            return other
    return None


def summarize(records: list[dict]) -> dict:
    checked = [record for record in records if record["status"] == "checked"]
    flagged = [record for record in checked if record["problems"]]
    problems = [problem for record in checked for problem in record["problems"]]
    return {
        "answers": len(records),
        "checked": len(checked),
        "sources_not_reproduced": sum(record["status"] == "sources_not_reproduced" for record in records),
        "errors": sum(record["status"] == "error" for record in records),
        "fully_supported": len(checked) - len(flagged),
        "with_problems": len(flagged),
        "share_with_problems": len(flagged) / len(checked) if checked else None,
        "statements": sum(record["statements"] for record in checked),
        "problems": len(problems),
        "problems_by_kind": {kind: sum(problem["kind"] == kind for problem in problems) for kind in KINDS},
        "input_tokens": sum(record["input_tokens"] for record in records),
        "output_tokens": sum(record["output_tokens"] for record in records),
        "cost_usd": sum(record["cost_usd"] for record in records),
    }


def check_entries(client, model: str, entries: list[CacheEntry], all_chunks: list[list[Chunk]], progress=None) -> list[dict]:
    records = []
    for entry, chunks in zip(entries, all_chunks):
        record = {
            "question": entry.question, "answer": entry.answer.text,
            "sources": [chunk.chunk_id for chunk in chunks], "statements": 0, "problems": [],
            "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
        }
        if not sources_match(entry, chunks):
            record["status"] = "sources_not_reproduced"
        else:
            try:
                judgement = judge_answer(client, model, entry.question, entry.answer.text, chunks)
            except Exception as error:  # one failed check must not stop the run
                record.update(
                    status="error", error=f"{type(error).__name__}: {error}",
                    input_tokens=getattr(error, "input_tokens", 0),
                    output_tokens=getattr(error, "output_tokens", 0), cost_usd=getattr(error, "cost_usd", 0.0),
                )
            else:
                record.update(status="checked", **asdict(judgement))
        records.append(record)
        if progress:
            progress(record)
    return records


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Check stored answers against their sources.")
    parser.add_argument("--run", default="0.90-final", help="the replay run whose answers are checked, such as 0.90-final")
    parser.add_argument("--limit", type=int, help="only the first N answers")
    parser.add_argument("--control", type=int, default=0, help="also check N answers against the wrong sources")
    arguments = parser.parse_args(argv)

    settings = Settings.from_env()
    database = settings.db_path.with_name(f"replay-{arguments.run}.db")
    if not database.exists():
        raise SystemExit(f"{database} not found. Run the replay for it first (python -m scripts.replay ...).")
    try:
        client = create_answerer(settings).client
    except MissingAPIKeyError as error:
        raise SystemExit(str(error))
    model = settings.llm_model

    index = ChunkIndex.load(database)
    cache = SemanticCache(database, cache_namespace(index.fingerprint, settings.separate_cache_model))
    if not len(cache):
        # Runs from before the cache had its own embedding model.
        cache = SemanticCache(database, cache_namespace(index.fingerprint))
    entries = [entry for entry in cache.entries() if entry.answer.supported][: arguments.limit]
    if not entries:
        raise SystemExit(
            "No answers to check in that run. Runs made before step 14 were stored under older rules; "
            "run the replay again."
        )
    # Each stored answer records the chunks it was written from.
    by_id = {chunk.chunk_id: chunk for chunk in index.chunks}
    all_chunks = [[by_id[chunk_id] for chunk_id in entry.sources if chunk_id in by_id] for entry in entries]

    def progress(record: dict) -> None:
        note = record["status"] if record["status"] != "checked" else f"{len(record['problems'])} problems"
        print(f"  {note:<24} {record['question']}")

    print(f"Checking {len(entries)} answers of the {arguments.run} run with {model}")
    records = check_entries(client, model, entries, all_chunks, progress)
    report = {"run": arguments.run, "checker_model": model, "summary": summarize(records), "answers": records}

    if arguments.control:
        pairs = [(position, control_partner(position, all_chunks)) for position in range(len(entries))]
        pairs = [(position, partner) for position, partner in pairs if partner is not None][: arguments.control]
        print(f"\nControl: {len(pairs)} answers next to the sources of another question")
        control = []
        for position, partner in pairs:
            entry = entries[position]
            try:
                judgement = judge_answer(client, model, entry.question, entry.answer.text, all_chunks[partner])
                control.append({"question": entry.question, "status": "checked", **asdict(judgement)})
            except Exception as error:
                control.append({"question": entry.question, "status": "error", "problems": [], "cost_usd": getattr(error, "cost_usd", 0.0)})
            print(f"  {len(control[-1]['problems'])} problems   {entry.question}")
        report["control"] = {
            "answers": len(control),
            "flagged": sum(bool(record["problems"]) for record in control),
            "cost_usd": sum(record["cost_usd"] for record in control),
            "records": control,
        }

    summary = report["summary"]
    print(f"\nAnswers checked: {summary['checked']} of {summary['answers']}")
    print(f"Fully supported according to the checker: {summary['fully_supported']}")
    print(f"With at least one problem: {summary['with_problems']}")
    print(f"Statements counted: {summary['statements']}, problems: {summary['problems']} {summary['problems_by_kind']}")
    print(f"Cost: ${summary['cost_usd']:.4f}")
    if arguments.control:
        print(f"Control: {report['control']['flagged']} of {report['control']['answers']} flagged, ${report['control']['cost_usd']:.4f}")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output = RESULTS_DIR / f"faithfulness-{arguments.run}.json"
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Details: {output}")


if __name__ == "__main__":
    main(sys.argv[1:])
