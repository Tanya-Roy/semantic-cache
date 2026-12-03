"""Compares the replay runs at several thresholds.

    python -m scripts.compare_thresholds            reads eval/results/replay-<threshold>.json
    python -m scripts.compare_thresholds --pairs    also scores every paraphrase and lookalike
                                                    against the question it refers to (loads the model)

Run `python -m scripts.replay --threshold <t>` for each threshold first.
"""

import json
import sys
from pathlib import Path

from app.config import Settings
from app.embeddings import cosine_similarity
from scripts.replay import RESULTS_DIR, Question, load_questions

THRESHOLDS = (0.80, 0.85, 0.90, 0.95)


def load_run(threshold: float, results_dir: Path = RESULTS_DIR) -> dict:
    path = results_dir / f"replay-{threshold:.2f}.json"
    if not path.exists():
        raise SystemExit(f"No results for threshold {threshold}. Run: python -m scripts.replay --threshold {threshold}")
    return json.loads(path.read_text(encoding="utf-8"))


def compare_run(run: dict, questions: list[Question]) -> dict:
    in_docs = {question.id: question.in_docs for question in questions}
    results = run["results"]
    hits = [result for result in results if result["outcome"] == "hit"]
    misses = [result for result in results if result["outcome"] == "miss"]
    correct = [result for result in hits if result["correct_reuse"]]
    wrong = [result for result in hits if not result["correct_reuse"]]

    paraphrases = [result for result in results if result["kind"] == "paraphrase"]
    paraphrase_hits = [result for result in paraphrases if result["outcome"] == "hit"]
    right_topic = [result for result in paraphrase_hits if result["correct_reuse"]]
    # "Still correct": the reused answer is for the same topic, and it is a real answer
    # (or a "not covered" for a question that the docs really do not cover).
    still_correct = [result for result in right_topic if result["supported"] == in_docs[result["id"]]]
    lookalikes = [result for result in results if result["kind"] == "lookalike"]

    def average(group: list[dict], field: str) -> float | None:
        return sum(result[field] for result in group) / len(group) if group else None

    answered = len(hits) + len(misses)
    return {
        "threshold": run["summary"]["threshold"],
        "questions": len(results),
        "hits": len(hits),
        "misses": len(misses),
        "errors": len(results) - answered,
        "hit_rate": len(hits) / answered if answered else None,
        "correct_reuses": len(correct),
        "wrong_reuses": len(wrong),
        "wrong_share_of_hits": len(wrong) / len(hits) if hits else None,
        "paraphrases": len(paraphrases),
        "paraphrase_hits": len(paraphrase_hits),
        "paraphrase_hits_right_topic": len(right_topic),
        "paraphrase_hits_still_correct": len(still_correct),
        "paraphrase_still_correct_share": len(still_correct) / len(paraphrase_hits) if paraphrase_hits else None,
        "lookalikes": len(lookalikes),
        "lookalike_hits": sum(result["outcome"] == "hit" for result in lookalikes),
        "average_hit_latency_ms": average(hits, "latency_ms"),
        "average_miss_latency_ms": average(misses, "latency_ms"),
        "cost_usd": sum(result["cost_usd"] for result in results),
        "saved_usd": sum(result["saved_usd"] for result in results),
        "saved_by_correct_reuses_usd": sum(result["saved_usd"] for result in correct),
    }


def answer_stability(runs: list[dict]) -> dict:
    """How often the LLM gave the same kind of reply to the same question in different runs."""
    verdicts: dict[str, set[bool]] = {}
    times_answered: dict[str, int] = {}
    for run in runs:
        for result in run["results"]:
            if result["outcome"] == "miss":
                verdicts.setdefault(result["id"], set()).add(result["supported"])
                times_answered[result["id"]] = times_answered.get(result["id"], 0) + 1
    repeated = [question_id for question_id, count in times_answered.items() if count > 1]
    changed = sorted(question_id for question_id in repeated if len(verdicts[question_id]) > 1)
    return {"questions_answered_more_than_once": len(repeated), "changed_between_runs": changed}


