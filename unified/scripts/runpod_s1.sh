#!/usr/bin/env bash
# S1 learning-rule study on RunPod (PREREG.md Amendment 1; step-by-step guide: experiments/s1/RUNPOD.md).
#
#   bash runpod_s1.sh <phase> [options]
#
# Phases, in order (each is idempotent and resumable; rerun the same command after an interruption):
#   setup         check Python (3.11+), the NVIDIA driver (CUDA 12.8+) and the free disk space, clone or update
#                 the repository at --ref (no credential: the repository is public), one venv with the cu128
#                 PyTorch build (every GPU), packages, unit tests, the full study data and the small dev data
#   probe         timing probe on this GPU (dev data; seconds per step and peak memory only; timing probe, not
#                 study), a plan with this pod's probe only, then push-probe when GITHUB_TOKEN is set
#   push-probe    push this pod's probe.json and ledger to branch s1-probes-<tag>
#   plan          the budget plan over every probe: this pod's, those on branch s1-probes-<tag> (their pods'
#                 ledgers are imported once) and any --probe given; needs one --price per probed GPU type
#   tune          the tuning queue (dev/smoke, not study) on the dev data, then the final budget plan on this GPU
#                 and a draft freeze-json block
#   push-tune     push the tuning summary, probes, plans and ledger to branch s1-tune-<tag>
#   study         the registered study (FREEZE.md checks, budget pause rule, automatic K1 at step 1,500 of
#                 A101; resumable; run it inside tmux). With GITHUB_TOKEN set, the small results (no
#                 checkpoints) are pushed after every evaluated run; a push error only prints a warning
#   push-results  push the study results (no checkpoints) to branch s1-results-<tag>
#   status        spend so far, projection, progress
#
# Options:
#   --usd-per-hour X   this pod's price as the RunPod deploy page shows it (or UCM_USD_PER_HOUR)
#   --ref REF          setup: branch, tag or commit to check out (remembered on the volume)
#   --tag TAG          results / branch tag (default study1, or UCM_TAG)
#   --price NAME=USD   plan: price of a probed GPU type; NAME occurs in its name ("A40=<USD>"); one per type
#   --probe PATH       plan: an extra probe.json or a directory of them
#   --budget-usd Y     study, status: the owner raised the budget after a pause (default: the registered 60)
#   --accept-overrun   study: the owner accepts the projected overrun after a pause
#   --dry-run          print the commands instead of running them
#
# Environment: UCM_WORKSPACE (default /workspace), UCM_REPO_URL (default the GitHub repository),
# UCM_PYTHON (Python 3.11+ for the venv, default python3), UCM_CUDA_TAG (default cu128), GITHUB_TOKEN
# (RunPod secret; used only to push), UCM_PUSH_REMOTE (push target, default UCM_REPO_URL; must be
# https://github.com/...), UCM_HEARTBEAT_S (ledger heartbeat, default 300), UCM_SKIP_TESTS=1 (setup without
# the test suite), UCM_DISK_NEED_GB (disk the whole plan needs on /workspace, default 40; RUNPOD.md).
#
# Everything lives under $UCM_WORKSPACE/s1: Crossengin-demo, venv-cu128, data_cache/{s1,dev,cache}, probes,
# probes-fetched, tune, plan*.json, plan-final.json, ledger.jsonl, state. $UCM_WORKSPACE is either the pod's
# volume disk (Community Cloud; it persists while the pod is stopped, not after the pod is terminated) or a
# network volume (Secure Cloud). The token is read from the environment by a git credential helper given on
# the git command line as text that names the variable; it answers only https requests to github.com, inherited
# helpers are switched off, and the token is never written to .git/config, a file, a log or a command line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="${UCM_WORKSPACE:-/workspace}"
ROOT="$WS/s1"
REPO="$ROOT/Crossengin-demo"
UNIFIED="$REPO/unified"
STATE="$ROOT/state"
LEDGER="$ROOT/ledger.jsonl"
PROBES="$ROOT/probes"
FETCHED="$ROOT/probes-fetched"
TUNE="$ROOT/tune"
PLAN="$ROOT/plan.json"
PLAN_FINAL="$ROOT/plan-final.json"
DATA="$ROOT/data_cache/s1"
DEV_DATA="$ROOT/data_cache/dev"
DATA_CACHE="$ROOT/data_cache/cache"
REPO_URL="${UCM_REPO_URL:-https://github.com/amoufaq5/Crossengin-demo.git}"
HEARTBEAT_S="${UCM_HEARTBEAT_S:-300}"
PREREG_DEV_SHA="ec2983bda86268a72d6855a614c8a61602be80af5e01665815a01a11fc77b775"
# Disk the whole plan needs under $ROOT (RUNPOD.md section 2: about 32 GB estimated, plus a margin)
DISK_NEED_GB="${UCM_DISK_NEED_GB:-40}"

