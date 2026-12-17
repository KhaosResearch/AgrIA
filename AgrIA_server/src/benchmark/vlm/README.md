# VLM Benchmark Harness

Offline evaluation harness for the VLM parcel-description pipeline: cadastral
reference → SIGPAC geometry → Sentinel-2 (CUBO) download → SEN2SR
super-resolution → VLM eco-scheme report. Inputs are **fetched, not committed**:
the harness downloads its own images from the references pinned in
`constants.py`, so every user runs it against their own data and credentials.

## Pipeline inputs

| Step | Tool | Credentials |
|------|------|-------------|
| Reference → geometry | `sigpac_tools.find_from_cadastral_registry` (SIGPAC, rural refs only) | none (public lookup, `sigpac-tools` git dep in `pyproject.toml`) |
| Geometry → parcel image | `download_sen2sr_parcel_image` (Sentinel-2 CUBO + SEN2SR) | `COPERNICUS_CLIENT_ID`, `COPERNICUS_CLIENT_SECRET`, `COPERNICUS_CONFIG_NAME` in `.env` — free account at dataspace.copernicus.eu |

`.env` is gitignored: set the variables locally, never commit values.

## Paper data (committed manifest)

`constants.py` pins the paper setup:

- `CADASTRAL_REF_LIST_PAPER` — 4 rural cadastral references
- `DATES_PAPER` — 4 image dates
- `USE_PAPER_DATA` — switch: `True` reproduces the paper parcels, `False`
  samples dates via `setup_ndates`

## Run

```bash
PYTHONPATH=. .venv/bin/python -m src.benchmark.vlm.get_vlm_metrics
```

Guided walkthrough: `notebooks/vlm_benchmark_tutorial.ipynb`.

## Outputs

| Dir | Content | Persisted across runs? |
|-----|---------|------------------------|
| `sr_images/` | downloaded parcel PNGs | no — reset each run (cache) |
| `in_out/` | per-run input/output TSVs + logs | yes — timestamped, accumulates |
| `llm_formatted_out/` | formatted VLM reports | no — reset each run |
| `classif_out/` | classification JSONs | yes — accumulates |
| `prompt_list.json` | prompt-list snapshot | auto-regenerated on import |

No run artifacts are committed: `in_out/` and `classif_out/` stay local as
each machine's comparison baseline, and the caches are regenerated from the
manifest. Only this README and the few-shot `response_examples/` are
versioned.

## Caveats

- **Scene drift**: image availability depends on the Sentinel archive (the
  download searches backwards up to 15 days); the same ref+date can resolve to
  a different scene over time. Record the run date alongside the results.
- **Pipeline version**: PNG rendering changed in Dec 2026 (QoL gamma). Numbers
  are comparable within a rendering version, not across versions.