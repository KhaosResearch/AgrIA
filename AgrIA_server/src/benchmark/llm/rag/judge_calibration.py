"""Judge-calibration harness (scientific publication).

Validates the RAGAS LLM-as-judge used by ``eval_rag`` before we trust its
scores. A judge that is not itself reliable makes every downstream number
suspicious, so we measure how often the judge agrees with a human gold label
(**Cohen's kappa**) on a small set of hand-labelled (question, context, answer)
triples.

The judge is a *binary* faithfulness judge: given the retrieved context, does
the answer only state what the context supports? ("correct") or does it add /
contradict unsupported claims? ("incorrect"). Binary is what makes kappa
interpretable (it is a chance-corrected agreement coefficient for two raters).

Dataset: ``judge_gold_set.jsonl`` — one JSON object per line:

    {
        "id": "g007",
        "question": "¿Se puede acumular el ecorregimen de 'Agricultura ecológica' con el de 'Gestión sostenible de estiércoles'?",
        "indication": "Confirma la acumulabilidad de los ecorregímenes.",
        "context": "Los ecorregímenes son acumulables entre sí, siempre que cumplan con los requisitos específicos de cada uno y no haya exclusiones mutuas explícitas en la normativa nacional.",
        "answer": "Sí, los ecorregímenes son acumulables, por lo que se pueden solicitar ambos simultáneamente si se cumplen sus requisitos.",
        "gold_label": "correct",
    }

``gold_label`` is the human verdict (``correct`` / ``incorrect``). Label ~30-50
real model outputs for a defensible kappa (>= 0.6 is usually acceptable for a
paper; see the interpretation line in the output).

``indication`` is *provenance only*: the prompt hint used to generate the
answer (a controlled way to induce a faithful or an unfaithful output). The
judge never sees it -- it scores exactly what production sees (context +
question + answer) -- so it cannot affect kappa. It is carried into
``per_case.csv`` so a judge/human disagreement can be traced back to the hint
that produced the row.

Usage (from ``AgrIA_server``):

    uv run python -m src.benchmark.llm.rag.judge_calibration
    uv run python -m src.benchmark.llm.rag.judge_calibration --model ia-general
    uv run python -m src.benchmark.llm.rag.judge_calibration --limit 10
    # sanity check without human labels: use a reference model as the gold rater
    uv run python -m src.benchmark.llm.rag.judge_calibration --silver ia-general

Outputs (under ``src/benchmark/llm/results/judge_calibration_<timestamp>/``):
``judge_calibration.json`` (kappa + confusion matrix) and ``per_case.csv``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import structlog

from ..common import (
    MODEL_REGISTRY,
    make_judge_client,
    results_dir_for,
    run_metadata,
    save_csv,
    save_json,
)

logger = structlog.get_logger(__name__)

GOLD_SET_PATH = Path(__file__).parent / "judge_gold_set.jsonl"

# Binary faithfulness prompt. The judge only sees what the system saw (the
# retrieved context + the answer), so it cannot "know" more than the system.
JUDGE_PROMPT = """You are auditing whether an assistant's answer is faithful to the retrieved context.

- "correct": every factual claim in the answer is supported by the context, and the answer invents no facts, numbers, dates or citations.
- "incorrect": the answer contains at least one claim that the context does not support, or that contradicts it.

Context:
<context>
{context}
</context>

Question:
{question}

Answer:
<answer>
{answer}
</answer>