DRY_RUN=0
REF=""
TAG="${UCM_TAG:-study1}"
USD="${UCM_USD_PER_HOUR:-}"
BUDGET=""
ACCEPT=0
PRICES=()
PROBE_ARGS=()

say() { printf '[runpod_s1 %s] %s\n' "${PHASE:-}" "$*"; }
warn() { printf '[runpod_s1 %s] WARNING: %s\n' "${PHASE:-}" "$*" >&2; }
die() { printf '[runpod_s1 %s] error: %s\n' "${PHASE:-}" "$*" >&2; exit 2; }

# run CMD...: run it, or print it with --dry-run
run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '+'; printf ' %q' "$@"; printf '\n'
    return 0
  fi
  "$@"
}

# The credential helper: git runs it through sh, which expands $GITHUB_TOKEN from the environment at that
# moment. The text below holds the variable's name, not its value, so neither the command line nor any
# file ever holds the token. It answers only a "get" for protocol https and host github.com (read from the
# request git writes on its stdin) and prints nothing otherwise.
# shellcheck disable=SC2016
CRED_HELPER='!f() { test "$1" = get || return 0; p=; h=; while IFS= read -r l; do case "$l" in protocol=*) p="${l#protocol=}" ;; host=*) h="${l#host=}" ;; "") break ;; esac; done; test "$p" = https && test "$h" = github.com || return 0; echo username=x-access-token; printf "password=%s\n" "$GITHUB_TOKEN"; }; f'

# gitauth ARGS...: git with no inherited credential helper (the empty value resets the list, so a "store" or
# "cache" helper of the image never sees the token), only ours, scoped to https://github.com, no prompts
gitauth() {
  GIT_TERMINAL_PROMPT=0 GIT_ASKPASS= SSH_ASKPASS= git -c credential.helper= -c core.askPass= \
    -c "credential.https://github.com.helper=$CRED_HELPER" "$@"
}

# check_github_remote URL: the token goes only to https://github.com/...
check_github_remote() {
  case "$1" in
    https://github.com/*) return 0 ;;
    *) die "refusing to push to '$1' with GITHUB_TOKEN: the token is used only for https://github.com/... remotes (set UCM_PUSH_REMOTE / UCM_REPO_URL to the GitHub https URL)" ;;
  esac
}

need_usd() {
  [ -n "$USD" ] || die "give this pod's price: --usd-per-hour X (or export UCM_USD_PER_HOUR=X), as the RunPod deploy page shows it"
  case "$USD" in *[!0-9.]*|"") die "--usd-per-hour must be a number, got '$USD'" ;; esac
}

gpu_name() {
  if [ "$DRY_RUN" = 1 ] && ! command -v nvidia-smi >/dev/null 2>&1; then echo "DRY-RUN GPU"; return; fi
  command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi not found: this phase runs on a GPU pod"
  nvidia-smi --query-gpu=name --format=csv,noheader | sed -n '1{s/^ *//;s/ *$//;p;}'
}

slug() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/^-*//; s/-*$//'; }

# One venv for every GPU: the cu128 PyTorch build runs on compute capability 8.0 to 12.0 (A40: 8.6,
# RTX 5090: 12.0). UCM_CUDA_TAG overrides it.
cuda_tag() { echo "${UCM_CUDA_TAG:-cu128}"; }

VENV=""
PY=""
set_venv() {
  VENV="$ROOT/venv-$(cuda_tag)"
  PY="$VENV/bin/python"
}

# in_unified CMD...: run CMD (a command or a function) in unified/ (printed only with --dry-run)
in_unified() {
  if [ "$DRY_RUN" = 1 ]; then printf '+ cd %q\n' "$UNIFIED"; "$@"; return; fi
  (cd "$UNIFIED" && "$@")
}

# ucm_budget ARGS...: the ledger and plan CLI (standard library only, so it runs before the venv exists)
ucm_budget() { in_unified run env PYTHONPATH="$UNIFIED" python3 -m ucm.budget "$@"; }

ledger() { ucm_budget ledger --file "$LEDGER" "$@"; }

# with_ledger PHASE CMD...: ledger start, a heartbeat every HEARTBEAT_S seconds, CMD, ledger stop
with_ledger() {
  local phase="$1"; shift
  need_usd
  ledger start --phase "$phase" --usd-per-hour "$USD" --gpu "$(gpu_name)"
  HB_PID=""
  if [ "$DRY_RUN" != 1 ]; then
    local parent="$BASHPID"
    ( while sleep "$HEARTBEAT_S"; do
        kill -0 "$parent" 2>/dev/null || exit 0
        (cd "$UNIFIED" && PYTHONPATH="$UNIFIED" python3 -m ucm.budget ledger --file "$LEDGER" heartbeat \
          --phase "$phase") >/dev/null 2>&1 || true
      done ) &
    HB_PID=$!
  fi
  local rc=0
  "$@" || rc=$?
  stop_heartbeat
  ledger stop --phase "$phase" --note "exit $rc"
  return "$rc"
}

