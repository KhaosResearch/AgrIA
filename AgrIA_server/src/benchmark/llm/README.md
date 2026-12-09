# LLM Benchmark Harness

Offline evaluation harnesses for the LLM components of the AgrIA agent. Each
harness runs the **production** code path (real router / RAG chain / slot guard /
report node, backed by the local LLM models) against a curated dataset and
writes timestamped, reproducible results under `results/`. The goal is the
scientific paper: every number is traceable to a dataset + a model + a run.

## Components

| Component | Harness | Dataset | Headline metrics |
|-----------|---------|---------|------------------|
| Router | `router/eval_router.py` | `router_eval_set.json`¹ | accuracy, macro-F1, confusion matrix, clarify/fallback rate, latency, **cost/tokens**, **threshold curve**, **calibration** |
| RAG | `rag/eval_rag.py` | `rag/rag_eval_set.jsonl` | RAGAS faithfulness, contextual precision/recall |
| Judge | `rag/judge_calibration.py` | `rag/judge_gold_set.jsonl` | **Cohen's κ**, 2×2 confusion matrix |
| Slot guard | `slots/eval_slot_guard.py` | `slots/slot_eval_set.json` | per-slot F1 |
| Report | `report/eval_report.py` | `report_eval_set.json` + assets | numeric faithfulness |

¹ `router/eval_router.py` falls back to `test/agent/router_eval_set.json` if the
local copy is absent.

Shared plumbing lives in `common.py`: the `MODEL_REGISTRY`, the LLM/judge
clients, result saving, and cost accounting (`PRICING`, `cost_for_usage`,
`percentile`).

## How much of the data is real?

> **Read this before citing any number.** Most of the evaluation datasets are
> **synthetic or generated programmatically**, not hand-curated by real
> farmers. Concretely:
>
> | Layer | Dataset | Real or synthetic? |
> |-------|---------|--------------------|
> | **Slots** | 100 cases | **100% synthetic** — generated from the `CAP_SLOTS.json` schema (deterministic ground truth via the production `normalise_slots`). No real farmer phrasings yet. |
> | **Router** | 34 cases | **Mixed** — CI seed cases + synthetic phrasings. The `clarify` class has 8 (still small). |
> | **RAG** | 30 questions over a 3-document corpus | **Corpus is 100% real** (3 regulatory documents, each with `.md` + `.pdf`); the questions are curated. |
> | **Report** | 24 parcels + 1 example | **Generated programmatically** from real SIGPAC data (not hand-curated). |
>
> The metrics therefore measure model capability over *synthetic
> distributions*, not real farmer traffic. A hand-curated set (or an LLM
> answering as a user, see TODO) is needed before the numbers are treated as
> representative of production traffic.

### RAG: Markdown over PDF

When a document exists as both `.md` and `.pdf` (same stem), the knowledge
base ingests **only the Markdown** version. The MD is a clean, flowing-text
conversion; PDF text extraction breaks lines at the visual layout and
fragments sentences across chunks, and ingesting both would duplicate the
content in the vector store and waste top-k retrieval slots on near-identical
chunks. See `get_or_create_knowledge_base` in `src/utils/rag_utils.py`.

### Report: numeric faithfulness & Spanish number formats

`numeric_precision` checks that every number the report cites exists in the
source JSON. The number extractor (`extract_numbers` in `common.py`)
understands the **Spanish thousands separator** (`5.668,94` → `5668.94`) as
well as the plain decimal comma / point (`45,7` / `45.7`). Without this, a
correct total written in Spanish format was split into two spurious figures
and counted as unfaithful, artificially depressing the metric.

## Run (from `AgrIA_server`)

### 1. Configure the LLM endpoint

The harness talks to any **OpenAI-compatible** endpoint via environment
variables (loaded from `.env` by `python-dotenv`). You do **not** need LLM
specifically — any local inference server that exposes `/v1/chat/completions`
works (vLLM, llama.cpp server, TGI, LM Studio, LLM, etc.).

