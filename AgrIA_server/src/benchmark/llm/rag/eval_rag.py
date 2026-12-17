"""RAG evaluation harness for the ``cap_query`` node (scientific publication).

Two groups of metrics, both computed on the same curated question set:

1. **Retrieval metrics** (no LLM judge needed, cheap, defensible):
   - ``context_precision`` / ``context_recall`` (RAGAS, reference-context based)
   - ``hit_rate@k`` and ``MRR``: does a relevant chunk reach the top-k?

2. **Generation metrics** (RAGAS LLM-as-judge over the real node output):
   - ``faithfulness``: every claim in the answer supported by the retrieved
     context (the anti-hallucination metric for a regulatory assistant).
   - ``answer_relevancy``: the answer addresses the question.
   - ``answer_correctness``: the answer matches the curated reference answer.

The retrieval step runs the *production* code path
(``get_or_create_knowledge_base`` + ``query_knowledge_base``) and the answer
step runs the *production* node (``cap_query_node``), so the numbers describe
the system as it actually works.

Dataset: ``rag_eval_set.jsonl`` — one JSON object per line:

    {
      "id": "q001",
      "lang": "es",
      "question": "¿Qué porcentaje de rotación exige la práctica P3?",
      "reference_answer": "Al menos el 50% de la superficie acogida debe rotar...",
      "relevant_sources": ["220930_nota_aclaratoria_aplicacion_eco_regimenes.md"]
    }

``relevant_sources`` are file names under ``assets/LLM_assets/context/files``;
the harness maps them to the exact chunks the KB ingested, which is what RAGAS
needs as ``reference_contexts``.

Usage (from ``AgrIA_server``):

    uv run python -m src.benchmark.llm.rag.eval_rag                  # production model
    uv run python -m src.benchmark.llm.rag.eval_rag --model ia-general
    uv run python -m src.benchmark.llm.rag.eval_rag --all-models     # every local model
    uv run python -m src.benchmark.llm.rag.eval_rag --limit 5        # smoke test
    uv run python -m src.benchmark.llm.rag.eval_rag --retrieval-only # skip LLM steps

Outputs (under ``src/benchmark/llm/results/rag_<model>_<timestamp>/``):
``retrieval_metrics.json``, ``generation_metrics.json``, ``per_case.csv`` and
``answers/`` (raw node output per case, for manual inspection).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import structlog
from langchain_core.messages import HumanMessage
from ragas import evaluate
from ragas.dataset_schema import EvaluationDataset, SingleTurnSample
from ragas.llms import LangchainLLMWrapper
from ragas.metrics import (
    AnswerCorrectness,
    AnswerRelevancy,
    AnswerSimilarity,
    ContextPrecision,
    ContextRecall,
    Faithfulness,
)
from ragas.run_config import RunConfig

from ....utils.rag_utils import get_or_create_knowledge_base
from ..common import (
    MODEL_REGISTRY,
    make_client,
    make_judge_client,
    make_judge_embeddings,
    results_dir_for,
    run_metadata,
    save_csv,
    save_json,
)

logger = structlog.get_logger(__name__)

EVAL_SET_PATH = Path(__file__).parent / "rag_eval_set.jsonl"
TOP_K = 20  # same as production cap_query_node
# Judge-call tuning: the endpoint serves a single chat model, and the ragas
# defaults (max_workers=16, timeout=180 s) fast-fail most judge calls on the
# huge context_precision prompts (25/30 NaN in the 2026-12-15 runs). Measured
# with 8 workers / 600 s / 2 retries: 0/30 failures (cp_repro2, 684 s).
JUDGE_RUN_CONFIG = RunConfig(max_workers=8, timeout=600, max_retries=2)


def load_eval_set(path: Path = EVAL_SET_PATH) -> list[dict[str, Any]]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def build_reference_contexts(collection, cases: list[dict[str, Any]]) -> list[list[str]]:
    """Map each case's ``relevant_sources`` (file names) to the exact KB chunks.

    RAGAS ``reference_contexts`` must be the passages that contain the answer,
    so we use the chunks the KB actually ingested from those files (deterministic
    given the corpus + chunker), not a re-chunking of the raw documents.
    """
    all_docs = collection.get(include=["documents", "metadatas"])
    by_file: dict[str, list[str]] = {}
    for doc, meta in zip(all_docs["documents"], all_docs["metadatas"]):
        by_file.setdefault(meta.get("source_file", ""), []).append(doc)

    reference_contexts: list[list[str]] = []
    for case in cases:
        chunks: list[str] = []
        for source in case.get("relevant_sources", []):
            chunks.extend(by_file.get(source, []))
        if not chunks:
            logger.warning(
                "rag_eval_no_reference_chunks",
                case_id=case.get("id"),
                sources=case.get("relevant_sources"),
                known_files=sorted(by_file),
            )
        reference_contexts.append(chunks)
    return reference_contexts


def retrieve(collection, question: str) -> tuple[list[str], list[str]]:
    """Production retrieval path.

    Returns ``(chunk_texts, source_files)`` for the top-k results. The chunk
    texts are the raw KB content (no ``--- FROM:`` prefix) so RAGAS can score
    them; the source files are kept for provenance in the per-case CSV.
    """
    results = collection.query(query_texts=[question], n_results=TOP_K)
    docs = results.get("documents", [[]])[0]
    metadatas = results.get("metadatas", [[]])[0]
    return docs, [meta.get("source_file", "") for meta in metadatas]


def run_case_answer(node_state: dict, client, model_name: str) -> str:
    """Run the production ``cap_query_node`` on a single-turn state."""
    from ....agent.nodes.cap_query_node import cap_query_node

    update = cap_query_node(node_state, client, model_name)
    message = update["messages"][-1]
    return str(message.content)


def _mean_or_nan(series: Any, name: str) -> float:
    """Mean of a RAGAS metric column, ignoring per-sample judge failures.

    RAGAS returns ``NaN`` for a sample when the LLM judge produces an
    unparseable verdict (a transient provider glitch, not a signal about the
    system). A plain ``.mean()`` would propagate that single ``NaN`` to the
    whole metric and hide the real number, so we drop the failed samples and
    log how many there were. Returns ``float("nan")`` only when *every* sample
    failed (nothing to average).
    """
    valid = series.dropna()
    n_failed = int(series.isna().sum())
    if n_failed:
        logger.warning(
            "ragas_metric_judge_failures",
            metric=name,
            n_failed=n_failed,
            n_total=int(len(series)),
        )
    if valid.empty:
        return float("nan")
    return float(valid.mean())


def retrieval_metrics(
    cases: list[dict[str, Any]],
    retrieved: list[list[str]],
    retrieved_files: list[list[str]],
    reference_contexts: list[list[str]],
    judge_model: str | None = None,
) -> dict[str, Any]:
    """RAGAS context metrics + hit-rate / MRR.

    ``context_precision`` and ``context_recall`` are RAGAS LLM-judged metrics
    (they decide per-chunk relevance against the reference chunks); ``hit_rate``
    and ``MRR`` are deterministic: a retrieved chunk is relevant iff it is one
    of the case's reference chunks.
    """
    samples = [
        SingleTurnSample(
            user_input=case["question"],
            retrieved_contexts=retrieved[i],
            reference_contexts=reference_contexts[i],
            reference=case.get("reference_answer", ""),
        )
        for i, case in enumerate(cases)
    ]
    dataset = EvaluationDataset(samples=samples)
    judge = LangchainLLMWrapper(make_judge_client(judge_model))
    result = evaluate(
        dataset,
        metrics=[ContextPrecision(), ContextRecall()],
        llm=judge,
        show_progress=False,
        run_config=JUDGE_RUN_CONFIG,
    )
    summary = result.to_pandas()

    hit_rate, mrr = 0.0, 0.0
    n_scored = 0
    for i, case in enumerate(cases):
        if not case.get("relevant_sources"):
            continue
        n_scored += 1
        ref_set = set(reference_contexts[i])
        rank = next(
            (r for r, chunk in enumerate(retrieved[i], start=1) if chunk in ref_set),
            None,
        )
        if rank is not None:
            hit_rate += 1.0
            mrr += 1.0 / rank
    return {
        "context_precision": _mean_or_nan(summary["context_precision"], "context_precision"),
        "context_recall": _mean_or_nan(summary["context_recall"], "context_recall"),
        "hit_rate_at_k": hit_rate / n_scored if n_scored else 0.0,
        "mrr": mrr / n_scored if n_scored else 0.0,
        "k": TOP_K,
        "n_cases": len(cases),
        "n_scored": n_scored,
    }


def generation_metrics(
    cases: list[dict[str, Any]],
    retrieved: list[list[str]],
    answers: list[str],
    judge_model: str | None = None,
) -> dict[str, Any]:
    """RAGAS LLM-as-judge metrics over the real node answers."""
    samples = [
        SingleTurnSample(
            user_input=case["question"],
            retrieved_contexts=retrieved[i],
            response=answers[i],
            reference=case.get("reference_answer", ""),
        )
        for i, case in enumerate(cases)
    ]
    dataset = EvaluationDataset(samples=samples)
    judge = LangchainLLMWrapper(make_judge_client(judge_model))
    emb = make_judge_embeddings()
    result = evaluate(
        dataset,
        metrics=[
            Faithfulness(llm=judge),
            AnswerRelevancy(llm=judge, embeddings=emb),
            AnswerCorrectness(
                llm=judge,
                embeddings=emb,
                answer_similarity=AnswerSimilarity(embeddings=emb),
            ),
        ],
        llm=judge,
        embeddings=emb,
        show_progress=False,
        run_config=JUDGE_RUN_CONFIG,
    )
    summary = result.to_pandas()
    return {
        "faithfulness": _mean_or_nan(summary["faithfulness"], "faithfulness"),
        "answer_relevancy": _mean_or_nan(summary["answer_relevancy"], "answer_relevancy"),
        "answer_correctness": _mean_or_nan(summary["answer_correctness"], "answer_correctness"),
        "n_cases": len(cases),
    }


def evaluate_model(
    model_name: str,
    cases: list[dict[str, Any]],
    out_dir: Path,
    retrieval_only: bool = False,
    judge_model: str | None = None,
) -> dict[str, Any]:
    """Run the full pipeline for one model and persist every artefact."""
    from ....agent.nodes.cap_query_node import cap_query_node  # noqa: F401  (import check)

    collection = get_or_create_knowledge_base(reset_database=False)
    reference_contexts = build_reference_contexts(collection, cases)

    client = make_client(model_name)
    retrieved: list[list[str]] = []
    retrieved_files: list[list[str]] = []
    answers: list[str] = []
    per_case: list[dict[str, Any]] = []
    answers_dir = out_dir / "answers"
    answers_dir.mkdir(exist_ok=True)

    for case in cases:
        logger.info("rag_eval_case", case_id=case["id"], model=model_name)
        chunks, files = retrieve(collection, case["question"])
        retrieved.append(chunks)
        retrieved_files.append(files)

        row: dict[str, Any] = {
            "id": case["id"],
            "lang": case.get("lang", "es"),
            "question": case["question"],
            "retrieved_files": ";".join(files[:5]),
        }
        per_case.append(row)

        if retrieval_only:
            continue

        state = {
            "messages": [HumanMessage(content=case["question"])],
            "lang": case.get("lang", "es"),
        }
        try:
            answer = run_case_answer(state, client, model_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("rag_eval_answer_failed", case_id=case["id"], error=str(exc))
            answer = f"[ERROR] {exc}"
        answers.append(answer)
        (answers_dir / f"{case['id']}.md").write_text(answer, encoding="utf-8")
        row["answer_chars"] = len(answer)

    save_csv(out_dir / "per_case.csv", per_case)

    summary: dict[str, Any] = {
        "model": model_name,
        "retrieval": retrieval_metrics(
            cases, retrieved, retrieved_files, reference_contexts, judge_model=judge_model
        ),
    }
    if not retrieval_only:
        summary["generation"] = generation_metrics(
            cases, retrieved, answers, judge_model=judge_model
        )

    save_json(out_dir / "metrics.json", {**run_metadata(), **summary})
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="RAG evaluation harness (cap_query)")
    parser.add_argument("--model", choices=MODEL_REGISTRY, default=None)
    parser.add_argument("--all-models", action="store_true", help="Run every model in the registry")
    parser.add_argument("--limit", type=int, default=0, help="Only first N cases")
    parser.add_argument(
        "--retrieval-only",
        action="store_true",
        help="Skip the LLM answer + generation metrics (cheap retrieval check)",
    )
    parser.add_argument(
        "--judge-model",
        default=None,
        help="Model used as the LLM judge (default: LLM_MODEL_NAME from .env)",
    )
    parser.add_argument("--set", type=Path, default=EVAL_SET_PATH)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not EVAL_SET_PATH.exists() or not load_eval_set(args.set):
        print(
            f"No evaluation set at {args.set}. Curate rag_eval_set.jsonl first "
            "(see the module docstring for the format)."
        )
        return 1

    cases = load_eval_set(args.set)
    if args.limit:
        cases = cases[: args.limit]

    models = MODEL_REGISTRY if args.all_models else [args.model or MODEL_REGISTRY[0]]
    overall: dict[str, Any] = {}
    for model in models:
        out_dir = results_dir_for(f"rag_{model}")
        summary = evaluate_model(
            model, cases, out_dir, retrieval_only=args.retrieval_only, judge_model=args.judge_model
        )
        overall[model] = summary
        print(f"\n=== {model} ===")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    save_json(results_dir_for("rag_summary") / "summary.json", overall)
    return 0


if __name__ == "__main__":
    sys.exit(main())