HB_PID=""
stop_heartbeat() {
  if [ -n "$HB_PID" ]; then kill "$HB_PID" 2>/dev/null || true; wait "$HB_PID" 2>/dev/null || true; HB_PID=""; fi
}
trap stop_heartbeat EXIT

need_repo() {
  [ -d "$UNIFIED" ] || [ "$DRY_RUN" = 1 ] || die "no repository at $REPO; run the setup phase first"
}

# ------------------------------------------------------------------ setup checks
check_python() {
  local py="${UCM_PYTHON:-python3}"
  if ! "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    die "Python 3.11 or newer is needed; '$py' is $("$py" -V 2>&1 || echo missing). Fix: redeploy with a RunPod PyTorch template whose image has Python 3.11 or newer and CUDA 12.8 (RUNPOD.md section 4), or, if this image has one (ls /usr/bin/python3.1*), rerun with UCM_PYTHON=python3.11 (or python3.12)"
  fi
}

check_driver() {
  [ "$(cuda_tag)" = cu128 ] || return 0
  if [ "$DRY_RUN" = 1 ] && ! command -v nvidia-smi >/dev/null 2>&1; then return 0; fi
  command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi not found: setup runs on a GPU pod"
  local v
  v="$(nvidia-smi 2>/dev/null | sed -n 's/.*CUDA Version: *\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n 1)"
  [ -n "$v" ] || { warn "could not read the driver's CUDA version from nvidia-smi; continuing"; return 0; }
  local major="${v%%.*}" minor="${v#*.}"
  if [ "$((major * 100 + minor))" -lt 1208 ]; then
    die "this pod's NVIDIA driver supports CUDA $v; the cu128 PyTorch build needs CUDA 12.8 or newer. Deploy the pod again with the CUDA version filter set to 12.8 (RUNPOD.md section 4)"
  fi
}

check_disk() {
  if [ "$DRY_RUN" = 1 ]; then say "would check that $ROOT can hold $DISK_NEED_GB GB (free + already used)"; return 0; fi
  local avail used need have
  avail="$(df -Pk "$ROOT" | awk 'NR == 2 {print $4}')"
  used="$(du -sk "$ROOT" 2>/dev/null | awk '{print $1}')"
  need=$((DISK_NEED_GB * 1024 * 1024))
  have=$((avail + ${used:-0}))
  if [ "$have" -lt "$need" ]; then
    die "$WS has $((avail / 1024 / 1024)) GB free and $((${used:-0} / 1024 / 1024)) GB already used here; the whole plan needs about $DISK_NEED_GB GB (RUNPOD.md section 2). Deploy with a larger volume (50 GB), or set UCM_DISK_NEED_GB if you know better"
  fi
  say "disk: $((avail / 1024 / 1024)) GB free + $((${used:-0} / 1024 / 1024)) GB used here >= $DISK_NEED_GB GB needed"
}