Create or edit `AgrIA_server/.env`:

```bash
# Point to your local LLM endpoint (OpenAI-compatible)
LLM_BASE_URL=http://localhost:11434/v1        # LLM default
# LLM_BASE_URL=http://localhost:8000/v1       # vLLM example
# LLM_BASE_URL=http://localhost:8080/v1       # llama.cpp server example

LLM_API_KEY=my-secret-api-key                  # LLM ignores this; vLLM may need "EMPTY"
LLM_MODEL_NAME=Qwen4-35B-A3B                 # Default model for the agent

# Optional: point the judge at a different (stronger) model
JUDGE_BASE_URL=http://localhost:11434/v1
JUDGE_API_KEY=my-secret-api-key
# JUDGE_MODEL_NAME=Qwen4-35B-A3B             # Override judge model (else uses LLM_MODEL_NAME)
```

**Key points:**
- `LLM_BASE_URL` must be the **base URL** (including `/v1` for OpenAI-compatible endpoints).
- `LLM_MODEL_NAME` is the model the **agent** uses by default. For the judge harness, pass `--model <name>` to override.
- The model name you pass with `--model` (or that `LLM_MODEL_NAME` resolves to) **must be a model your endpoint serves**. Check with `curl $LLM_BASE_URL/models`.
- For token/cost accounting, your endpoint should return `usage` in the response (like OpenAI). If it doesn't, the harness runs but records 0 tokens/cost.

### 2. Run the harnesses

```bash
# Router: evaluate one model (default: LLM_MODEL_NAME)
uv run python -m src.benchmark.llm.router.eval_router

# Router: evaluate all models in MODEL_REGISTRY (for the paper's comparison table)
uv run python -m src.benchmark.llm.router.eval_router --all-models

# RAG: RAGAS faithfulness / contextual precision / recall
uv run python -m src.benchmark.llm.rag.eval_rag

# Judge calibration: Cohen's κ against the gold set
#   --silver MODEL: use MODEL as the "gold" rater (for pre-human-label validation)
uv run python -m src.benchmark.llm.rag.judge_calibration --silver Qwen4-35B-A3B

# Slot guard: per-slot F1 on CAP form fields
uv run python -m src.benchmark.llm.slots.eval_slot_guard

# Report: numeric faithfulness (every number in the report must exist in the source JSON)
uv run python -m src.benchmark.llm.report.eval_report
```

### 3. Results

Each run writes to a timestamped directory under `src/benchmark/llm/results/`:

```
results/
  router_2026-03-12_14-30-00/
    metrics.json          # headline metrics (accuracy, F1, cost, latency, etc.)
    per_case.csv          # per-case details (route, confidence, tokens, cost)
    threshold_curve.json  # accuracy/coverage/reject-rate as threshold is swept
    calibration.json      # empirical accuracy per confidence bin
  rag_2026-03-12_14-35-00/
    metrics.json          # RAGAS faithfulness, contextual precision/recall
    per_case.csv
  judge_2026-03-12_14-40-00/
    metrics.json          # Cohen's κ, confusion matrix
    per_case.csv          # gold vs. judge labels, with `indication` provenance
  ...
```

### 4. Notebook tutorial

`notebooks/agent_benchmark_tutorial.ipynb` walks through the full pipeline with
mock data (no LLM calls needed) and shows how to:
- Load the results from a real run.
- Plot the threshold curve and calibration diagram.
- Display the judge's confusion matrix and κ.
- Summarize cost/tokens per model.

Open it in Jupyter and run the cells to see the expected output format.

### 5. Generating report evaluation cases

The report harness (`eval_report.py`) loads cases from two sources:
1. **Automatic**: Files matching `assets/LLM_assets/prompts/examples/*_example_*.json`.
2. **Manual**: A curated set in `src/benchmark/llm/report/report_eval_set.json`.

