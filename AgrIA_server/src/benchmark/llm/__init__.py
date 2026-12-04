"""LLM evaluation harness for the AgrIA scientific publication.

Four sub-harnesses, one per LLM decision layer of the LangGraph agent:

- ``rag``:    RAGAS + retrieval metrics for the ``cap_query`` regulatory RAG node.
- ``router``: intent-classifier accuracy / macro-F1 / confusion matrix.
- ``slots``:  slot-guard classification + slot-level F1 (extraction).
- ``report``: numeric faithfulness of the generated parcel report.

Shared helpers (clients, results, model registry) live in ``common.py``.
Run a harness from the ``AgrIA_server`` directory:

    uv run python -m src.benchmark.llm.rag.eval_rag
    uv run python -m src.benchmark.llm.router.eval_router
    uv run python -m src.benchmark.llm.slots.eval_slot_guard
    uv run python -m src.benchmark.llm.report.eval_report
"""