# ------------------------------------------------------------------ setup
phase_setup() {
  check_python
  check_driver
  run mkdir -p "$STATE"
  check_disk
  if [ -n "$REF" ]; then
    [ "$DRY_RUN" = 1 ] || printf '%s\n' "$REF" > "$STATE/ref"
  elif [ -f "$STATE/ref" ]; then
    REF="$(cat "$STATE/ref")"
  else
    die "give --ref BRANCH (the branch with the registered PREREG.md; later with FREEZE.md)"
  fi
  # the repository is public: clone and fetch use no credential at all
  if [ ! -d "$REPO/.git" ]; then
    say "cloning $REPO_URL into $REPO"
    run env GIT_TERMINAL_PROMPT=0 git clone --quiet "$REPO_URL" "$REPO"
  fi
  if [ "$DRY_RUN" != 1 ] && [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
    die "$REPO has local changes to tracked files; the study needs a clean tree (git -C $REPO status)"
  fi
  say "checking out $REF"
  run env GIT_TERMINAL_PROMPT=0 git -C "$REPO" fetch --quiet origin "$REF"
  run git -C "$REPO" checkout --quiet --detach FETCH_HEAD
  [ "$DRY_RUN" = 1 ] || say "at $(git -C "$REPO" rev-parse HEAD)"
  need_usd
  set_venv
  local tag; tag="$(cuda_tag)"
  say "GPU $(gpu_name): torch wheel index $tag, venv $VENV"
  with_ledger setup run env UCM_MODE=setup UCM_VENV="$VENV" UCM_CUDA_TAG="$tag" UCM_DATA="$DATA" \
    UCM_DEV_DATA="$DEV_DATA" UCM_DATA_CACHE="$DATA_CACHE" UCM_SKIP_TESTS="${UCM_SKIP_TESTS:-0}" \
    PIP_NO_CACHE_DIR=1 bash "$UNIFIED/scripts/run_s1_gpu.sh"
  if [ "$DRY_RUN" != 1 ]; then
    "$PY" - "$DATA" "$DEV_DATA" "$PREREG_DEV_SHA" <<'PYEOF'
import hashlib, json, sys
full, dev, want = sys.argv[1], sys.argv[2], sys.argv[3]
m = json.load(open(full + "/manifest.json"))
leak = (m.get("steps") or {}).get("leakage_ok", m.get("leakage_ok"))
if m.get("small") is not False or leak is not True:
    sys.exit("study data %s: need small: false and leakage_ok: true, got small %r leakage_ok %r" % (full, m.get("small"), leak))
sha = hashlib.sha256(open(full + "/manifest.json", "rb").read()).hexdigest()
d = json.load(open(dev + "/manifest.json"))
if d.get("small") is not True:
    sys.exit("dev data %s: need small: true, got %r" % (dev, d.get("small")))
dsha = hashlib.sha256(open(dev + "/manifest.json", "rb").read()).hexdigest()
print("[runpod_s1 setup] study data ok (small: false, leakage_ok: true), manifest sha256 %s" % sha)
print("[runpod_s1 setup] dev data small=%s, manifest sha256 %s%s" % (d.get("small"), dsha,
      "" if dsha == want else " (differs from PREREG section 4's %s; recorded in push-tune)" % want[:12]))
PYEOF
  fi
  say "setup done"
}

# ------------------------------------------------------------------ probe, push-probe and plan
probe_dir() { printf '%s/dev-probe-%s' "$PROBES" "$(slug "$(gpu_name)")"; }

phase_probe() {
  need_repo
  need_usd
  set_venv
  [ -x "$PY" ] || [ "$DRY_RUN" = 1 ] || die "no venv at $VENV; run setup on this pod first"
  local name out
  name="$(gpu_name)"
  out="$(probe_dir)"
  say "timing probe on $name -> $out (timing probe, not study; dev data; seconds per step and peak memory only)"
  in_unified with_ledger "probe-$(slug "$name")" run "$PY" -m ucm.experiments_s1 --timing-probe \
    --config s1 --data "$DEV_DATA" --probe-study-data "$DATA" --out "$out" --seeds 900 --device cuda --amp
  # this pod's probe only, at this pod's price; the plan phase combines the GPU types
  local rc=0
  ucm_budget plan --probe "$out/probe.json" --price "$name=$USD" --ledger "$LEDGER" \
    --out "$ROOT/plan-$(slug "$name").json" || rc=$?
  if [ "$rc" = 4 ]; then say "this GPU type does not fit the budget even at 10,000 steps (the plan phase compares the types)"; fi
  if [ -n "${GITHUB_TOKEN:-}" ]; then
    ( phase_push_probe ) || warn "push-probe did not complete; rerun 'push-probe' (the probe itself is saved)"
  else
    say "note: GITHUB_TOKEN is not set, so the probe is not pushed; the plan phase on another pod needs it (push-probe)"
  fi
  say "next: probe the other GPU type on its pod, then run the plan phase with one --price per GPU type"
  return 0
}

# push-probe: every probe of this pod, with this pod's ledger, to s1-probes-<tag> (one directory per GPU type)
phase_push_probe() {
  need_repo
  local d any=0
  for d in "$PROBES"/dev-probe-*; do
    [ -f "$d/probe.json" ] || continue
    any=1
    local stage=""
    if [ "$DRY_RUN" != 1 ]; then
      stage="$(mktemp -d)"
      cp "$d/probe.json" "$stage/"
      [ -f "$LEDGER" ] && cp "$LEDGER" "$stage/ledger.jsonl"
      printf '%s\n' "timing probe, not study: seconds per step and peak memory of one GPU type (PREREG.md" \
        "Amendment 1), and the spend ledger of the pod that ran it." > "$stage/README.txt"
    fi
    push_tree "${stage:-<staging>}" "unified/experiments/s1/probes/$TAG/$(basename "$d")" "s1-probes-$TAG" \
      "S1 timing probe $(basename "$d") (timing probe, not study)"
    [ -z "$stage" ] || rm -rf "$stage"
  done
  if [ "$any" = 0 ]; then
    [ "$DRY_RUN" = 1 ] || die "no probe on this pod yet; run the probe phase"
    push_tree "<staging>" "unified/experiments/s1/probes/$TAG/dev-probe-<gpu>" "s1-probes-$TAG" "S1 timing probe"
  fi
}

# fetch_probes: the probes on branch s1-probes-<tag> into $FETCHED (public repository: no credential)
fetch_probes() {
  local branch="s1-probes-$TAG" remote="${UCM_PUSH_REMOTE:-$REPO_URL}"
  if [ "$DRY_RUN" = 1 ]; then say "would fetch the probes on $branch from $remote into $FETCHED"; return 0; fi
  rm -rf "$FETCHED"
  mkdir -p "$FETCHED"
  if GIT_TERMINAL_PROMPT=0 git -C "$REPO" fetch --quiet "$remote" "refs/heads/$branch" 2>/dev/null \
     && git -C "$REPO" archive FETCH_HEAD "unified/experiments/s1/probes/$TAG" 2>/dev/null \
        | tar -x -C "$FETCHED" --strip-components=5 2>/dev/null; then
    say "fetched the probes on $branch"
  else
    say "note: no probes on $branch at $remote yet; using this pod's probes and any --probe given"
  fi
}

phase_plan() {
  need_repo
  if [ "${#PRICES[@]}" -eq 0 ]; then
    die "plan combines the probes of every GPU type and needs one price per type, as the RunPod deploy page shows it: --price \"RTX 5090=<USD per hour>\" --price \"A40=<USD per hour>\""
  fi
  fetch_probes
  local probes=() p d
  for p in "$PROBES"/dev-probe-*/probe.json; do [ -f "$p" ] && probes+=(--probe "$p"); done
  for p in "$FETCHED"/dev-probe-*/probe.json; do
    [ -f "$p" ] || continue
    d="$(basename "$(dirname "$p")")"
    [ -f "$PROBES/$d/probe.json" ] && continue                    # this pod's own probe, pushed earlier
    probes+=(--probe "$p")
    if [ -f "$(dirname "$p")/ledger.jsonl" ]; then                 # that pod's spend joins this ledger once
      ledger import --from "$(dirname "$p")/ledger.jsonl" --prefix "pod-${d#dev-probe-}"
    fi
  done
  for p in ${PROBE_ARGS[@]+"${PROBE_ARGS[@]}"}; do probes+=(--probe "$p"); done
  [ "${#probes[@]}" -gt 0 ] || [ "$DRY_RUN" = 1 ] || die "no probe yet; run the probe phase"
  if [ "${#probes[@]}" -eq 0 ]; then probes=(--probe "$PROBES/dev-probe-<gpu>/probe.json"); fi
  local prices=()
  for p in "${PRICES[@]}"; do prices+=(--price "$p"); done
  local rc=0
  ucm_budget plan "${probes[@]}" "${prices[@]}" --ledger "$LEDGER" --out "$PLAN" || rc=$?
  if [ "$rc" = 4 ]; then say "no GPU type fits the budget even at 10,000 steps: do not start; tell the owner"; fi
  return "$rc"
}

# ------------------------------------------------------------------ tune
phase_tune() {
  need_repo
  need_usd
  set_venv
  local grid=full chosen
  if [ -f "$PLAN" ]; then
    grid="$(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])).get("chosen") or {}; print((c.get("tuning") or {}).get("grid") or "full")' "$PLAN")"
    chosen="$(python3 -c 'import json,sys; print((json.load(open(sys.argv[1])).get("chosen") or {}).get("gpu") or "")' "$PLAN")"
    [ -n "$chosen" ] || die "the plan chose no GPU type (the budget does not fit); tell the owner"
    [ "$chosen" = "$(gpu_name)" ] || die "the plan chose '$chosen' but this pod has '$(gpu_name)'; tuning and the study run on the chosen type"
  elif [ "$DRY_RUN" != 1 ]; then
    die "no $PLAN; run the plan phase on this pod first (it combines the probes of every GPU type)"
  fi
  local extra=()
  if [ "$grid" = reduced ]; then extra=(--reduced); fi
  say "tuning queue ($grid grid; dev/smoke, not study) in $TUNE"
  in_unified with_ledger tune run "$PY" -m ucm.tune run --data "$DEV_DATA" --root "$TUNE" --device cuda \
    --amp ${extra[@]+"${extra[@]}"}
  final_plan
}

# the plan on this GPU with tuning done and B's selected n_inf, and a draft freeze-json block
final_plan() {
  local name n_inf probe
  name="$(gpu_name)"
  probe="$(probe_dir)/probe.json"
  if [ ! -f "$probe" ] && [ -f "$FETCHED/$(basename "$(probe_dir)")/probe.json" ]; then
    probe="$FETCHED/$(basename "$(probe_dir)")/probe.json"                # this type's probe, from the branch
  fi
  if [ "$DRY_RUN" = 1 ]; then n_inf="<selected>"; else
    n_inf="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["selected"]["B"]["rule_config"]["inference_iters"])' "$TUNE/tune_summary.json")"
  fi
  ucm_budget plan --probe "$probe" --price "$name=$USD" --ledger "$LEDGER" \
    --tuning-done --b-inference-iters "$n_inf" --out "$PLAN_FINAL" || return $?
  if [ "$DRY_RUN" = 1 ]; then return 0; fi
  python3 - "$TUNE/tune_summary.json" "$PLAN_FINAL" "$TUNE/freeze_arms.json" <<'PYEOF'
import json, sys
s = json.load(open(sys.argv[1])); f = json.load(open(sys.argv[2]))["fragment"]
json.dump({"label": "dev/smoke, not study", "arms": s["freeze_arms"]}, open(sys.argv[3], "w"), indent=2, sort_keys=True)
PYEOF
  local steps
  steps="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["fragment"]["steps"])' "$PLAN_FINAL")"
  (cd "$UNIFIED" && "$PY" -m ucm.experiments_s1 --config s1 --data "$DATA" --out plan --arms A,B,C,D \
    --seeds 101,102,103 --plan-only --arm-config "$TUNE/freeze_arms.json" --steps "$steps") > "$TUNE/plan_only.json"
  python3 - "$TUNE/freeze_arms.json" "$PLAN_FINAL" "$TUNE/plan_only.json" "$DATA/manifest.json" "$TUNE/freeze_draft.json" <<'PYEOF'
import hashlib, json, sys
arms = json.load(open(sys.argv[1]))["arms"]; frag = json.load(open(sys.argv[2]))["fragment"]
po = json.load(open(sys.argv[3])); sha = hashlib.sha256(open(sys.argv[4], "rb").read()).hexdigest()
assert len(po["shared_config_sha256"]) == 1, po["shared_config_sha256"]
draft = {"arms": arms, "data_manifest_sha256": sha, "shared_config_sha256": po["shared_config_sha256"][0], **frag}
json.dump(draft, open(sys.argv[5], "w"), indent=2, sort_keys=True)
print("[runpod_s1 tune] draft freeze-json block: " + sys.argv[5])
PYEOF
}

# ------------------------------------------------------------------ push (separate temporary clone)
# push_tree SRC DEST BRANCH MESSAGE: commit the contents of SRC at DEST (a path inside the repository) on
# BRANCH (created from the checked-out ref when it does not exist yet) and push it. The study tree on the
# volume is never touched. Fetches use no credential; only the push uses the token, and only to
# https://github.com/...
push_tree() {
  local src="$1" dest="$2" branch="$3" msg="$4"
  [ -n "${GITHUB_TOKEN:-}" ] || die "GITHUB_TOKEN is not set: add it as a RunPod secret and expose it to the pod as GITHUB_TOKEN (RUNPOD.md)"
  local remote="${UCM_PUSH_REMOTE:-$REPO_URL}" base="" tmp clone
  check_github_remote "$remote"
  base="$(cat "$STATE/ref" 2>/dev/null || true)"
  if [ "$DRY_RUN" = 1 ]; then
    say "would push $src to $remote branch $branch at $dest"
    return 0
  fi
  tmp="$(mktemp -d)"
  clone="$tmp/clone"
  git init --quiet "$clone"
  git -C "$clone" remote add origin "$remote"
  if GIT_TERMINAL_PROMPT=0 git -C "$clone" fetch --quiet --depth 1 origin "refs/heads/$branch" 2>/dev/null; then
    git -C "$clone" checkout --quiet -B "$branch" FETCH_HEAD
  else
    [ -n "$base" ] || base="$(git -C "$REPO" rev-parse HEAD 2>/dev/null || true)"
    [ -n "$base" ] || die "no base ref to create $branch from (run setup with --ref)"
    GIT_TERMINAL_PROMPT=0 git -C "$clone" fetch --quiet --depth 1 origin "$base"
    git -C "$clone" checkout --quiet -B "$branch" FETCH_HEAD
  fi
  rm -rf "${clone:?}/$dest"
  mkdir -p "$clone/$dest"
  cp -a "$src/." "$clone/$dest/"
  git -C "$clone" add -A --force -- "$dest"
  if git -C "$clone" diff --cached --quiet; then
    say "nothing new to push on $branch"
  else
    git -C "$clone" -c user.name="s1 runpod" -c user.email="s1-runpod@users.noreply.github.com" \
      commit --quiet -m "$msg"
    gitauth -C "$clone" push --quiet origin "HEAD:refs/heads/$branch"
    say "pushed to $branch: $dest"
  fi
  if [ "${UCM_PUSH_KEEP:-0}" = 1 ]; then say "kept the push clone at $clone"; else rm -rf "$tmp"; fi
}

# stage_tree SRC DEST: copy SRC to DEST without checkpoints, caches and physics episodes
stage_tree() {
  local src="$1" dest="$2"
  mkdir -p "$dest"
  (cd "$src" && tar -cf - --exclude='ckpt' --exclude='cache' --exclude='*.pt' --exclude='*.npz' \
    --exclude='.gitignore' .) | (cd "$dest" && tar -xf -)
}

phase_push_tune() {
  need_repo
  [ -f "$TUNE/tune_summary.json" ] || [ "$DRY_RUN" = 1 ] || die "no tuning summary yet; run the tune phase"
  local stage=""
  if [ "$DRY_RUN" != 1 ]; then
    stage="$(mktemp -d)"
    stage_tree "$TUNE" "$stage/tune"
    mkdir -p "$stage/probes"
    local p
    for p in "$PROBES"/dev-probe-* "$FETCHED"/dev-probe-*; do [ -f "$p/probe.json" ] && mkdir -p "$stage/probes/$(basename "$p")" \
      && cp "$p/probe.json" "$stage/probes/$(basename "$p")/"; done
    for p in "$PLAN" "$PLAN_FINAL" "$LEDGER" "$ROOT"/plan-*.json; do [ -f "$p" ] && cp "$p" "$stage/"; done
    python3 - "$DATA/manifest.json" "$DEV_DATA/manifest.json" "$REPO" "$stage/pod_facts.json" <<'PYEOF'
import hashlib, json, subprocess, sys
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
head = subprocess.run(["git", "-C", sys.argv[3], "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
json.dump({"label": "dev/smoke, not study", "study_data_manifest_sha256": sha(sys.argv[1]),
           "dev_data_manifest_sha256": sha(sys.argv[2]), "repo_head": head}, open(sys.argv[4], "w"), indent=2)
PYEOF
    cp "$DATA/manifest.json" "$stage/study_data_manifest.json"
    printf '%s\n' "dev/smoke, not study: tuning runs, timing probes (timing probe, not study), budget plans and" \
      "the spend ledger of the S1 study (PREREG.md Amendment 1). Checkpoints and caches are not included." \
      > "$stage/README.txt"
  fi
  push_tree "${stage:-<staging>}" "unified/experiments/s1/tuning/$TAG" "s1-tune-$TAG" \
    "S1 tuning summary $TAG (dev/smoke, not study)"
  [ -z "$stage" ] || rm -rf "$stage"
}

# ------------------------------------------------------------------ study
phase_study() {
  need_repo
  need_usd
  set_venv
  [ -f "$UNIFIED/experiments/s1/FREEZE.md" ] || [ "$DRY_RUN" = 1 ] || \
    die "experiments/s1/FREEZE.md is not in the checked-out ref; merge it, then rerun setup (git pull)"
  if [ -z "${TMUX:-}" ] && [ -z "${STY:-}" ]; then
    say "note: not inside tmux; a closed web terminal stops the study (tmux new -s s1, then rerun)"
  fi
  local args=(--config s1 --study --data "$DATA" --out "experiments/s1/results/$TAG" --arms A,B,C,D
              --seeds 101,102,103 --device cuda --amp --ledger "$LEDGER" --usd-per-hour "$USD")
  if [ -n "$BUDGET" ]; then args+=(--budget-usd "$BUDGET"); fi
  if [ "$ACCEPT" = 1 ]; then args+=(--accept-overrun); fi
  if [ -n "${GITHUB_TOKEN:-}" ]; then
    # after every evaluated run: push the small results (no checkpoints); a push error is only a warning
    args+=(--after-run-cmd "$(printf '%q ' bash "$SCRIPT_DIR/runpod_s1.sh" push-results --tag "$TAG")")
  else
    say "note: GITHUB_TOKEN is not set, so results are not pushed after each run (a Community Cloud pod's disk can be lost with its host; RUNPOD.md)"
  fi
  local rc=0
  in_unified with_ledger study run "$PY" -m ucm.experiments_s1 "${args[@]}" || rc=$?
  case "$rc" in
    0) say "study done: $UNIFIED/experiments/s1/results/$TAG; next: push-results" ;;
    3) say "PAUSED by the budget rule (projected total over budget). Nothing was dropped. Send the status" \
           "output to the owner; resume with --budget-usd <raised> or --accept-overrun only on their decision." ;;
    4) say "STOPPED by contingency K1 at step 1,500 of A101 (see the K1 lines above: which check fired and the" \
           "step count it gives). Do not rerun. Send those lines and 'bash $SCRIPT_DIR/runpod_s1.sh status' to the" \
           "owner; after the owner commits the new FREEZE.md, run setup, then study with a new --tag." ;;
    130) say "interrupted; rerun the same command to resume" ;;
    *) say "the harness stopped with exit code $rc (see above); rerun to resume after fixing the cause" ;;
  esac
  return "$rc"
}

