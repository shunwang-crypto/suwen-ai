"""Small synthetic recall/update/forgetting suite, inspired by LongMemEval tasks."""

from __future__ import annotations

import argparse
import importlib.util
import json
import time
from datetime import datetime
from pathlib import Path

from eduagents_core.education.memory import MAX_CONTEXT_CHARS, recall


def evaluate(cases, *, recall_fn=recall):
    results = []
    for case in cases:
        items = [dict(item) for item in case["memories"]]
        for item in items:
            for key in ("created_at", "observed_at", "updated_at", "expires_at"):
                if item.get(key):
                    item[key] = datetime.fromisoformat(item[key])
        started = time.perf_counter_ns()
        result = recall_fn(items, case["query"], case.get("kc_names", []), now=datetime.fromisoformat(case["now"]))
        actual = [item["id"] for item in result["memories"]]
        expected = case["expected_ids"]
        results.append({
            "id": case["id"], "category": case["category"],
            "passed": actual == expected and len(json.dumps(result, ensure_ascii=False)) <= MAX_CONTEXT_CHARS
                and ("expect_confirmation" not in case or any(m.get("needs_confirmation") for m in result["memories"]) == case["expect_confirmation"]),
            "expected_ids": expected, "actual_ids": actual,
            "needs_confirmation": any(m.get("needs_confirmation") for m in result["memories"]),
            "latency_ms": (time.perf_counter_ns() - started) / 1_000_000,
        })
    positive = [r for r in results if r["expected_ids"]]
    negative = [r for r in results if not r["expected_ids"]]
    hits = [len(set(r["actual_ids"]) & set(r["expected_ids"])) for r in positive]
    metrics = {
        "hit_at_4": sum(bool(v) for v in hits) / max(1, len(positive)),
        "recall_at_4": sum(v / len(r["expected_ids"]) for v, r in zip(hits, positive, strict=True)) / max(1, len(positive)),
        "precision_at_returned": sum(v / max(1, len(r["actual_ids"])) for v, r in zip(hits, positive, strict=True)) / max(1, len(positive)),
        "mrr_at_4": sum(next((1 / i for i, cid in enumerate(r["actual_ids"], 1) if cid in r["expected_ids"]), 0) for r in positive) / max(1, len(positive)),
        "false_recall_on_abstention": sum(bool(r["actual_ids"]) for r in negative) / max(1, len(negative)),
    }
    return {"synthetic": True, "live_model": False, "generation_calls": 0, "embedding_calls": 0,
            "passed": sum(r["passed"] for r in results), "total": len(results), "metrics": metrics, "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("memory_cases.json"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline-source", type=Path, help="Saved pre-change memory.py, used only for paired offline evaluation")
    args = parser.parse_args()
    recall_fn = recall
    if args.baseline_source:
        spec = importlib.util.spec_from_file_location("memory_baseline", args.baseline_source)
        baseline = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(baseline)
        recall_fn = baseline.recall
    report = evaluate(json.loads(args.cases.read_text()), recall_fn=recall_fn)
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(serialized + "\n")
    print(serialized)
    return int(report["passed"] != report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