To generate cases from real SIGPAC data, the following script was used:

```bash
# Generate cases from a list of cadastral references
uv run python scripts/generate_report_cases.py \
    --references 14048A001001990000RM 26002A001000010000EQ 26002A001000010001EQ 41004A033000290000IG 46113A023000420000RL 06900A766000030000WA 45054A067000090000QA 43157A024000010000KE 34039A005000020000YQ 27020A319000010000QL 43022A037000430000JO 50074A045000370000KA 50074A014000730000KS 25015A501101860000RF 25142A002000430000BP 22121A007001610000UD 22145A011000110000PI 22061A018000530000GG 26002A004009350000EI 41079A057000020000JR 41012A018000030000TX 23086A02500051FA 23060A065002370000EX 29055A040000040000HL 41062A012001000000UQ 41062A012000960000UB \
    --output src/benchmark/llm/report/report_eval_set.json
```

The script:
1. Fetches parcel metadata and geometry from SIGPAC for each reference.
2. Extracts land use data (crop types, areas, irrigation/slope coefficients).
3. Calculates eligible eco-schemes and estimated payments using the project's
   existing services (`ecoscheme_payments`).
4. Saves the cases in the format expected by `eval_report.py`.

**Note**: The cases are generated programmatically from real SIGPAC data, so
they are "synthetic" in the sense that they are not hand-curated, but they are
based on real parcel data. For a scientific publication, you may want to
hand-curate a subset of cases to ensure they cover the full range of
complexity (different crop types, eco-schemes, regions, etc.).

**Requirements**:
- SIGPAC API access (configured in `.env`).
- The eco-scheme rules file (default: `assets/LLM_assets/prompts/examples/in_template.json`).

## Metrics & justification

### Router — `eval_router`
| Metric | Definition | Why |
|--------|-----------|-----|
| accuracy / macro-F1 | share correct / class-balanced F1 | headline routing quality; macro-F1 resists the class imbalance of real farmer traffic |
| confusion matrix | expected×actual counts | which intents get mixed up — the table reviewers ask for |
| clarify rate | share routed to `clarify` (confidence < 0.55) | how conservative the reject threshold is |
| fallback rate | share hitting `llm_error` | robustness of the LLM call |
| latency p50/p95 | per-turn wall time | responsiveness |
| **cost / tokens per turn** | prompt+completion tokens, USD (API-equivalent price) | the hard resource constraint; comparable to cascade/routing work (FrugalGPT) |
| **threshold curve** | accuracy / coverage / reject-rate as the confidence threshold is swept | the reliability-cost frontier of the reject option: how much accuracy you buy per extra clarification |
| **calibration** | empirical accuracy per confidence bin | does the classifier's stated confidence match how often it is right? (the threshold curve is only meaningful if it does) |

**Why cost + threshold curve + calibration together:** routing is a *cost*
decision, not just an accuracy one. FrugalGPT and the cascade literature frame
routers as cost/reliability optimizers; the threshold curve makes that trade-off
explicit instead of hiding it in a single accuracy number, and the calibration
diagram shows whether the confidence the curve is built on is trustworthy
(selective-prediction framing, cf. SHAKTI). Tokens are the hard metric; USD is
an API-equivalent reference — the models are self-hosted, so real cash cost is
~0 (see the `PRICING` note in `common.py`).

### RAG — `eval_rag` (RAGAS)
| Metric | Definition | Why |
|--------|-----------|-----|
| faithfulness | answer supported by retrieved context | the core RAG failure mode (hallucination) |
| contextual precision | relevant chunks ranked above irrelevant ones | retrieval quality |
| contextual recall | reference answer covered by retrieved context | retrieval completeness |

### Judge calibration — `judge_calibration`
| Metric | Definition | Why |
|--------|-----------|-----|
| Cohen's κ | chance-corrected agreement between the binary faithfulness judge and human gold | RAGAS is LLM-as-judge; before citing faithfulness we must show the judge agrees with humans (κ ≥ 0.6 is the usual bar) |
| confusion matrix | gold×judge 2×2 | where the judge errs (false faithfulness vs. over-strict) |