phase_push_results() {
  need_repo
  local res="$UNIFIED/experiments/s1/results/$TAG"
  [ -f "$res/manifest.json" ] || [ "$DRY_RUN" = 1 ] || die "no results at $res"
  local stage=""
  if [ "$DRY_RUN" != 1 ]; then
    stage="$(mktemp -d)"
    stage_tree "$res" "$stage/results"
    [ -f "$LEDGER" ] && cp "$LEDGER" "$stage/results/ledger.jsonl"
    printf '%s\n' "ckpt/" "cache/" "*.pt" "*.npz" > "$stage/results/.gitignore"
  fi
  local src="<staging>"
  if [ -n "$stage" ]; then src="$stage/results"; fi
  local rc=0
  ( push_tree "$src" "unified/experiments/s1/results/$TAG" "s1-results-$TAG" \
    "S1 study results $TAG (no checkpoints)" ) || rc=$?
  [ -z "$stage" ] || rm -rf "$stage"
  return "$rc"
}

# ------------------------------------------------------------------ status
phase_status() {
  need_repo
  local args=(ledger --file "$LEDGER" report)
  if [ -f "$UNIFIED/experiments/s1/FREEZE.md" ]; then args+=(--freeze "$UNIFIED/experiments/s1/FREEZE.md")
  elif [ -f "$PLAN_FINAL" ]; then args+=(--projection "$PLAN_FINAL")
  elif [ -f "$PLAN" ]; then args+=(--projection "$PLAN"); fi
  local res="$UNIFIED/experiments/s1/results/$TAG"
  if [ -d "$res" ]; then args+=(--results "$res"); fi
  if [ -n "$USD" ]; then args+=(--usd-per-hour "$USD"); fi
  if [ -n "$BUDGET" ]; then args+=(--budget "$BUDGET"); fi
  local rc=0
  ucm_budget "${args[@]}" || rc=$?
  if [ -d "$res/runs" ] && [ "$DRY_RUN" != 1 ]; then
    python3 - "$res" <<'PYEOF'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
for d in sorted((root / "runs").iterdir()):
    try:
        st = json.loads((d / "harness.json").read_text())
    except (OSError, json.JSONDecodeError):
        st = {}
    log = d / str(st.get("train_dir") or ".") / "logs" / "train.jsonl"
    step = 0
    if log.exists():
        for line in log.read_text().splitlines():
            try:
                step = max(step, int(json.loads(line).get("step") or 0))
            except (ValueError, json.JSONDecodeError):
                pass
    print("  %-8s %-9s step %-6d evaluated %s" % (d.name, st.get("status", "pending"), step, st.get("evaluated", False)))
try:
    k1 = json.loads((root / "manifest.json").read_text()).get("k1")
except (OSError, json.JSONDecodeError):
    k1 = None
if isinstance(k1, dict) and k1.get("message"):
    print("  " + k1["message"])
PYEOF
  fi
  if [ -f "$TUNE/tune_summary.json" ] && [ "$DRY_RUN" != 1 ]; then
    python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); print("  tuning (dev/smoke, not study): %d runs, complete %s" % (len(s["rows"]), s["complete"]))' "$TUNE/tune_summary.json"
  fi
  if [ "$rc" = 5 ]; then say "WARNING: the projected total is over the budget; the study pauses at the next run boundary"; fi
  return 0
}

