"""Shared helpers for the LLM evaluation harnesses.

Everything here is deliberately side-effect free at import time: building a
client or a ChromaDB collection only happens when a harness asks for it, so
the modules can be imported (and linted) without network access.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog
from langchain_openai import ChatOpenAI

from ...config.config import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL_NAME

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------
# The LLMs exposed by the local OpenAI-compatible endpoint (see .env). The
# harnesses accept ``--model`` with any of these ids; ``--all-models`` runs the
# whole registry so the paper can compare the local models head to head.
#
# Keep this list in sync with the endpoint's ``/v1/models`` output.
MODEL_REGISTRY: list[str] = [
    "ia-rapido-directo",  # current production model
    "ia-rapido",
    "ia-general",
    "ia-codigo",
    "Hermes-4.3-36B",
    "Qwen3.8-27B",
    "Qwen3.6-35B-A3B",
]

RESULTS_DIR = Path(__file__).parent / "results"

# The judge model used by RAGAS LLM-as-judge metrics. Defaults to the
# production model (cheap, local); override with ``--judge-model`` when an
# independent judge is wanted for the paper (e.g. a stronger local model or a
# hosted one via JUDGE_BASE_URL / JUDGE_API_KEY env vars).
DEFAULT_JUDGE_MODEL = LLM_MODEL_NAME


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------
def make_client(model_name: str | None = None, temperature: float = 0.6) -> ChatOpenAI:
    """Build an OpenAI-compatible client pointing at the local LLM endpoint."""
    if not LLM_BASE_URL or not LLM_API_KEY:
        raise RuntimeError(
            "LLM_BASE_URL / LLM_API_KEY are not set. Configure AgrIA_server/.env "
            "before running the evaluation harnesses."
        )
    return ChatOpenAI(
        base_url=LLM_BASE_URL,
        api_key=LLM_API_KEY,
        model=model_name or LLM_MODEL_NAME,
        temperature=temperature,
        max_retries=2,
    )


def make_judge_client(
    model_name: str | None = None, temperature: float = 0.0
) -> ChatOpenAI:
    """Judge client for RAGAS.

    By default reuses the local endpoint and the production model. Set
    ``JUDGE_BASE_URL`` / ``JUDGE_API_KEY`` to point the judge at a different
    (independent) endpoint.
    """
    import os

    base_url = os.environ.get("JUDGE_BASE_URL") or LLM_BASE_URL
    api_key = os.environ.get("JUDGE_API_KEY") or LLM_API_KEY
    return ChatOpenAI(
        base_url=base_url,
        api_key=api_key,
        model=model_name or DEFAULT_JUDGE_MODEL,
        temperature=temperature,
        max_retries=2,
    )


def make_judge_embeddings() -> Any:
    """Embedding function for RAGAS metrics that need one (AnswerRelevancy,
    AnswerCorrectness).

    RAGAS requires a ``BaseRagasEmbeddings`` object (with async ``aembed_documents``).
    We wrap the same ONNX all-MiniLM-L6-v2 model that the production ChromaDB
    collection uses, so no external API key or heavy dependency is needed.
    """
    import asyncio

    from chromadb.utils import embedding_functions
    from ragas.embeddings.base import BaseRagasEmbeddings

    class _ChromaRagasEmbeddings(BaseRagasEmbeddings):
        """RAGAS-compatible embeddings wrapping ChromaDB's ONNX model."""

        def __init__(self) -> None:
            super().__init__()
            from ragas.run_config import RunConfig

            self.run_config = RunConfig()
            self._fn = embedding_functions.DefaultEmbeddingFunction()

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return self._fn(texts)

        def embed_query(self, text: str) -> list[float]:
            return self._fn([text])[0]

        async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, self._fn, texts)

        async def aembed_query(self, text: str) -> list[float]:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, self._fn, [text])[0]

    return _ChromaRagasEmbeddings()


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
def results_dir_for(run_tag: str) -> Path:
    """One timestamped directory per run so repeated runs never overwrite each
    other (the paper needs the raw numbers behind every table)."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    out = RESULTS_DIR / f"{run_tag}_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def save_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("llm_eval_saved", path=str(path))


def save_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    import csv

    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    logger.info("llm_eval_saved", path=str(path))


def run_metadata(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Provenance block written next to every results file."""
    meta = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "production_model": LLM_MODEL_NAME,
        "endpoint": LLM_BASE_URL,
    }
    if extra:
        meta.update(extra)
    return meta


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def extract_json_object(text: str) -> dict | None:
    """Extract the first JSON object from a model reply, tolerating code
    fences and surrounding prose (same behaviour as the production parsers in
    ``router_node`` / ``cap_slot_guard_node``)."""
    if not text:
        return None
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.split("```")[1]
        if candidate.lstrip().lower().startswith("json"):
            candidate = candidate.lstrip()[4:]
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_numbers(text: str) -> list[float]:
    """All numbers in a text, ES and EN decimal formats (``45,7`` / ``45.7``).

    Used by the report harness to pull every figure the model wrote down so it
    can be checked against the source JSON.
    """
    pattern = r"\d+(?:[.,]\d+)?"
    out: list[float] = []
    for match in re.findall(pattern, text or ""):
        try:
            out.append(float(match.replace(",", ".")))
        except ValueError:
            continue
    return out


def timed(fn):
    """Decorator returning ``(result, elapsed_seconds)``."""

    def wrapper(*args, **kwargs):
        start = time.perf_counter()
        result = fn(*args, **kwargs)
        return result, time.perf_counter() - start

    return wrapper

