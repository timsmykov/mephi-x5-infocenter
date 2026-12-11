"""Compare Luna routing with and without Decisions on frozen X5 examples."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "telegram-bot"))
from answer_models import AnswerModels, ModelRequestError, accessible


def score(result, case):
    return result["kind"] == case["expected_kind"] and all(
        re.search(pattern, result["answer"], re.IGNORECASE) for pattern in case["checks"]
    )


def compare(models, data, case):
    role = case["role"]
    evidence = accessible([row for row in data["sources"] if row["id"] in case["source_ids"]], role)
    evidence_ids = {row["id"] for row in evidence}
    candidates = accessible([card for card in data["faq"]
                             if card["id"] in case["faq_ids"] and card["source"] in evidence_ids], role)
    question = case["question"]
    started = perf_counter()
    card, decision = models.choose_faq(question, candidates)
    if card is None:
        with_decision, agent = models.generate(question, evidence)
    else:
        with_decision, agent = {"kind": "answer", "answer": card["answer"], "sources": [card["source"]]}, None
    assisted_seconds = round(perf_counter() - started, 3)
    direct, baseline = models.generate(question, evidence)
    chosen = card["id"] if card else None
    return {
        "id": case["id"], "role": role, "question": question, "authorized_sources": sorted(evidence_ids),
        "candidate_ids": [card["id"] for card in candidates], "expected_faq": case["expected_faq"],
        "chosen_faq": chosen, "route_pass": chosen == case["expected_faq"],
        "decisions_result": with_decision, "decisions_pass": score(with_decision, case),
        "decisions": decision, "fallback": agent, "decisions_seconds": assisted_seconds,
        "baseline_result": direct, "baseline_pass": score(direct, case), "baseline": baseline,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-stdin", action="store_true", help="Read the existing key from stdin.")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("fixtures") / "decisions-pilot-cases.json")
    args = parser.parse_args()
    data = json.loads(args.cases.read_text())
    key = sys.stdin.read().strip() if args.key_stdin else os.environ.get("OPENAI_API_KEY")
    models = AnswerModels(key)

    def evaluate(case):
        try:
            row = compare(models, data, case)
        except ModelRequestError as exc:
            row = {"id": case["id"], "error": str(exc)}
        print(case["id"], {k: v for k, v in row.items() if k.endswith("_pass") or k == "error"}, flush=True)
        return row

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(evaluate, data["cases"]))
    with args.report.open("x") as stream:
        json.dump(results, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    if any("error" in row for row in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
