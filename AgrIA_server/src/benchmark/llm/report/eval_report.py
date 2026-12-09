"""Report evaluation harness (scientific publication).

Evaluates the ``generate_report_node`` — the LLM call that turns a parcel's
structured JSON (crop metadata + eco-scheme payment estimate) into a Markdown
agricultural report.

The key metric for the paper is **numeric faithfulness**: every number the
report cites must exist in the source JSON (no hallucinated hectares, rates or
totals). The harness:

1. loads the source JSONs (the examples under ``assets/LLM_assets/prompts/
   examples/`` plus any curated set in ``report_eval_set.json``),
2. runs the production node over each,
3. extracts every number from the generated report and checks each one against
   the set of numbers present in the source JSON (with a small tolerance and
   unit-aware rounding, e.g. 7.07 ha vs 7.0703),
4. reports:
   - **numeric_precision**: share of cited numbers that are faithful,
   - **key_fact_recall**: share of headline source figures (totals, areas,
     rates) that the report actually mentions,
   - **latency** per case.

Usage (from ``AgrIA_server``):

    uv run python -m src.benchmark.llm.report.eval_report
    uv run python -m src.benchmark.llm.report.eval_report --model ia-general
    uv run python -m src.benchmark.llm.report.eval_report --all-models

Outputs (under ``src/benchmark/llm/results/report_<model>_<timestamp>/``):
``metrics.json``, ``per_case.csv``, ``reports/`` (the generated Markdown).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import structlog
from langchain_core.messages import HumanMessage

from ..common import (
    MODEL_REGISTRY,
    extract_numbers,
    make_client,
    results_dir_for,
    run_metadata,
    save_csv,
    save_json,
)

logger = structlog.get_logger(__name__)

MANUAL_SET_PATH = Path(__file__).parent / "report_eval_set.json"

# Numbers cited in a report are faithful if they match a source number within
# this absolute tolerance (covers rounding like 7.07 vs 7.0703).
TOLERANCE = 0.05


def _all_numbers(obj: Any) -> list[float]:
    """Every numeric leaf in the source JSON."""
    found: list[float] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, (int, float)) and not isinstance(o, bool):
            found.append(float(o))

    walk(obj)
    return found


def _key_facts(source: dict) -> dict[str, float]:
    """Headline figures a faithful report must mention."""
    facts: dict[str, float] = {}
    if "Total_Parcel_Area_ha" in source:
        facts["total_parcel_area_ha"] = float(source["Total_Parcel_Area_ha"])
    for entry in source.get("Estimated_Total_Payment", []):
        eco = str(entry.get("Ecoscheme_ID", "?"))
        if "Total_Area_ha" in entry:
            facts[f"area_{eco}"] = float(entry["Total_Area_ha"])
        for region in ("Peninsular", "Insular"):
            total = entry.get(region, {}).get("Total_with_Pluriannuality_EUR")
            if total not in (None, "N/A"):
                facts[f"total_{eco}_{region}"] = float(total)
    final = source.get("Final_Results", {})
    for key in (
        "Total_Aid_without_Pluriannuality_EUR",
        "Total_Aid_with_Pluriannuality_EUR",
    ):
        if key in final:
            facts[f"final_{key}"] = float(final[key])
    return facts


def _extract_report_numbers(text: str) -> list[float]:
    """All numbers in the generated Markdown.

    Delegates to :func:`extract_numbers` (``common.py``), which understands the
    Spanish thousands separator (``5.668,94`` -> ``5668.94``) as well as the
    plain decimal comma / point. Non-breaking spaces are normalised first so a
    number split across an nbsp is still read as one figure.
    """
    return extract_numbers(text.replace("\u00a0", " "))


def _is_faithful(value: float, source_numbers: list[float]) -> bool:
    return any(abs(value - s) <= TOLERANCE for s in source_numbers)


def load_cases() -> list[dict[str, Any]]:
    from ....config.constants import BASE_PROMPTS_PATH

    cases: list[dict[str, Any]] = []
    for path in sorted(BASE_PROMPTS_PATH.glob("examples/*_example_*.json")):
        cases.append(
            {
                "id": path.stem,
                "source": json.loads(path.read_text(encoding="utf-8")),
                "visual_description": (
                    "Esta imagen satélite muestra una parcela irregular delimitada y "
                    "dividida por líneas blancas. Destacan extensas zonas doradas de "
                    "cultivo seco, combinadas con cuadrículas de vegetación verde."
                ),
            }
        )
    if MANUAL_SET_PATH.exists():
        cases.extend(json.loads(MANUAL_SET_PATH.read_text(encoding="utf-8")))
    return cases


def run_case(case: dict[str, Any], client, model_name: str) -> tuple[str, float]:
    """Run one case through the production report node."""
    from ....agent.nodes.report_node import generate_report_node

    state: dict[str, Any] = {
        "messages": [HumanMessage(content="Genera el informe de la parcela.")],
        "lang": "es",
        "crop_metadata": case["source"],
        "visual_description": case.get("visual_description", ""),
        "correction_feedback": None,
        "report_retry_count": 0,
    }

    start = time.perf_counter()
    update = generate_report_node(state, client, model_name)
    elapsed = time.perf_counter() - start

    report = update.get("assessment_report") or ""
    if not report:
        report = str(update["messages"][-1].content)
    return report, elapsed


def evaluate_model(model_name: str, cases: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
    client = make_client(model_name)
    reports_dir = out_dir / "reports"
    reports_dir.mkdir(exist_ok=True)

    precisions: list[float] = []
    recalls: list[float] = []
    latencies: list[float] = []
    per_case: list[dict[str, Any]] = []

    for case in cases:
        try:
            report, elapsed = run_case(case, client, model_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("report_eval_case_failed", case_id=case["id"], error=str(exc))
            report, elapsed = "", 0.0

        (reports_dir / f"{case['id']}.md").write_text(report, encoding="utf-8")

        source_numbers = _all_numbers(case["source"])
        cited = _extract_report_numbers(report)
        faithful = [v for v in cited if _is_faithful(v, source_numbers)]
        precision = len(faithful) / len(cited) if cited else 0.0

        keys = _key_facts(case["source"])
        recalled = [k for k, v in keys.items() if _is_faithful(v, cited)]
        recall = len(recalled) / len(keys) if keys else 1.0

        precisions.append(precision)
        recalls.append(recall)
        latencies.append(elapsed)
        per_case.append(
            {
                "id": case["id"],
                "n_cited_numbers": len(cited),
                "n_faithful": len(faithful),
                "numeric_precision": round(precision, 3),
                "key_facts_total": len(keys),
                "key_facts_recalled": len(recalled),
                "key_fact_recall": round(recall, 3),
                "missing_key_facts": ",".join(k for k in keys if k not in recalled),
                "latency_s": round(elapsed, 3),
            }
        )

    n = len(cases)
    summary = {
        "model": model_name,
        "n_cases": n,
        "numeric_precision": sum(precisions) / n if n else 0.0,
        "key_fact_recall": sum(recalls) / n if n else 0.0,
        "latency_p50_s": sorted(latencies)[n // 2] if n else 0.0,
        "latency_mean_s": sum(latencies) / n if n else 0.0,
    }
    save_csv(out_dir / "per_case.csv", per_case)
    save_json(out_dir / "metrics.json", {**run_metadata(), **summary})
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Report evaluation harness")
    parser.add_argument("--model", choices=MODEL_REGISTRY, default=None)
    parser.add_argument("--all-models", action="store_true", help="Run every model in the registry")
    parser.add_argument("--limit", type=int, default=0, help="Only first N cases")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cases = load_cases()
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        print("No report cases found (check assets/LLM_assets/prompts/examples/).")
        return 1

    models = MODEL_REGISTRY if args.all_models else [args.model or MODEL_REGISTRY[0]]
    overall: dict[str, Any] = {}
    for model in models:
        out_dir = results_dir_for(f"report_{model}")
        summary = evaluate_model(model, cases, out_dir)
        overall[model] = summary
        print(f"\n=== {model} ===")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    save_json(results_dir_for("report_summary") / "summary.json", overall)
    return 0


if __name__ == "__main__":
    sys.exit(main())
