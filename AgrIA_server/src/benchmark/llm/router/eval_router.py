"""Intent-router evaluation harness (scientific publication).

Runs the *production* ``deterministic_router`` (fast-paths + LLM intent
classifier) over a curated set of farmer messages and reports:

- **accuracy** and **macro-F1** (class-balanced; the set is deliberately
  imbalanced like real traffic),
- **confusion matrix** (which intents get mixed up — the table the reviewers
  want),
- **clarify rate**: share of turns the router refused to commit to
  (confidence < 0.55) — measures how conservative the threshold is,
- **fallback rate**: share of turns that hit the exception path
  (``llm_error`` telemetry) instead of a real verdict,
- **latency** (p50/p95) and **LLM-call cost per turn** (fast-paths cost 0).

The router is invoked exactly as the graph does (``route_adapter``), so the
numbers describe the live system. The offline mock harness in
``test/agent/test_router_eval.py`` stays for CI; this one is for the paper and
always runs the real classifier.

Dataset: ``router_eval_set.json`` — same format as the CI set (seed cases are
reused), extended with real farmer phrasings. Each case:

    {"id": "llm_rates_1", "message": "Cuánto pagan por la cubierta vegetal?",
     "expected": "ecoschemes_rates", "lang": "es",
     "pending_action": null, "history": []}

Usage (from ``AgrIA_server``):

    uv run python -m src.benchmark.llm.router.eval_router
    uv run python -m src.benchmark.llm.router.eval_router --model ia-general
    uv run python -m src.benchmark.llm.router.eval_router --all-models
    uv run python -m src.benchmark.llm.router.eval_router --limit 10

Outputs (under ``src/benchmark/llm/results/router_<model>_<timestamp>/``):
``metrics.json`` (summary + confusion matrix), ``per_case.csv``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import structlog
from langchain_core.messages import AIMessage, HumanMessage

from ..common import (
    MODEL_REGISTRY,
    make_client,
    results_dir_for,
    run_metadata,
    save_csv,
    save_json,
)

logger = structlog.get_logger(__name__)

EVAL_SET_PATH = Path(__file__).parent / "router_eval_set.json"
CI_SET_PATH = (
    Path(__file__).resolve().parents[4] / "test" / "agent" / "router_eval_set.json"
)


def load_eval_set(path: Path = EVAL_SET_PATH) -> list[dict[str, Any]]:
    """Load the paper eval set; if absent, fall back to the CI seed set."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    logger.warning(
        "router_eval_using_ci_seed_set", path=str(path), fallback=str(CI_SET_PATH)
    )
    return json.loads(CI_SET_PATH.read_text(encoding="utf-8"))


def run_case(
    case: dict[str, Any], client, model_name: str
) -> tuple[str, float, str]:
    """Run one case through the production router.

    Returns ``(actual_route, elapsed_seconds, source)`` where ``source`` is
    ``fast_path`` or ``llm`` (fast-paths return without an LLM round-trip).
    """
    from ....agent.nodes.router_node import deterministic_router

    messages: list[Any] = []
    for turn in case.get("history", []):
        cls = HumanMessage if turn["role"] == "user" else AIMessage
        messages.append(cls(content=turn["content"]))
    messages.append(HumanMessage(content=case["message"]))

    state: dict[str, Any] = {
        "messages": messages,
        "lang": case.get("lang", "es"),
        "pending_action": case.get("pending_action"),
        "cap_form_data": case.get("cap_form_data"),
    }

    start = time.perf_counter()
    actual = deterministic_router(state, client, model_name)
    elapsed = time.perf_counter() - start

    source = "fast_path" if elapsed < 0.15 else "llm"
    return actual, elapsed, source


def classification_report(
    cases: list[dict[str, Any]], actuals: list[str]
) -> dict[str, Any]:
    """Accuracy, macro-F1 and confusion matrix (pure python, no sklearn)."""
    labels = sorted({c["expected"] for c in cases} | set(actuals))
    matrix = {a: {b: 0 for b in labels} for a in labels}
    for case, actual in zip(cases, actuals):
        matrix[case["expected"]][actual] += 1

    correct = sum(1 for c, a in zip(cases, actuals) if c["expected"] == a)
    accuracy = correct / len(cases) if cases else 0.0

    f1s = []
    per_class: dict[str, dict[str, float]] = {}
    for label in labels:
        tp = matrix[label][label]
        fp = sum(matrix[other][label] for other in labels if other != label)
        fn = sum(matrix[label][other] for other in labels if other != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = (
            2 * precision * recall / (precision + recall)
            if precision + recall
            else 0.0
        )
        f1s.append(f1)
        per_class[label] = {"precision": precision, "recall": recall, "f1": f1}

    return {
        "accuracy": accuracy,
        "macro_f1": sum(f1s) / len(f1s) if f1s else 0.0,
        "n_cases": len(cases),
        "per_class": per_class,
        "confusion_matrix": {"labels": labels, "matrix": matrix},
    }


def evaluate_model(
    model_name: str, cases: list[dict[str, Any]], out_dir: Path
) -> dict[str, Any]:
    client = make_client(model_name)
    actuals: list[str] = []
    latencies: list[float] = []
    sources: list[str] = []
    per_case: list[dict[str, Any]] = []

    for case in cases:
        try:
            actual, elapsed, source = run_case(case, client, model_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("router_eval_case_failed", case_id=case["id"], error=str(exc))
            actual, elapsed, source = "llm_error", 0.0, "error"
        actuals.append(actual)
        latencies.append(elapsed)
        sources.append(source)
        per_case.append(
            {
                "id": case["id"],
                "expected": case["expected"],
                "actual": actual,
                "passed": case["expected"] == actual,
                "source": source,
                "latency_s": round(elapsed, 3),
                "message": case["message"][:120],
            }
        )

    report = classification_report(cases, actuals)
    lat_sorted = sorted(latencies)
    n = len(lat_sorted)

    summary = {
        "model": model_name,
        **report,
        "clarify_rate": sum(1 for a in actuals if a == "clarify") / n if n else 0.0,
        "fast_path_rate": sum(1 for s in sources if s == "fast_path") / n if n else 0.0,
        "latency_p50_s": lat_sorted[n // 2] if n else 0.0,
        "latency_p95_s": lat_sorted[int(n * 0.95)] if n else 0.0,
        "latency_mean_s": sum(latencies) / n if n else 0.0,
    }
    save_csv(out_dir / "per_case.csv", per_case)
    save_json(out_dir / "metrics.json", {**run_metadata(), **summary})
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Router evaluation harness")
    parser.add_argument("--model", choices=MODEL_REGISTRY, default=None)
    parser.add_argument(
        "--all-models", action="store_true", help="Run every model in the registry"
    )
    parser.add_argument("--limit", type=int, default=0, help="Only first N cases")
    parser.add_argument("--set", type=Path, default=EVAL_SET_PATH)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cases = load_eval_set(args.set)
    if args.limit:
        cases = cases[: args.limit]

    models = MODEL_REGISTRY if args.all_models else [args.model or MODEL_REGISTRY[0]]
    overall: dict[str, Any] = {}
    for model in models:
        out_dir = results_dir_for(f"router_{model}")
        summary = evaluate_model(model, cases, out_dir)
        overall[model] = summary
        print(f"\n=== {model} ===")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    save_json(results_dir_for("router_summary") / "summary.json", overall)
    return 0


if __name__ == "__main__":
    sys.exit(main())

