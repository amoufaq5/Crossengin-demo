#!/usr/bin/env bash
# S1 learning-rule study on a CUDA GPU (Linux, WSL, RunPod). Idempotent and resumable:
# rerun the same command after an interruption and it continues where it stopped.
#
#   bash unified/scripts/run_s1_gpu.sh                 # the registered study (needs FREEZE.md, clean git)
#   UCM_MODE=dev bash unified/scripts/run_s1_gpu.sh    # dev/smoke check of the GPU pipeline (smoke preset,
#                                                      # small data, dev seeds 900-902; not study)
#   UCM_MODE=setup bash unified/scripts/run_s1_gpu.sh  # steps 1-4 only (venv, torch, tests, full data
#                                                      # + optional dev data); used by runpod_s1.sh setup
#
# Steps: venv -> torch (CUDA wheel) + numpy pyarrow pyyaml pytest -> test suite -> data
# (python -m ucm.data.prepare; full set for the study, --small for dev) -> python -m ucm.experiments_s1
# (fp16 autocast, never bf16) -> prints where the results are.
#
# Settings (environment variables, all optional):
#   UCM_MODE         study | dev | setup                       (default study)
#   UCM_PYTHON       Python 3.11+ used to create the venv      (default python3)
#   UCM_VENV         venv directory, outside the repository so the git tree stays clean
#                                                              (default $HOME/.venvs/ucm-s1)
#   UCM_CUDA_TAG     PyTorch wheel index tag, e.g. cu118, cu121, cu124, cu126, cu128 (default cu126)
#   UCM_TORCH_INDEX  full wheel index URL                      (default https://download.pytorch.org/whl/$UCM_CUDA_TAG)
#   UCM_TORCH_SPEC   pip requirement for torch, e.g. "torch==2.5.1" (default torch)
#   UCM_DATA         prepared data directory                   (default data_cache/s1, dev: data_cache/dev,
#                                                               both under unified/)
# A relative UCM_VENV or UCM_DATA is taken relative to the directory you run the script from.
# The venv remembers the wheel index and torch spec it was set up with (.ucm-s1-torch-index); when
# UCM_CUDA_TAG / UCM_TORCH_INDEX / UCM_TORCH_SPEC change, torch is reinstalled from the new index.
#   UCM_DEV_DATA     setup mode: also prepare the small dev data set here (default: not prepared)
#   UCM_DATA_CACHE   download/SPARQL cache shared by both data sets (python -m ucm.data.prepare --cache-dir)
#   UCM_TAG          results tag                               (default study1, dev: gpu)
#   UCM_SKIP_TESTS   1 skips the test suite                    (default 0)
#   UCM_STOP_AFTER_VENV  1 stops after the venv and packages (local_s1.sh setup checks the GPU then)
# No secrets are read or written. Downloads use the tools' own default clients.
set -eu

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIFIED="$(cd "$HERE/.." && pwd)"
MODE="${UCM_MODE:-study}"
PYTHON="${UCM_PYTHON:-python3}"
VENV="${UCM_VENV:-$HOME/.venvs/ucm-s1}"
CUDA_TAG="${UCM_CUDA_TAG:-cu126}"
TORCH_INDEX="${UCM_TORCH_INDEX:-https://download.pytorch.org/whl/$CUDA_TAG}"
TORCH_SPEC="${UCM_TORCH_SPEC:-torch}"
SKIP_TESTS="${UCM_SKIP_TESTS:-0}"
case "$MODE" in
  study) DATA="${UCM_DATA:-data_cache/s1}"; TAG="${UCM_TAG:-study1}"; OUT="experiments/s1/results/$TAG" ;;
  dev)   DATA="${UCM_DATA:-data_cache/dev}"; TAG="${UCM_TAG:-gpu}"; OUT="runs/dev-s1-$TAG" ;;
  setup) DATA="${UCM_DATA:-data_cache/s1}"; TAG="${UCM_TAG:-study1}"; OUT="" ;;
  *) echo "UCM_MODE must be study, dev or setup, got '$MODE'" >&2; exit 2 ;;
esac