The judge is a *binary* faithfulness judge (does the answer only state what the
context supports?). Binary is what makes κ interpretable as a chance-corrected
agreement coefficient for two raters. `--silver MODEL` uses a reference model as
the gold rater so the pipeline can be validated before human labels exist.

The gold set is built by *inducing* answers: each row carries an `indication`
(the prompt hint given to AgrIA to produce a faithful or an unfaithful answer).
That field is provenance — the judge never sees it, so it cannot bias κ — and it
is written to `per_case.csv` so disagreements are traceable to their hint.

### Slot guard — `eval_slot_guard`
Per-slot F1 on the CAP form fields (the slot-guard node that extracts structured
data from farmer messages).

### Report — `eval_report`
**Numeric faithfulness**: every number in the generated Markdown report must
exist in the source JSON (no hallucinated hectares, rates or totals).

## TODO / data needs

- [ ] **Real farmer phrasings (all layers).** Most datasets are synthetic
      (see "How much of the data is real?"). The highest-value next step is a
      hand-curated set per layer. For **Slots** specifically, a cheap way to
      bootstrap realistic phrasings is to have one of the local models answer
      *as a farmer* (paraphrases, corrections, typos, mixed languages) given
      the pending slot, then human-check the output — turning the synthetic
      generator into a semi-real one.
- [ ] **Re-ingest the RAG knowledge base.** The Markdown-over-PDF change in
      `rag_utils.py` only takes effect on a fresh ingestion. Run with
      `reset_database=True` (or delete the ChromaDB collection) so the PDF
      twins are dropped and the `.md` versions are the only chunks.
- [ ] **Re-run the Report benchmark** to confirm `numeric_precision` rises now
      that the Spanish thousands separator is parsed correctly (the previous
      ~0.40 was a lower bound inflated by the regex bug).
- [ ] **Run the full 30-question RAG set** (the last run only scored 10).
- [ ] **Report latency (~55 s p50)** is not viable for interactive use:
      consider a smaller/faster model for report generation, streaming, or a
      slimmer source JSON.
- [ ] **Sharpen the gold set for κ** — `judge_gold_set.jsonl` now has **39 rows**
      (18 correct / 21 incorrect). The original 36 rows skew *blatant* (wrong
      number/date, or hallucination when the context says "no menciona"), which
      inflates κ. **Three subtle cases have been added** (`s001`–`s003`) as
      templates for the patterns that should make κ more discriminating:
      - `s001` — **near-miss value**: context says 28,45 €/ha, answer says 28,50 €/ha.
      - `s002` — **dropped caveat**: context has an exception for the previous campaign, answer drops it and adds "siempre".
      - `s003` — **unsupported plausible claim**: context says "acumulables", answer adds "multiplica por dos el importe" (not in context).
      
      Add ~10–15 more subtle cases following these patterns, de-duplicate the
      h/g overlaps (h008≈g015 fertilizantes, h010≈g014 regadío), and re-check
      the borderline labels (h006, g010) with a second human.
- [ ] **Real cost model** — replace the API-equivalent `PRICING` with the
      hardware/electricity cost you actually attribute to the LLM endpoint,
      or report tokens only.
- [ ] **Cross-model comparison** — run `--all-models` for router + RAG and add a
      model-vs-model table (which model is the best cheap router?).
- [ ] **Larger router set** — `router_eval_set.json` is small; expand with real
      farmer phrasings per intent (esp. the rare classes) to stabilize F1.
- [ ] **User study** — the metrics above are system-level; the paper also needs
      a small farmer study (task success, trust, time-on-task) for the HITL
      claims (Pezego-HITL framing).
- [ ] **Statistical significance** — with small sets, add bootstrap CIs on
      accuracy/F1/κ so differences between models are not noise.
