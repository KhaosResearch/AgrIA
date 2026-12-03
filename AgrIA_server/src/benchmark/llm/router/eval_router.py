"""Intent-router evaluation harness (scientific publication).

Runs the *production* router (``route_with_confidence`` — fast-paths + LLM
intent classifier) over a curated set of farmer messages and reports:

- **accuracy** and **macro-F1** (class-balanced; the set is deliberately
  imbalanced like real traffic),
- **confusion matrix** (which intents get mixed up — the table the reviewers
  want),
- **clarify rate**: share of turns the router refused to commit to
  (confidence < 0.55) — measures how conservative the threshold is,
- **fallback rate**: share of turns that hit the exception path
  (``llm_error`` telemetry) instead of a real verdict,
- **latency** (p50/p95),
- **cost / tokens per turn**: prompt+completion tokens and USD cost (API-
  equivalent reference price; fast-paths cost 0),
- **threshold curve**: accuracy / coverage / reject-rate as the confidence
  threshold is swept (the reliability-cost frontier of the reject option),
- **calibration**: empirical accuracy per confidence bin (does the classifier's
  stated confidence match how often it is right?).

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
``metrics.json`` (summary + confusion matrix + cost), ``per_case.csv``
(per-case confidence, tokens, cost), ``threshold_curve.json`` and
``calibration.json`` (for the router calibration plots).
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
    DEFAULT_PRICING,
    MODEL_REGISTRY,
    PRICING,
    cost_for_usage,
    make_client,
    percentile,
    results_dir_for,
    run_metadata,
    save_csv,
    save_json,
    usage_tokens,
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


def run_case(case: dict[str, Any], client, model_name: str) -> dict[str, Any]:
    """Run one case through the production router.

    Returns the full ``route_with_confidence`` result plus ``elapsed_s``:
    ``{route, primary, confidence, source, usage, elapsed_s}``. The raw
    ``primary``/``confidence`` (before the production threshold) are what the
    threshold curve and calibration are recomputed from.
    """
    from ....agent.nodes.router_node import route_with_confidence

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
    result = route_with_confidence(state, client, model_name)
    result["elapsed_s"] = time.perf_counter() - start
    return result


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


def _macro_f1(pairs: list[tuple[str, str]]) -> float:
    """Macro-averaged F1 over ``(expected, actual)`` pairs (pure python)."""
    if not pairs:
        return 0.0
    labels = sorted({e for e, _ in pairs} | {a for _, a in pairs})
    f1s = []
    for label in labels:
        tp = sum(1 for e, a in pairs if e == label and a == label)
        fp = sum(1 for e, a in pairs if e != label and a == label)
        fn = sum(1 for e, a in pairs if e == label and a != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = (
            2 * precision * recall / (precision + recall)
            if precision + recall
            else 0.0
        )
        f1s.append(f1)
    return sum(f1s) / len(f1s)


def threshold_curve_points(
    llm_cases: list[dict[str, Any]], step: float = 0.05
) -> dict[str, Any]:
    """Sweep the confidence threshold and report each operating point.

    This is the reliability/coverage frontier of the router's reject option:
    raising the threshold means fewer clarifications (more decisive routing)
    but more misroutes among the turns that do get routed. ``llm_cases`` are
    the raw LLM verdicts (before the production threshold was applied), each
    ``{id, expected, primary, confidence}``.
    """
    total = len(llm_cases)
    if total == 0:
        return {"points": [], "n_llm_cases": 0}

    points: list[dict[str, Any]] = []
    t = 0.0
    while t <= 1.0 + 1e-9:
        decided = [c for c in llm_cases if c["confidence"] >= t]
        correct = sum(1 for c in decided if c["primary"] == c["expected"])
        coverage = len(decided) / total
        points.append(
            {
                "threshold": round(t, 3),
                "coverage": round(coverage, 4),
                "reject_rate": round(1.0 - coverage, 4),
                "accuracy_decided": round(correct / len(decided), 4)
                if decided
                else 0.0,
                "macro_f1_decided": round(
                    _macro_f1([(c["expected"], c["primary"]) for c in decided]), 4
                ),
                "overall_accuracy": round(correct / total, 4),
                "n_decided": len(decided),
            }
        )
        t = round(t + step, 4)
    return {"points": points, "n_llm_cases": total}


def calibration_points(
    llm_cases: list[dict[str, Any]], n_bins: int = 10
) -> dict[str, Any]:
    """Empirical accuracy per confidence bin (the calibration curve).

    A well-calibrated classifier's empirical accuracy in each bin should sit on
    the diagonal (equal to the bin's mean confidence). Empty bins are omitted.
    """
    if not llm_cases:
        return {"points": [], "n_llm_cases": 0, "n_bins": n_bins}

    points: list[dict[str, Any]] = []
    for b in range(n_bins):
        lo, hi = b / n_bins, (b + 1) / n_bins
        in_bin = [
            c
            for c in llm_cases
            if (lo <= c["confidence"] < hi)
            or (b == n_bins - 1 and c["confidence"] == 1.0)
        ]
        if not in_bin:
            continue
        mean_conf = sum(c["confidence"] for c in in_bin) / len(in_bin)
        empirical = (
            sum(1 for c in in_bin if c["primary"] == c["expected"]) / len(in_bin)
        )
        points.append(
            {
                "bin": f"{lo:.1f}-{hi:.1f}",
                "mean_confidence": round(mean_conf, 4),
                "empirical_accuracy": round(empirical, 4),
                "n": len(in_bin),
            }
        )
    return {"points": points, "n_llm_cases": len(llm_cases), "n_bins": n_bins}


def evaluate_model(
    model_name: str, cases: list[dict[str, Any]], out_dir: Path
) -> dict[str, Any]:
    client = make_client(model_name)
    routes: list[str] = []
    latencies: list[float] = []
    sources: list[str] = []
    per_case: list[dict[str, Any]] = []
    llm_cases: list[dict[str, Any]] = []

    for case in cases:
        try:
            result = run_case(case, client, model_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("router_eval_case_failed", case_id=case["id"], error=str(exc))
            result = {
                "route": "llm_error",
                "primary": None,
                "confidence": None,
                "source": "error",
                "usage": None,
                "elapsed_s": 0.0,
            }

        route = result["route"]
        elapsed = result["elapsed_s"]
        source = result["source"]
        confidence = result["confidence"]
        primary = result["primary"]
        tokens = usage_tokens(result.get("usage"))
        cost = cost_for_usage(result.get("usage"), model_name)

        routes.append(route)
        latencies.append(elapsed)
        sources.append(source)
        per_case.append(
            {
                "id": case["id"],
                "expected": case["expected"],
                "actual": route,
                "passed": case["expected"] == route,
                "source": source,
                "confidence": round(confidence, 4) if confidence is not None else "",
                "primary": primary or "",
                "prompt_tokens": tokens["prompt_tokens"],
                "completion_tokens": tokens["completion_tokens"],
                "total_tokens": tokens["total_tokens"],
                "cost_usd": round(cost, 8),
                "latency_s": round(elapsed, 3),
                "message": case["message"][:120],
            }
        )

        # Keep the raw LLM verdicts (before the production threshold) so the
        # threshold curve and calibration can be recomputed offline.
        if source == "llm" and confidence is not None and primary is not None:
            llm_cases.append(
                {
                    "id": case["id"],
                    "expected": case["expected"],
                    "primary": primary,
                    "confidence": confidence,
                }
            )

    report = classification_report(cases, routes)
    n = len(routes)

    # Cost / tokens per turn (fast-paths cost 0; only LLM turns consume tokens).
    total_cost = sum(row["cost_usd"] for row in per_case)
    total_tokens = sum(row["total_tokens"] for row in per_case)
    llm_turns = sum(1 for s in sources if s == "llm")
    llm_tokens = sum(row["total_tokens"] for row in per_case if row["source"] == "llm")

    summary = {
        "model": model_name,
        **report,
        "clarify_rate": sum(1 for a in routes if a == "clarify") / n if n else 0.0,
        "fast_path_rate": sum(1 for s in sources if s == "fast_path") / n if n else 0.0,
        "latency_p50_s": percentile(latencies, 50),
        "latency_p95_s": percentile(latencies, 95),
        "latency_mean_s": sum(latencies) / n if n else 0.0,
        # Cost / tokens per turn.
        "cost_total_usd": round(total_cost, 6),
        "cost_per_turn_usd": round(total_cost / n, 8) if n else 0.0,
        "tokens_total": total_tokens,
        "tokens_per_llm_turn": round(llm_tokens / llm_turns, 1) if llm_turns else 0.0,
        "llm_turns": llm_turns,
        "pricing": PRICING.get(model_name, DEFAULT_PRICING),
    }
    save_csv(out_dir / "per_case.csv", per_case)
    save_json(out_dir / "metrics.json", {**run_metadata(), **summary})

    # Router threshold curve + calibration (recomputed from raw LLM verdicts).
    threshold_curve = threshold_curve_points(llm_cases)
    calibration = calibration_points(llm_cases)
    save_json(out_dir / "threshold_curve.json", threshold_curve)
    save_json(out_dir / "calibration.json", calibration)
    summary["threshold_curve_points"] = len(threshold_curve["points"])
    summary["calibration_bins"] = len(calibration["points"])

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

