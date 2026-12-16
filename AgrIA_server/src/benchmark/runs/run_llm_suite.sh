#!/usr/bin/env bash
# AgrIA LLM benchmark suite runner: runs the 5 LLM harnesses sequentially
# against the production endpoint configured in /home/miguel/Dev/AgrIA/.env
# (Qwen4-35B-A3B via the LiteLLM proxy). Each harness writes its own
# timestamped dir under src/benchmark/llm/results/; this runner keeps logs,
# exit codes and durations under src/benchmark/runs/<UTC ts>/.
set -u
cd /home/miguel/Dev/AgrIA/AgrIA_server

RUN_TS="$(date -u +%Y-%m-%d_%H-%M-%S)Z"
RUNS_DIR="src/benchmark/runs/$RUN_TS"
mkdir -p "$RUNS_DIR"
cp "$0" "$RUNS_DIR/runner.sh" 2>/dev/null || true

PY=".venv/bin/python"
LOG="$RUNS_DIR/runner.log"
PER_HARNESS_TIMEOUT=5400  # 90 min cap per harness

log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$LOG"; }

run_harness() {
  local name="$1"; shift
  log "START $name :: $*"
  local t0; t0=$(date +%s)
  timeout "$PER_HARNESS_TIMEOUT" "$PY" -m "$@" > "$RUNS_DIR/$name.log" 2>&1
  local rc=$?
  local t1; t1=$(date +%s)
  log "END   $name rc=$rc duration=$((t1-t0))s"
  printf '%s\t%s\t%s\n' "$name" "$rc" "$((t1-t0))" >> "$RUNS_DIR/exit_codes.tsv"
}

log "LLM suite start (model: Qwen4-35B-A3B, endpoint: /home/miguel/Dev/AgrIA/.env)"
run_harness router  src.benchmark.llm.router.eval_router
run_harness slots   src.benchmark.llm.slots.eval_slot_guard
run_harness rag     src.benchmark.llm.rag.eval_rag
run_harness judge   src.benchmark.llm.rag.judge_calibration
run_harness report  src.benchmark.llm.report.eval_report
log "LLM suite DONE"