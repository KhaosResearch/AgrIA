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
    "Qwen4-35B-A3B",  # default model; ONLY chat model accessible with our key
    "Hermes-4.3-36B",  # 403 key_model_access_denied with our key
    "Qwen3.8-27B",  # 403 key_model_access_denied with our key
]

RESULTS_DIR = Path(__file__).parent / "results"

# The judge model used by RAGAS LLM-as-judge metrics. Defaults to the
# production model (cheap, local); override with ``--judge-model`` when an
# independent judge is wanted for the paper (e.g. a stronger local model or a
# hosted one via JUDGE_BASE_URL / JUDGE_API_KEY env vars). Falls back to the
# first registry model when LLM_MODEL_NAME is unset so the type stays ``str``.
#
# NOTE: the default judge shares weights with the evaluated model (self-judge)
# because LiteLLM exposes no other chat model for our key — declared limitation.
DEFAULT_JUDGE_MODEL: str = LLM_MODEL_NAME or "Qwen4-35B-A3B"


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


def make_judge_client(model_name: str | None = None, temperature: float = 0.0) -> ChatOpenAI:
    """Judge client for RAGAS.

    By default reuses the local endpoint and the production model. Set
    ``JUDGE_BASE_URL`` / ``JUDGE_API_KEY`` to point the judge at a different
    (independent) endpoint, or ``JUDGE_MODEL`` to pick a different judge model
    on the same endpoint (e.g. a non-production model from MODEL_REGISTRY so
    the judge is not the model being evaluated).
    """
    import os

    base_url = os.environ.get("JUDGE_BASE_URL") or LLM_BASE_URL
    api_key = os.environ.get("JUDGE_API_KEY") or LLM_API_KEY
    judge_model = model_name or os.environ.get("JUDGE_MODEL") or DEFAULT_JUDGE_MODEL
    return ChatOpenAI(
        base_url=base_url,
        api_key=api_key,
        model=judge_model,
        temperature=temperature,
        max_retries=2,
    )


def make_judge_embeddings() -> Any:
    """Embedding function for RAGAS metrics that need one (AnswerRelevancy,
    AnswerCorrectness).

    RAGAS requires a ``BaseRagasEmbeddings`` object (with async ``aembed_documents``).
    Default: the same ONNX all-MiniLM-L6-v2 model that the production ChromaDB
    collection uses — no external API key, but English-biased (weak on Spanish
    eval sets, which drags AnswerRelevancy down). Set ``EMBEDDINGS_MODEL``
    (e.g. ``bge-m3``) to use multilingual embeddings from the OpenAI-compatible
    endpoint instead; ``EMBEDDINGS_BASE_URL`` / ``EMBEDDINGS_API_KEY`` override
    the endpoint/key when the judge lives elsewhere.
    """
    import asyncio
    import os

    emb_model = os.environ.get("EMBEDDINGS_MODEL")
    if emb_model:
        from langchain_openai import OpenAIEmbeddings
        from ragas.embeddings.base import BaseRagasEmbeddings
        from ragas.run_config import RunConfig

        class _EndpointRagasEmbeddings(BaseRagasEmbeddings):
            """RAGAS-compatible embeddings backed by the endpoint's model."""

            def __init__(self) -> None:
                super().__init__()
                self.run_config = RunConfig()
                self._fn = OpenAIEmbeddings(
                    base_url=os.environ.get("EMBEDDINGS_BASE_URL") or LLM_BASE_URL,
                    api_key=os.environ.get("EMBEDDINGS_API_KEY") or LLM_API_KEY,
                    model=emb_model,
                )

            def embed_documents(self, texts: list[str]) -> list[list[float]]:
                return self._fn.embed_documents(texts)

            def embed_query(self, text: str) -> list[float]:
                return self._fn.embed_query(text)

            async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
                loop = asyncio.get_event_loop()
                return await loop.run_in_executor(None, self._fn.embed_documents, texts)

            async def aembed_query(self, text: str) -> list[float]:
                loop = asyncio.get_event_loop()
                return await loop.run_in_executor(None, self._fn.embed_query, text)

        return _EndpointRagasEmbeddings()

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