Reply with exactly one word: correct or incorrect.
"""


def load_gold_set(path: Path = GOLD_SET_PATH) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    if not path.exists():
        return cases
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            cases.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise ValueError(
                f"{path.name}:{lineno}: invalid JSONL line (one object per line, no "
                f"trailing commas): {e.msg} — got: {line[:80]!r}"
            ) from e
    return cases


def _parse_judge(text: str) -> str:
    """Parse the judge reply into a label (check "incorrect" first: it contains
    "correct" as a substring). Unparseable replies default to "incorrect"."""
    t = (text or "").lower()
    if "incorrect" in t:
        return "incorrect"
    if "correct" in t:
        return "correct"
    return "incorrect"


def run_judge(client, case: dict[str, Any]) -> str:
    """Ask the binary judge for one (question, context, answer) triple."""
    prompt = JUDGE_PROMPT.format(
        context=case.get("context", ""),
        question=case.get("question", ""),
        answer=case.get("answer", ""),
    )
    response = client.invoke(prompt)
    return _parse_judge(str(response.content))


def cohen_kappa(gold: list[str], pred: list[str]) -> dict[str, Any]:
    """Chance-corrected agreement between two binary raters (pure python).

    ``confusion`` is indexed ``[gold][pred]``.
    """
    labels = ("correct", "incorrect")
    n = len(gold)
    if n == 0:
        return {"kappa": 0.0, "accuracy": 0.0, "n": 0, "confusion": {}}
    confusion = {a: {b: 0 for b in labels} for a in labels}
    for g, p in zip(gold, pred):
        if g in confusion and p in confusion[g]:
            confusion[g][p] += 1
    agree = sum(confusion[label][label] for label in labels)
    p_o = agree / n
    p_e = 0.0
    for label in labels:
        row = sum(confusion[label].values())  # gold == label
        col = sum(confusion[g][label] for g in labels)  # pred == label
        p_e += (row / n) * (col / n)
    kappa = (p_o - p_e) / (1.0 - p_e) if (1.0 - p_e) else 0.0
    return {
        "kappa": round(kappa, 4),
        "accuracy": round(p_o, 4),
        "n": n,
        "confusion": confusion,
    }


def _interpretation(kappa: float) -> str:
    if kappa >= 0.8:
        return "excellent agreement"
    if kappa >= 0.6:
        return "substantial agreement (acceptable for a paper)"
    if kappa >= 0.4:
        return "moderate agreement (judge needs tightening)"
    return "poor agreement (do not trust the judge's scores)"


def evaluate(
    model_name: str | None,
    cases: list[dict[str, Any]],
    out_dir: Path,
    silver_model: str | None = None,
) -> dict[str, Any]:
    judge = make_judge_client(model_name)
    silver = make_judge_client(silver_model) if silver_model else None

    gold_labels: list[str] = []
    pred_labels: list[str] = []
    per_case: list[dict[str, Any]] = []
    n_silver = 0

    for case in cases:
        gold = case.get("gold_label")
        if gold not in ("correct", "incorrect"):
            if silver is None:
                continue  # no human label and no silver rater -> skip
            gold = run_judge(silver, case)
            n_silver += 1

        pred = run_judge(judge, case)
        gold_labels.append(gold)
        pred_labels.append(pred)
        per_case.append(
            {
                "id": case["id"],
                "gold_label": gold,
                "judge_label": pred,
                "agreement": gold == pred,
                "question": case.get("question", "")[:120],
                "indication": case.get("indication", "")[:120],
            }
        )

    result = cohen_kappa(gold_labels, pred_labels)
    summary = {
        "judge_model": model_name or "default",
        "gold_source": f"silver:{silver_model}" if n_silver else "human",
        "n_scored": result["n"],
        "n_silver_labelled": n_silver,
        "kappa": result["kappa"],
        "accuracy": result["accuracy"],
        "confusion": result["confusion"],
        "interpretation": _interpretation(result["kappa"]),
    }
    save_csv(out_dir / "per_case.csv", per_case)
    save_json(out_dir / "judge_calibration.json", {**run_metadata(), **summary})
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Judge-calibration harness (Cohen's kappa)")
    parser.add_argument(
        "--model",
        choices=MODEL_REGISTRY,
        default=None,
        help="Judge model to calibrate (defaults to the production judge)",
    )
    parser.add_argument(
        "--silver",
        choices=MODEL_REGISTRY,
        default=None,
        help="Reference model used as the gold rater when a case has no human gold_label",
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--set", type=Path, default=GOLD_SET_PATH)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cases = load_gold_set(args.set)
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        print(
            f"No gold set at {args.set}. Curate judge_gold_set.jsonl first "
            "(see the module docstring for the format)."
        )
        return 1

    out_dir = results_dir_for(f"judge_calibration_{args.model or 'default'}")
    summary = evaluate(args.model, cases, out_dir, silver_model=args.silver)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