say() { printf '[run_s1_gpu %s] %s\n' "$MODE" "$*"; }
# relative paths given by the caller are relative to the caller's directory, not to unified/
abspath() { case "$1" in /*) printf '%s\n' "$1" ;; *) printf '%s/%s\n' "$PWD" "$1" ;; esac; }
VENV="$(abspath "$VENV")"
if [ -n "${UCM_DATA:-}" ]; then DATA="$(abspath "$UCM_DATA")"; fi
DEV_DATA="${UCM_DEV_DATA:-}"
if [ -n "$DEV_DATA" ]; then DEV_DATA="$(abspath "$DEV_DATA")"; fi
CACHE_ARGS=()
if [ -n "${UCM_DATA_CACHE:-}" ]; then CACHE_ARGS=(--cache-dir "$(abspath "$UCM_DATA_CACHE")"); fi
cd "$UNIFIED"

# 1. virtual environment (created once; a venv without a working pip, e.g. after a failed or
#    interrupted `python -m venv`, is recreated)
PY="$VENV/bin/python"
if ! "$PY" -m pip --version >/dev/null 2>&1; then
  "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || { echo "Python 3.11 or newer is needed; '$PYTHON' is $("$PYTHON" -V 2>&1 || echo missing). Set UCM_PYTHON to a" \
              "Python 3.11+ binary (e.g. UCM_PYTHON=python3.12), or on RunPod pick a template whose image has" \
              "Python 3.11+ (experiments/s1/RUNPOD.md)" >&2; exit 2; }
  if [ -e "$VENV" ] && [ ! -f "$VENV/pyvenv.cfg" ] && [ -n "$(ls -A "$VENV" 2>/dev/null)" ]; then
    echo "$VENV exists and is not a venv; set UCM_VENV to a new directory" >&2; exit 2
  fi
  say "creating venv $VENV"
  if ! "$PYTHON" -m venv --clear "$VENV"; then
    echo "creating the venv failed. On Debian/Ubuntu install the venv module first, e.g." >&2
    echo "  sudo apt install python3-venv     (Ubuntu 24.04: python3.12-venv; or python3.11-venv)" >&2
    echo "then rerun this script (it recreates the venv)." >&2
    exit 2
  fi
  "$PY" -m pip --version >/dev/null 2>&1 || { echo "the new venv $VENV has no pip; install python3-venv and rerun" >&2; exit 2; }
fi

# 2. packages (pip retries a dropped download and keeps finished wheels in its cache, so a rerun after an
#    internet drop goes on from there). The venv is pinned to one wheel index and torch spec (written to PIN after a
#    successful install); a different one reinstalls torch from the new index (--force-reinstall,
#    since pip otherwise keeps an installed torch build whatever the index), then its dependencies.
PIN="$VENV/.ucm-s1-torch-index"
WANT="$TORCH_INDEX $TORCH_SPEC"
HAVE="$(cat "$PIN" 2>/dev/null || true)"
if [ "$HAVE" != "$WANT" ]; then
  if [ -n "$HAVE" ]; then say "venv was set up with '$HAVE'; reinstalling torch for '$WANT'"; fi
  say "installing $TORCH_SPEC from $TORCH_INDEX, then numpy pyarrow pyyaml pytest"
  rm -f "$PIN"
  "$PY" -m pip install --retries 10 --timeout 60 --upgrade pip
  "$PY" -m pip install --retries 10 --timeout 60 --force-reinstall --no-deps --index-url "$TORCH_INDEX" "$TORCH_SPEC"
  "$PY" -m pip install --retries 10 --timeout 60 --index-url "$TORCH_INDEX" "$TORCH_SPEC"
  "$PY" -m pip install --retries 10 --timeout 60 numpy pyarrow pyyaml pytest
  printf '%s\n' "$WANT" > "$PIN"
else
  say "packages already installed in $VENV ($WANT)"
fi
if [ "${UCM_STOP_AFTER_VENV:-0}" = "1" ]; then
  # local_s1.sh setup checks this PyTorch build on the GPU before the tests and the downloads
  say "venv ready: $VENV ($WANT)"
  exit 0
fi
"$PY" - "$VENV" <<'PYEOF'
import sys, torch
if not torch.cuda.is_available():
    print("CUDA is not available to torch %s (built for CUDA %s). Check the NVIDIA driver (nvidia-smi shows the "
          "highest CUDA version it supports) and rerun with a wheel tag it supports, e.g. UCM_CUDA_TAG=cu118: the "
          "script then reinstalls torch from that index. If that does not help, delete %s and rerun."
          % (torch.__version__, torch.version.cuda, sys.argv[1]), file=sys.stderr)
    sys.exit(3)
cap = torch.cuda.get_device_capability(0)
print("[run_s1_gpu] torch %s, CUDA %s, GPU %s (compute %d.%d); precision fp16 autocast (bf16 never used)"
      % (torch.__version__, torch.version.cuda, torch.cuda.get_device_name(0), cap[0], cap[1]))
PYEOF

# 3. test suite (CPU, a few minutes)
if [ "$SKIP_TESTS" != "1" ]; then
  say "running the test suite"
  "$PY" -m pytest -q tests
fi

# 4. data (cached: a finished data directory is reused)
if [ -f "$DATA/manifest.json" ]; then
  say "data already prepared in $DATA"
else
  if [ "$MODE" = "dev" ]; then
    say "preparing the small dev data set in $DATA"
    "$PY" -m ucm.data.prepare --out "$DATA" --small ${CACHE_ARGS[@]+"${CACHE_ARGS[@]}"}
  else
    say "preparing the full Stage 1 data set in $DATA (downloads once, then cached)"
    "$PY" -m ucm.data.prepare --out "$DATA" ${CACHE_ARGS[@]+"${CACHE_ARGS[@]}"}
  fi
fi
if [ "$MODE" = "setup" ] && [ -n "$DEV_DATA" ]; then
  if [ -f "$DEV_DATA/manifest.json" ]; then
    say "dev data already prepared in $DEV_DATA"
  else
    say "preparing the small dev data set in $DEV_DATA (tuning, PREREG section 9)"
    "$PY" -m ucm.data.prepare --out "$DEV_DATA" --small ${CACHE_ARGS[@]+"${CACHE_ARGS[@]}"}
  fi
fi
"$PY" - "$DATA" "$MODE" <<'PYEOF'
import json, sys
man = json.load(open(sys.argv[1] + "/manifest.json"))
small = bool(man.get("small"))
leak = (man.get("steps") or {}).get("leakage_ok", man.get("leakage_ok"))
print("[run_s1_gpu] data: small=%s leakage_ok=%s" % (small, leak))
if sys.argv[2] in ("study", "setup") and small:
    sys.exit("the study needs the full data set (small: false); remove %s or set UCM_DATA" % sys.argv[1])
if sys.argv[2] == "setup" and leak is not True:
    sys.exit("the study needs leakage_ok: true in %s/manifest.json (PREREG section 4)" % sys.argv[1])
PYEOF

if [ "$MODE" = "setup" ]; then
  say "setup done: venv $VENV, data $DATA${DEV_DATA:+, dev data $DEV_DATA}"
  exit 0
fi

# 5. the comparison (resumable: finished arm/seed pairs are skipped)
if [ "$MODE" = "study" ]; then
  if [ ! -f experiments/s1/FREEZE.md ]; then
    say "experiments/s1/FREEZE.md is missing: tune on dev seeds, commit FREEZE.md (PREREG.md section 9), then rerun"
    exit 4
  fi
  ARGS=(--config s1 --study --data "$DATA" --out "$OUT" --arms A,B,C,D --seeds 101,102,103 --device cuda --amp)
else
  ARGS=(--config smoke --data "$DATA" --out "$OUT" --arms A,B,C,D --seeds 900,901,902 --device cuda --amp)
fi
say "python -m ucm.experiments_s1 ${ARGS[*]}"
set +e
"$PY" -m ucm.experiments_s1 "${ARGS[@]}"
RC=$?
set -e
case "$RC" in
  0)   say "done. Results: $UNIFIED/$OUT (results.tsv, stats.tsv, gates.tsv, compute.tsv, decision.json, manifest.json)" ;;
  130) say "interrupted; rerun the same command to resume. Partial results: $UNIFIED/$OUT" ;;
  *)   say "the harness stopped with exit code $RC (see the message above). Output so far: $UNIFIED/$OUT" ;;
esac
exit "$RC"