def _parse_number(token: str) -> float | None:
    """Parse one numeric token in any of the decimal/thousands conventions.

    Handles the Spanish thousands separator (``5.668,94`` -> ``5668.94``), the
    plain decimal comma (``45,7``), the plain decimal point (``45.7``) and bare
    integers. Returns ``None`` when the token is not a usable number.

    The ambiguous cases (a lone ``.`` or ``,`` that could be a thousands or a
    decimal separator) are disambiguated by the *fraction length*: real
    Spanish monetary figures use at most two decimal places, so a dot followed
    by 3+ digits is read as thousands (``5.668`` -> ``5668``) while a short
    fraction is a decimal (``7.0703`` -> ``7.0703``).
    """
    token = token.strip()
    if not token:
        return None
    has_dot, has_comma = "." in token, "," in token
    if has_dot and has_comma:
        # Both separators present: the one that appears last is the decimal
        # separator (ES ``5.668,94`` and EN ``5,668.94`` both work).
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif has_comma:
        # A comma is the decimal separator (``45,7``) unless it groups digits
        # in 3s with no short fraction (``1,234``), which is an integer.
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", token):
            token = token.replace(",", "")
        else:
            token = token.replace(",", ".")
    elif has_dot:
        # A lone dot: thousands when it groups 3s and the remainder (if any)
        # is a short fraction (``5.668`` -> 5668, ``1.234.567,89`` handled
        # above); otherwise a decimal point (``7.0703`` -> 7.0703).
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:\.\d{1,2})?", token):
            token = token.replace(".", "")
    try:
        return float(token)
    except ValueError:
        return None


# Matches a number in any of the decimal/thousands conventions. The thousands
# alternatives use a negative lookahead so the grouping is only read as
# thousands when it is followed by the end of the number or a short (<=2 digit)
# decimal fraction — this keeps a long plain decimal such as ``7.0703`` from
# being misread as ``7.070`` + ``3``. The plain decimal form is the fallback.
# Alternatives are ordered so the thousands forms win.
_NUMBER_PATTERN = re.compile(
    r"\d{1,3}(?:\.\d{3})+(?=[,\D]|$)(?:,\d{1,2})?"  # ES: 5.668,94 / 5.668 (not 7.0703)
    r"|\d{1,3}(?:,\d{3})+(?=[.\D]|$)(?:\.\d{1,2})?"  # EN: 5,668.94 / 5,668
    r"|\d+(?:[.,]\d+)?"  # plain: 45,7 / 45.7 / 45 / 7.0703
)


def extract_numbers(text: str) -> list[float]:
    """All numbers in a text, ES and EN decimal/thousands formats.

    Understands the Spanish thousands separator (``5.668,94`` -> ``5668.94``)
    as well as the plain decimal comma / point (``45,7`` / ``45.7``). Used by
    the report harness to pull every figure the model wrote down so it can be
    checked against the source JSON.
    """
    out: list[float] = []
    for match in _NUMBER_PATTERN.findall(text or ""):
        value = _parse_number(match)
        if value is not None:
            out.append(value)
    return out


def timed(fn):
    """Decorator returning ``(result, elapsed_seconds)``."""

    def wrapper(*args, **kwargs):
        start = time.perf_counter()
        result = fn(*args, **kwargs)
        return result, time.perf_counter() - start

    return wrapper


# ---------------------------------------------------------------------------
# Cost accounting
# ---------------------------------------------------------------------------
# Reference prices in USD per 1M tokens (input, output). The models in
# ``MODEL_REGISTRY`` are self-hosted (Ollama), so their *actual* cash cost is
# zero; these figures are an API-equivalent reference so the cost numbers are
# comparable to published cascade/routing work (e.g. FrugalGPT) and the paper
# can state "X $ per 1k turns" in familiar terms. Edit to match the
# hardware/electricity cost you actually attribute to the endpoint.
PRICING: dict[str, dict[str, float]] = {
    "Qwen4-35B-A3B": {"input": 0.50, "output": 1.50},
    "Hermes-4.3-36B": {"input": 0.50, "output": 1.50},
    "Qwen3.8-27B": {"input": 0.50, "output": 1.50},
}
# Fallback price for models not listed above.
DEFAULT_PRICING = {"input": 0.50, "output": 1.50}


def usage_tokens(usage: dict | None) -> dict[str, int]:
    """Normalise a LangChain ``usage_metadata`` dict to prompt/completion/total.

    Returns zeros when there is no usage (fast-paths make no LLM call).
    """
    if not usage:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    total = int(usage.get("total_tokens", 0) or 0) or (prompt + completion)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def cost_for_usage(usage: dict | None, model_name: str) -> float:
    """USD cost of one LLM call given its ``usage_metadata`` and the model.

    Returns 0.0 when there is no usage (fast-path). Uses the API-equivalent
    reference price in ``PRICING`` (see the note above that block).
    """
    if not usage:
        return 0.0
    price = PRICING.get(model_name, DEFAULT_PRICING)
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    return (prompt / 1_000_000) * price["input"] + (completion / 1_000_000) * price["output"]


def percentile(values: list[float], p: float) -> float:
    """Linear-interpolated percentile (0-100) without numpy/sklearn."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (p / 100.0) * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)
