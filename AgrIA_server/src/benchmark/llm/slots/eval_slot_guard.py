"""Slot-guard evaluation harness (scientific publication).

Evaluates the ``cap_slot_guard_node`` — the LLM call that classifies a farmer's
reply (answer / correction / missing_information / topic_change / pause /
cancel / resume) and extracts CAP form slots from it.

Metrics:

- **classification accuracy + macro-F1 + confusion matrix** over the 7
  guard verdicts,
- **slot-level P/R/F1**: for each case, the expected slots (post-
  ``normalise_slots``) vs the extracted ones — precision (no garbage written),
  recall (nothing missed), F1, plus exact-match rate of the whole slots dict,
- **fallback rate**: share of cases where the guard returned no usable JSON
  and the deterministic fallback had to decide (a reliability signal for the
  paper's "guarded degradation" claim),
- **latency** per case.

Two datasets are combined:

1. **Synthetic** (``--synthetic N``): generated from the ``CAP_SLOTS.json``
   schema — for every slot, a realistic phrasing of its value plus noise
   variants (topic change, pause, cancel, multi-slot messages). The expected
   slots are computed with the *production* ``normalise_slots``, so the ground
   truth is deterministic and needs no manual labelling.
2. **Manual** (``slot_eval_set.json``): real farmer phrasings curated by hand
   (paraphrases, corrections, typos, mixed languages). Same JSON format as the
   router set, plus ``expected_slots`` and ``expected_classification``.

Usage (from ``AgrIA_server``):

    uv run python -m src.benchmark.llm.slots.eval_slot_guard
    uv run python -m src.benchmark.llm.slots.eval_slot_guard --synthetic 200
    uv run python -m src.benchmark.llm.slots.eval_slot_guard --model ia-general
    uv run python -m src.benchmark.llm.slots.eval_slot_guard --all-models

Outputs (under ``src/benchmark/llm/results/slots_<model>_<timestamp>/``):
``metrics.json``, ``per_case.csv``.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

import structlog
from langchain_core.messages import HumanMessage

from ....utils.cap_form_utils import load_cap_slots, normalise_slots
from ..common import (
    MODEL_REGISTRY,
    make_client,
    results_dir_for,
    run_metadata,
    save_csv,
    save_json,
)

logger = structlog.get_logger(__name__)

MANUAL_SET_PATH = Path(__file__).parent / "slot_eval_set.json"

VALID_CLASSIFICATIONS = {
    "answer",
    "correction",
    "missing_information",
    "topic_change",
    "pause",
    "cancel",
    "resume",
}

# Realistic value templates per slot type (used by the synthetic generator).
SYNTHETIC_VALUES: dict[str, list[str]] = {
    "beneficiary.nif_cif": [
        "12345678Z",
        "B12345678",
        "28990011K",
    ],
    "beneficiary.full_name": [
        "Juan Pérez García",
        "Explotaciones del Sur S.L.",
        "María López Ruiz",
    ],
    "beneficiary.iban": [
        "ES91 2100 0418 4502 0005 1332",
        "ES12 0049 1500 0512 3456 7892",
    ],
    "parcels[].parcel_id": [
        "26002A001000010000EQ",
        "14048A001001990000RM",
    ],
    "parcels[].declared_crop": [
        "olivar",
        "trigo",
        "pastos",
        "barbecho",
    ],
    "parcels[].declared_surface_ha": ["12", "45.5", "3,2"],
    "parcels[].irrigation_type": ["Secano", "Regadio"],
    "requested_aid_lines": ["P6", "P1", "P3"],
    "eco_schemes[].practice_code": ["P6", "P7"],
    "eco_schemes[].applied_surface_ha": ["10", "25.75"],
}

# Phrasing templates: {slot} is replaced by the value.
SYNTHETIC_PHRASINGS: list[str] = [
    "Mi {slot} es {value}",
    "El {slot}: {value}",
    "{value}",
    "Aquí tienes: {slot} {value}",
    "Para la solicitud, {slot} = {value}",
]

NOISE_MESSAGES: list[tuple[str, str]] = [
    ("topic_change", "¿Cuánto pagan por la cubierta vegetal este año?"),
    ("topic_change", "¿Qué requisitos tiene el ecorregimen P6?"),
    ("pause", "Espera, déjame pausar esto y sigo luego"),
    ("pause", "Puedo continuar mañana, de momento para"),
    ("cancel", "Olvida la solicitud, la cancelo"),
    ("cancel", "No quiero seguir con el formulario, cancela"),
    ("resume", "Sigo con la solicitud que teníamos"),
]


def _slot_label(name: str) -> str:
    """Human label for a slot name, from the schema (ES question, short)."""
    schema, _ = load_cap_slots()
    spec = schema.get(name, {})
    question = spec.get("question_es", name)
    return question.rstrip("?").lower()


def generate_synthetic_cases(n: int, seed: int = 42) -> list[dict[str, Any]]:
    """Generate deterministic synthetic cases from the slot schema.

    The expected slots are produced by the production ``normalise_slots``, so
    the ground truth is exactly what the system would accept — the evaluation
    then measures how often the LLM proposes what the schema accepts.
    """
    rng = random.Random(seed)
    schema, _ = load_cap_slots()
    slot_names = list(schema.keys())
    cases: list[dict[str, Any]] = []

    for i in range(n):
        kind = rng.random()
        expected_cls = "missing_information"
        if kind < 0.55:
            # Single-slot answer to the pending question.
            slot = rng.choice(slot_names)
            value = rng.choice(SYNTHETIC_VALUES.get(slot, ["valor de prueba"]))
            message = rng.choice(SYNTHETIC_PHRASINGS).format(slot=_slot_label(slot), value=value)
            expected_slots = normalise_slots({slot: value})
            expected_cls = "answer" if expected_slots else "missing_information"
            pending = f"AWAITING_SLOT:{slot}"
        elif kind < 0.75:
            # Multi-slot message (two values at once). The farmer supplies at
            # least one valid field, so the guard's correct verdict is
            # ``answer`` (the workflow advances and collects what was given),
            # exactly as for the single-slot case above. It only counts as
            # ``missing_information`` when neither value survives the schema.
            s1, s2 = rng.sample(slot_names, 2)
            v1 = rng.choice(SYNTHETIC_VALUES.get(s1, ["a"]))
            v2 = rng.choice(SYNTHETIC_VALUES.get(s2, ["b"]))
            message = f"{_slot_label(s1)}: {v1}, y el {_slot_label(s2)} es {v2}"
            expected_slots = normalise_slots({s1: v1, s2: v2})
            expected_cls = "answer" if expected_slots else "missing_information"
            pending = f"AWAITING_SLOT:{s1}"
        else:
            # Noise: non-form message while a slot is pending.
            expected_cls, message = rng.choice(NOISE_MESSAGES)
            expected_slots = {}
            pending = f"AWAITING_SLOT:{rng.choice(slot_names)}"

        cases.append(
            {
                "id": f"syn_{i:04d}",
                "message": message,
                "pending_action": pending,
                "current_slots": {},
                "workflow_status": "paused" if expected_cls == "resume" else "collect",
                "expected_classification": expected_cls,
                "expected_slots": expected_slots,
                "source": "synthetic",
            }
        )
    return cases


def load_manual_cases(path: Path = MANUAL_SET_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    cases = json.loads(path.read_text(encoding="utf-8"))
    for case in cases:
        case.setdefault("source", "manual")
        case.setdefault("current_slots", {})
        case.setdefault("workflow_status", "collect")
        case.setdefault("pending_action", None)
    return cases


def run_case(case: dict[str, Any], client, model_name: str) -> tuple[str, dict, float, bool]:
    """Run one case through the production guard node.

    Returns ``(classification, extracted_slots, elapsed, used_fallback)``.
    ``used_fallback`` is True when the guard JSON was unusable and the
    deterministic fallback decided (reconstructed from the node output).
    """
    from ....agent.nodes.cap_slot_guard_node import cap_slot_guard_node

    state: dict[str, Any] = {
        "messages": [HumanMessage(content=case["message"])],
        "lang": "es",
        "pending_action": case.get("pending_action"),
        "cap_form_data": case.get("current_slots"),
        "cap_workflow": case.get("workflow_status", "collect"),
    }

    start = time.perf_counter()
    update = cap_slot_guard_node(state, client, model_name)
    elapsed = time.perf_counter() - start

    alignment = update.get("cap_alignment") or {}
    classification = str(alignment.get("classification", "missing_information"))
    slots = alignment.get("slots") or {}
    reason = str(alignment.get("reason", ""))
    used_fallback = "without classifier JSON" in reason
    return classification, slots, elapsed, used_fallback


def slot_prf(expected: dict, predicted: dict) -> dict[str, float]:
    """Slot-level precision / recall / F1 (value-exact match)."""
    if not expected and not predicted:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0}
    tp = sum(1 for k, v in predicted.items() if expected.get(k) == v)
    precision = tp / len(predicted) if predicted else 0.0
    recall = tp / len(expected) if expected else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1}


def evaluate_model(model_name: str, cases: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
    from collections import Counter

    client = make_client(model_name)
    cls_correct = 0
    cls_counter: Counter = Counter()
    slot_metrics = []
    exact_matches = 0
    fallbacks = 0
    latencies: list[float] = []
    per_case: list[dict[str, Any]] = []

    for case in cases:
        try:
            cls, slots, elapsed, used_fallback = run_case(case, client, model_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("slots_eval_case_failed", case_id=case["id"], error=str(exc))
            cls, slots, elapsed, used_fallback = "error", {}, 0.0, False

        expected_cls = case["expected_classification"]
        expected_slots = case.get("expected_slots", {})
        cls_ok = cls == expected_cls
        cls_correct += int(cls_ok)
        cls_counter[(expected_cls, cls)] += 1
        prf = slot_prf(expected_slots, slots)
        slot_metrics.append(prf)
        exact = expected_slots == slots
        exact_matches += int(exact)
        fallbacks += int(used_fallback)
        latencies.append(elapsed)

        per_case.append(
            {
                "id": case["id"],
                "source": case.get("source", ""),
                "expected_cls": expected_cls,
                "actual_cls": cls,
                "cls_ok": cls_ok,
                "slot_f1": round(prf["f1"], 3),
                "slots_exact": exact,
                "fallback": used_fallback,
                "latency_s": round(elapsed, 3),
                "message": case["message"][:120],
            }
        )

    n = len(cases)
    labels = sorted({c["expected_classification"] for c in cases})
    matrix = {a: {b: 0 for b in labels} for a in labels}
    for (exp, act), count in cls_counter.items():
        if exp in matrix and act in matrix[exp]:
            matrix[exp][act] = count

    f1s = [m["f1"] for m in slot_metrics]
    summary = {
        "model": model_name,
        "n_cases": n,
        "classification_accuracy": cls_correct / n if n else 0.0,
        "confusion_matrix": {"labels": labels, "matrix": matrix},
        "slot_precision": sum(m["precision"] for m in slot_metrics) / n if n else 0.0,
        "slot_recall": sum(m["recall"] for m in slot_metrics) / n if n else 0.0,
        "slot_f1": sum(f1s) / n if n else 0.0,
        "slots_exact_match": exact_matches / n if n else 0.0,
        "fallback_rate": fallbacks / n if n else 0.0,
        "latency_p50_s": sorted(latencies)[n // 2] if n else 0.0,
        "latency_mean_s": sum(latencies) / n if n else 0.0,
    }
    save_csv(out_dir / "per_case.csv", per_case)
    save_json(out_dir / "metrics.json", {**run_metadata(), **summary})
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Slot-guard evaluation harness")
    parser.add_argument("--model", choices=MODEL_REGISTRY, default=None)
    parser.add_argument("--all-models", action="store_true", help="Run every model in the registry")
    parser.add_argument(
        "--synthetic",
        type=int,
        default=100,
        help="Number of synthetic cases to generate (0 to skip)",
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--limit", type=int, default=0, help="Only first N cases")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cases: list[dict[str, Any]] = []
    if args.synthetic:
        cases += generate_synthetic_cases(args.synthetic, seed=args.seed)
    cases += load_manual_cases()
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        print("No cases to evaluate (no synthetic requested and no manual set).")
        return 1

    models = MODEL_REGISTRY if args.all_models else [args.model or MODEL_REGISTRY[0]]
    overall: dict[str, Any] = {}
    for model in models:
        out_dir = results_dir_for(f"slots_{model}")
        summary = evaluate_model(model, cases, out_dir)
        overall[model] = summary
        print(f"\n=== {model} ===")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    save_json(results_dir_for("slots_summary") / "summary.json", overall)
    return 0


if __name__ == "__main__":
    sys.exit(main())