usage() { sed -n '2,/^set -euo pipefail$/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }

main() {
  PHASE="${1:-}"
  [ -n "$PHASE" ] || { usage; exit 2; }
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) DRY_RUN=1 ;;
      --ref) REF="${2:?--ref needs a value}"; shift ;;
      --tag) TAG="${2:?--tag needs a value}"; shift ;;
      --usd-per-hour) USD="${2:?--usd-per-hour needs a value}"; shift ;;
      --price) PRICES+=("${2:?--price needs NAME=USD}"); shift ;;
      --probe) PROBE_ARGS+=("${2:?--probe needs a path}"); shift ;;
      --budget-usd) BUDGET="${2:?--budget-usd needs a value}"; shift ;;
      --accept-overrun) ACCEPT=1 ;;
      -h|--help) usage; exit 0 ;;
      *) die "unknown option $1 (see --help)" ;;
    esac
    shift
  done
  [[ "$TAG" =~ ^[A-Za-z0-9._-]+$ ]] || die "--tag must be letters, digits, '.', '_' or '-'"
  case "$PHASE" in
    setup) phase_setup ;;
    probe) phase_probe ;;
    push-probe) phase_push_probe ;;
    plan) phase_plan ;;
    tune) phase_tune ;;
    push-tune) phase_push_tune ;;
    study) phase_study ;;
    push-results) phase_push_results ;;
    status) phase_status ;;
    -h|--help|help) usage ;;
    *) die "unknown phase '$PHASE' (setup | probe | push-probe | plan | tune | push-tune | study | push-results | status)" ;;
  esac
}

# main and exit are parsed together before they run, so a checkout that rewrites this file during setup
# cannot make bash read new text afterwards.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
  exit $?
fi