def pair_similarities(questions: list[Question], embedder) -> list[dict]:
    """Similarity of every paraphrase and lookalike to the question it refers to."""
    by_id = {question.id: question for question in questions}
    vectors = dict(zip(by_id, embedder.embed([question.question for question in questions])))
    pairs = []
    for question in questions:
        if question.refers_to is None:
            continue
        similarity = cosine_similarity(vectors[question.id], vectors[question.refers_to][None, :])[0]
        pairs.append(
            {
                "kind": question.kind,
                "id": question.id,
                "question": question.question,
                "refers_to": question.refers_to,
                "other_question": by_id[question.refers_to].question,
                "similarity": float(similarity),
            }
        )
    return pairs


def count_pairs_at(pairs: list[dict], thresholds=THRESHOLDS) -> list[dict]:
    rows = []
    for threshold in thresholds:
        row = {"threshold": threshold}
        for kind in ("paraphrase", "lookalike"):
            of_kind = [pair for pair in pairs if pair["kind"] == kind]
            row[f"{kind}s"] = len(of_kind)
            row[f"{kind}s_at_or_above"] = sum(pair["similarity"] >= threshold for pair in of_kind)
        rows.append(row)
    return rows


def format_comparison(rows: list[dict]) -> str:
    def share(value: float | None) -> str:
        return "  -" if value is None else f"{value:.0%}"

    def money(value: float) -> str:
        return f"${value:.4f}"

    lines = [
        "threshold  hit rate  hits  correct  wrong  wrong share   paraphrases hit   still correct   lookalikes hit",
    ]
    for row in rows:
        lines.append(
            f"{row['threshold']:>9.2f}  {share(row['hit_rate']):>8}  {row['hits']:>4}  {row['correct_reuses']:>7}  "
            f"{row['wrong_reuses']:>5}  {share(row['wrong_share_of_hits']):>11}   "
            f"{row['paraphrase_hits']:>4} of {row['paraphrases']:<3}       "
            f"{row['paraphrase_hits_still_correct']:>3} ({share(row['paraphrase_still_correct_share']):>4})   "
            f"{row['lookalike_hits']:>4} of {row['lookalikes']}"
        )
    lines += ["", "threshold  hit latency  miss latency      cost     saved  saved by correct reuses"]
    for row in rows:
        hit = "-" if row["average_hit_latency_ms"] is None else f"{row['average_hit_latency_ms']:.0f} ms"
        miss = "-" if row["average_miss_latency_ms"] is None else f"{row['average_miss_latency_ms']:.0f} ms"
        lines.append(
            f"{row['threshold']:>9.2f}  {hit:>11}  {miss:>12}  {money(row['cost_usd']):>8}  "
            f"{money(row['saved_usd']):>8}  {money(row['saved_by_correct_reuses_usd']):>12}"
        )
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    questions = load_questions()
    runs = [load_run(threshold) for threshold in THRESHOLDS]
    rows = [compare_run(run, questions) for run in runs]
    stability = answer_stability(runs)
    print(format_comparison(rows))
    print(
        f"\nSame question answered in more than one run: {stability['questions_answered_more_than_once']}; "
        f"'covered' / 'not covered' changed between runs for {len(stability['changed_between_runs'])}: "
        f"{', '.join(stability['changed_between_runs']) or 'none'}"
    )
    report = {"comparison": rows, "answer_stability": stability}

    if "--pairs" in argv:
        from app.embeddings import Embedder

        pairs = pair_similarities(questions, Embedder(Settings.from_env().embedding_model))
        counts = count_pairs_at(pairs)
        print("\nEach paraphrase and lookalike scored against the question it refers to:")
        print("threshold  paraphrases at or above  lookalikes at or above")
        for row in counts:
            print(
                f"{row['threshold']:>9.2f}  {row['paraphrases_at_or_above']:>10} of {row['paraphrases']:<10}"
                f"  {row['lookalikes_at_or_above']:>9} of {row['lookalikes']}"
            )
        for kind in ("lookalike", "paraphrase"):
            print(f"\n{kind}s, highest similarity first:")
            for pair in sorted((p for p in pairs if p["kind"] == kind), key=lambda p: -p["similarity"]):
                print(f"  {pair['similarity']:.3f}  {pair['question']}   <->   {pair['other_question']}")
        report["pairs"] = pairs
        report["pair_counts"] = counts

    output = RESULTS_DIR / "threshold-comparison.json"
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nDetails: {output}")


if __name__ == "__main__":
    main(sys.argv[1:])
