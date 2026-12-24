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
#                 study), a plan with this pod's probe only, then push-probe when GITHUB_TOKEN is set;
#                 probe --arms D re-times only arm D into this GPU's existing probe (PREREG.md Amendment 6)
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
#   bench-read    memory-read benchmark on this GPU (dev benchmark, not study): a synthetic bank of the study
#                 size, exact fp32 reads against the fp16 pre-search (PREREG.md Amendment 4): seconds per read
#                 and how often the two pick other entries; never touches the study data
#   check-gpu     local mode: check that the venv's PyTorch runs on this GPU (also part of setup)
#   check-token   check GITHUB_TOKEN without printing it: its first 11 characters and length, stray
#                 characters from pasting, and whether GitHub accepts it with push access to the repository
#
# Local mode (PREREG.md Amendment 2; guide: experiments/s1/LOCAL_WSL.md; normally through local_s1.sh):
# UCM_LOCAL=1 runs every phase on the owner's own NVIDIA GPU under WSL2 (or Linux). Then: $UCM_WORKSPACE
# defaults to $HOME/ucm-s1; /usr/lib/wsl/lib joins PATH when it holds nvidia-smi; a workspace, script or
# current directory on a Windows drive (/mnt/<drive>) is refused; setup checks after building the venv that
# torch sees the GPU, that its sm_XY is in torch.cuda.get_arch_list() and that an fp16 matmul runs (else
# it prints the fix, UCM_CUDA_TAG=cu126); the PyTorch build whose GPU check passed is remembered in
# state/cuda_tag and checked again at the start of probe, tune and study; --usd-per-hour is the machine's
# electricity cost per hour, remembered in state/usd_per_hour (not a secret) once given, so later phases need
# it only to change it; under WSL the setup disk check also checks the Windows drive that holds the WSL disk
# (/mnt/c, or UCM_WSL_HOST_DRIVE), and study and status warn when it runs low; probe does not push and plan
# uses this machine's probe at that price (no --price, no other GPU types) with --local: the local path has no
# time and no budget limit (PREREG.md Amendment 4: no wall-clock cap, no contingency K1, no budget pause; the
# FREEZE.md fragment carries "local_limits": "none"), so the plan prints the projected hours of every run and
# of the whole study instead, and study needs neither --budget-usd nor --accept-overrun.
#
# Options:
#   --usd-per-hour X   this pod's price as the RunPod deploy page shows it (or UCM_USD_PER_HOUR)
#   --ref REF          setup: branch, tag or commit to check out (remembered on the volume)
#   --tag TAG          results / branch tag (default study1, or UCM_TAG)
#   --price NAME=USD   plan: price of a probed GPU type; NAME occurs in its name ("A40=<USD>"); one per type
#   --probe PATH       plan: an extra probe.json or a directory of them
#   --arms D           probe: time only arm D again and merge it into this GPU's existing probe.json, keeping the
#                      other arms' timings (PREREG.md Amendment 6: D's backward recomputes its plastic loop)
#   --budget-usd Y     study, status: the owner raised the budget after a pause (default: the registered 60;
#                      RunPod path only: the local path has no budget pause)
#   --accept-overrun   study: the owner accepts the projected overrun after a pause (RunPod path only)
#   --dry-run          print the commands instead of running them
#
# Environment: UCM_WORKSPACE (default /workspace), UCM_REPO_URL (default the GitHub repository),
# UCM_PYTHON (Python 3.11+ for the venv, default python3), UCM_CUDA_TAG (default cu128), GITHUB_TOKEN
# (RunPod secret; used only to push), UCM_PUSH_REMOTE (push target, default UCM_REPO_URL; must be
# https://github.com/...), UCM_HEARTBEAT_S (ledger heartbeat, default 300), UCM_SKIP_TESTS=1 (setup without
# the test suite), UCM_DISK_NEED_GB (disk the whole plan needs on /workspace, default 40; RUNPOD.md),
# UCM_NET_WAITS (seconds between retries of a clone, fetch or push, default "15 30 60 120 240"),
# UCM_AFTER_RUN_NET_WAITS (the same for the push after each study run, default "10 30").
#
# Internet drops: training, evaluation, probe, plan, tune and study need no network. Only setup (clone,
# fetch, packages, data download; all resume when rerun) and the push phases do. A failed push loses
# nothing: the files stay here, the next push sends everything, and status shows when a push is pending.
#
# Everything lives under $UCM_WORKSPACE/s1: Crossengin-demo, venv-cu128, data_cache/{s1,dev,cache}, probes,
# probes-fetched, tune, plan*.json, plan-final.json, ledger.jsonl, state. $UCM_WORKSPACE is either the pod's
# volume disk (Community Cloud; it persists while the pod is stopped, not after the pod is terminated) or a
# network volume (Secure Cloud). The token is read from the environment by a git credential helper given on
# the git command line as text that names the variable; it answers only https requests to github.com, inherited
# helpers are switched off, and the token is never written to .git/config, a file, a log or a command line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL="${UCM_LOCAL:-0}"
if [ "$LOCAL" = 1 ]; then
  HOST="machine"; NAME="local_s1"; SELF="$SCRIPT_DIR/local_s1.sh"; WS="${UCM_WORKSPACE:-$HOME/ucm-s1}"
  # WSL2: the Windows driver's tools (nvidia-smi) live in /usr/lib/wsl/lib, which is not always on PATH
  if [ -x /usr/lib/wsl/lib/nvidia-smi ]; then case ":$PATH:" in *:/usr/lib/wsl/lib:*) ;; *) PATH="$PATH:/usr/lib/wsl/lib" ;; esac; fi
  export UCM_HOST_WORD=machine
else
  HOST="pod"; NAME="runpod_s1"; SELF="$SCRIPT_DIR/runpod_s1.sh"; WS="${UCM_WORKSPACE:-/workspace}"
fi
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
# Local mode: RAM (MemTotal) the study needs, in GiB: the evaluation's peak host RAM at the study size (measured at
# 400,000 entries, extrapolated: 7.8 GiB) plus 1.5 GiB for the CUDA runtime and the model, rounded up (PREREG.md
# Amendment 3, A3.5; LOCAL_WSL.md section 1.6). The check warns below 95% of it.
RAM_NEED_GB="${UCM_RAM_NEED_GB:-10}"

DRY_RUN=0
REF=""
TAG="${UCM_TAG:-study1}"
USD="${UCM_USD_PER_HOUR:-}"
USD_SRC=""                  # flag | env | saved (local mode remembers the price in $STATE/usd_per_hour)
[ -z "$USD" ] || USD_SRC=env
USD_SAID=0
BUDGET=""
ACCEPT=0
PRICES=()
PROBE_ARGS=()
ARMS=""                     # probe --arms D: re-time arm D only (PREREG.md Amendment 6)

say() { printf '[%s %s] %s\n' "$NAME" "${PHASE:-}" "$*"; }
warn() { printf '[%s %s] WARNING: %s\n' "$NAME" "${PHASE:-}" "$*" >&2; }
die() { printf '[%s %s] error: %s\n' "$NAME" "${PHASE:-}" "$*" >&2; exit 2; }

# run CMD...: run it, or print it with --dry-run
run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '+'; printf ' %q' "$@"; printf '\n'
    return 0
  fi
  "$@"
}

# Network commands (clone, fetch, push). Training, evaluation, probe, plan, tune and study never need the
# network; only setup and the push phases do. A dropped connection fails within about a minute (git aborts a
# transfer slower than 1 KB/s for 60 s instead of hanging) and is retried after a growing wait.
export GIT_HTTP_LOW_SPEED_LIMIT="${GIT_HTTP_LOW_SPEED_LIMIT:-1000}"
export GIT_HTTP_LOW_SPEED_TIME="${GIT_HTTP_LOW_SPEED_TIME:-60}"
NET_WAITS="${UCM_NET_WAITS:-15 30 60 120 240}"   # seconds between attempts (6 attempts, about 8 minutes)

# net_try WHAT CMD...: run CMD (printed only with --dry-run); retry it after each wait in NET_WAITS
net_try() {
  local what="$1" w rc=0 n=1
  shift
  if [ "$DRY_RUN" = 1 ]; then run "$@"; return 0; fi
  "$@" && return 0 || rc=$?
  for w in $NET_WAITS; do
    warn "$what did not go through (exit code $rc; is the internet down?); attempt $((n + 1)) in $w s"
    sleep "$w"
    n=$((n + 1))
    "$@" && return 0 || rc=$?
  done
  warn "$what did not go through after $n attempts"
  return "$rc"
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

# load_saved_usd: local mode, no --usd-per-hour and no UCM_USD_PER_HOUR: the price remembered by an earlier phase
load_saved_usd() {
  [ "$LOCAL" = 1 ] && [ -z "$USD" ] && [ -f "$STATE/usd_per_hour" ] || return 0
  USD="$(head -n 1 "$STATE/usd_per_hour" | tr -d '[:space:]')"
  USD_SRC=saved
}

need_usd() {
  if [ "$LOCAL" = 1 ]; then
    [ -n "$USD" ] || die "give this machine's electricity cost per hour once: --usd-per-hour X (or export UCM_USD_PER_HOUR=X), e.g. 0.30 kW x your tariff per kWh = 0.30 x 0.25 = 0.075 (LOCAL_WSL.md section 7); it is remembered for the later phases"
  else
    [ -n "$USD" ] || die "give this pod's price: --usd-per-hour X (or export UCM_USD_PER_HOUR=X), as the RunPod deploy page shows it"
  fi
  case "$USD" in *[!0-9.]*|"") die "--usd-per-hour must be a number, got '$USD'" ;; esac
  if [ "$LOCAL" = 1 ] && ! awk -v x="$USD" 'BEGIN { exit !(x + 0 > 0) }'; then
    die "--usd-per-hour must be above 0 (the electricity cost per hour), got '$USD'"
  fi
  [ "$LOCAL" = 1 ] || return 0
  if [ "$USD_SRC" != saved ] && [ "$DRY_RUN" != 1 ]; then
    mkdir -p "$STATE"
    printf '%s\n' "$USD" > "$STATE/usd_per_hour"            # the electricity price: not a secret
  fi
  if [ "$USD_SAID" = 0 ]; then
    USD_SAID=1
    case "$USD_SRC" in
      saved) say "electricity price: $USD USD per hour (remembered in $STATE/usd_per_hour; give --usd-per-hour X to change it)" ;;
      *) say "electricity price: $USD USD per hour (remembered for the later phases)" ;;
    esac
  fi
}

gpu_name() {
  # --dry-run only: UCM_DRY_RUN_GPU names the GPU (the test suite sets it, so its dry runs do not depend on
  # the machine's GPU); a real run always asks nvidia-smi
  if [ "$DRY_RUN" = 1 ] && [ -n "${UCM_DRY_RUN_GPU:-}" ]; then echo "$UCM_DRY_RUN_GPU"; return; fi
  if [ "$DRY_RUN" = 1 ] && ! command -v nvidia-smi >/dev/null 2>&1; then echo "DRY-RUN GPU"; return; fi
  command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi not found: this phase runs on a GPU $HOST$(local_driver_hint)"
  nvidia-smi --query-gpu=name --format=csv,noheader | sed -n '1{s/^ *//;s/ *$//;p;}'
}

# local_driver_hint: what to do about a missing or old driver on the owner's machine (empty on RunPod)
local_driver_hint() {
  [ "$LOCAL" = 1 ] || return 0
  printf '%s' " (WSL2: install or update the NVIDIA Game Ready or Studio driver on Windows, never a Linux NVIDIA driver inside Ubuntu, then 'wsl --shutdown' in PowerShell and reopen Ubuntu; 'nvidia-smi' must work there; LOCAL_WSL.md section 1)"
}

# refuse_windows_drive: local mode never runs on /mnt/<drive> (the Windows filesystem through WSL is very slow
# and does not keep Linux file permissions)
refuse_windows_drive() {
  [ "$LOCAL" = 1 ] || return 0
  local what p
  for what in "workspace:$WS" "current directory:$PWD" "script:$SCRIPT_DIR"; do
    p="${what#*:}"
    case "$p" in
      /mnt/[A-Za-z]|/mnt/[A-Za-z]/*)
        die "the ${what%%:*} $p is on a Windows drive (/mnt/<drive>). The Windows filesystem is very slow from WSL and loses Linux file permissions. Work in the Linux home directory instead: cd ~ ; the workspace defaults to \$HOME/ucm-s1 (LOCAL_WSL.md section 5)" ;;
    esac
  done
}

slug() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/^-*//; s/-*$//'; }

# One venv for every GPU: the cu128 PyTorch build runs on compute capability 8.0 to 12.0 (A40: 8.6,
# RTX 5090: 12.0). UCM_CUDA_TAG overrides it. Local mode: when UCM_CUDA_TAG is not set, the build whose GPU
# check passed last (state/cuda_tag), so a cu126 fix given once holds for every later phase.
cuda_tag() {
  if [ -n "${UCM_CUDA_TAG:-}" ]; then echo "$UCM_CUDA_TAG"; return 0; fi
  if [ "$LOCAL" = 1 ] && [ -f "$STATE/cuda_tag" ]; then
    local t; t="$(head -n 1 "$STATE/cuda_tag" | tr -d '[:space:]')"
    case "$t" in cu[0-9]*) echo "$t"; return 0 ;; esac
  fi
  echo cu128
}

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

# ucm_budget ARGS...: the ledger and plan CLI. It runs with the venv's Python once setup has built the venv:
# `plan` reaches ucm.tune and numpy, which the system python3 may lack (Ubuntu's has no numpy). The ledger
# alone is standard library only, so before the venv exists the system python3 runs it.
ucm_budget() {
  local py="$ROOT/venv-$(cuda_tag)/bin/python"
  [ -x "$py" ] || py=python3
  in_unified run env PYTHONPATH="$UNIFIED" "$py" -m ucm.budget "$@"
}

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
    if [ "$LOCAL" = 1 ]; then
      die "Python 3.11 or newer is needed; '$py' is $("$py" -V 2>&1 || echo missing). Ubuntu 24.04 has Python 3.12: sudo apt update && sudo apt install -y python3 python3-venv python3-pip (LOCAL_WSL.md section 3), or rerun with UCM_PYTHON=python3.12"
    fi
    die "Python 3.11 or newer is needed; '$py' is $("$py" -V 2>&1 || echo missing). Fix: redeploy with a RunPod PyTorch template whose image has Python 3.11 or newer and CUDA 12.8 (RUNPOD.md section 4), or, if this image has one (ls /usr/bin/python3.1*), rerun with UCM_PYTHON=python3.11 (or python3.12)"
  fi
}

check_driver() {
  [ "$(cuda_tag)" = cu128 ] || return 0
  if [ "$DRY_RUN" = 1 ] && ! command -v nvidia-smi >/dev/null 2>&1; then return 0; fi
  command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi not found: setup runs on a GPU $HOST$(local_driver_hint)"
  local v
  # "CUDA Version: 12.9" (older nvidia-smi) or "CUDA UMD Version: 13.5" (newer nvidia-smi, next to "KMD Version")
  v="$(nvidia-smi 2>/dev/null | sed -n -E 's/.*CUDA (UMD )?Version: *([0-9]+\.[0-9]+).*/\2/p' | head -n 1)"
  [ -n "$v" ] || { warn "could not read the driver's CUDA version from nvidia-smi; continuing"; return 0; }
  local major="${v%%.*}" minor="${v#*.}"
  if [ "$((major * 100 + minor))" -lt 1208 ]; then
    if [ "$LOCAL" = 1 ]; then
      die "this machine's NVIDIA driver supports CUDA $v; the cu128 PyTorch build needs CUDA 12.8 or newer. Update the NVIDIA Game Ready or Studio driver on Windows (LOCAL_WSL.md section 1), or rerun setup with UCM_CUDA_TAG=cu126 (needs CUDA 12.6)"
    fi
    die "this pod's NVIDIA driver supports CUDA $v; the cu128 PyTorch build needs CUDA 12.8 or newer. Deploy the pod again with the CUDA version filter set to 12.8 (RUNPOD.md section 4)"
  fi
}

# wsl_host_drive: local mode under WSL, the Windows drive that holds the WSL virtual disk (UCM_WSL_HOST_DRIVE, else
# /mnt/c); empty otherwise. Under WSL2, Linux's own free space is that of the virtual disk's maximum size (about
# 1 TB), not of the Windows drive it grows on.
wsl_host_drive() {
  [ "$LOCAL" = 1 ] || return 0
  if [ -n "${UCM_WSL_HOST_DRIVE:-}" ]; then printf '%s' "$UCM_WSL_HOST_DRIVE"; return 0; fi
  if [ -e /proc/sys/fs/binfmt_misc/WSLInterop ] || [ -d /usr/lib/wsl ]; then printf '%s' /mnt/c; fi
}

# check_host_drive MODE [USED_KB]: the Windows drive must hold what the study still needs (DISK_NEED_GB minus what
# $ROOT already uses, at least 5 GB). MODE die (setup) or warn (study, status).
check_host_drive() {
  local mode="$1" used="${2:-}" drive avail need msg
  drive="$(wsl_host_drive)"
  [ -n "$drive" ] || return 0
  if [ "$DRY_RUN" = 1 ]; then
    say "would check the free space of the Windows drive $drive (it holds the WSL virtual disk)"
    return 0
  fi
  avail="$(df -Pk "$drive" 2>/dev/null | awk 'NR == 2 {print $4}' || true)"
  if [ -z "$avail" ]; then
    warn "could not read the free space of the Windows drive $drive, which holds the WSL virtual disk; check in Windows Explorer that it has at least $DISK_NEED_GB GB free (LOCAL_WSL.md section 1.4), or set UCM_WSL_HOST_DRIVE to the drive's /mnt/<letter>"
    return 0
  fi
  [ -n "$used" ] || used="$(du -sk "$ROOT" 2>/dev/null | awk '{print $1}' || true)"
  need=$((DISK_NEED_GB * 1024 * 1024 - ${used:-0}))
  [ "$need" -ge $((5 * 1024 * 1024)) ] || need=$((5 * 1024 * 1024))
  if [ "$avail" -lt "$need" ]; then
    msg="the Windows drive $drive, which holds the WSL virtual disk, has $((avail / 1024 / 1024)) GB free; the study still needs about $((need / 1024 / 1024)) GB more there ($DISK_NEED_GB GB in all, $((${used:-0} / 1024 / 1024)) GB already used). Linux's own free space does not show this: the WSL disk grows only while the Windows drive has room, and a full drive can stop a run or damage the WSL disk. Free space on that drive (Windows Settings, System, Storage), or move Ubuntu to a drive with more room (LOCAL_WSL.md section 1.5), then rerun (LOCAL_WSL.md section 1.4)"
    if [ "$mode" = die ]; then die "$msg"; fi
    warn "$msg"
    return 0
  fi
  [ "$mode" != die ] || say "Windows drive $drive: $((avail / 1024 / 1024)) GB free >= $((need / 1024 / 1024)) GB still needed (it holds the WSL virtual disk)"
}

check_disk() {
  if [ "$DRY_RUN" = 1 ]; then
    say "would check that $ROOT can hold $DISK_NEED_GB GB (free + already used)"
    check_host_drive die
    return 0
  fi
  local avail used need have
  avail="$(df -Pk "$ROOT" | awk 'NR == 2 {print $4}')"
  used="$(du -sk "$ROOT" 2>/dev/null | awk '{print $1}')"
  check_host_drive die "${used:-0}"
  need=$((DISK_NEED_GB * 1024 * 1024))
  have=$((avail + ${used:-0}))
  if [ "$have" -lt "$need" ]; then
    if [ "$LOCAL" = 1 ]; then
      die "$WS has $((avail / 1024 / 1024)) GB free and $((${used:-0} / 1024 / 1024)) GB already used here; the whole plan needs about $DISK_NEED_GB GB (LOCAL_WSL.md section 1). Free space on the Windows drive that holds the WSL disk, or set UCM_DISK_NEED_GB if you know better"
    fi
    die "$WS has $((avail / 1024 / 1024)) GB free and $((${used:-0} / 1024 / 1024)) GB already used here; the whole plan needs about $DISK_NEED_GB GB (RUNPOD.md section 2). Deploy with a larger volume (50 GB), or set UCM_DISK_NEED_GB if you know better"
  fi
  say "disk: $((avail / 1024 / 1024)) GB free + $((${used:-0} / 1024 / 1024)) GB used here >= $DISK_NEED_GB GB needed"
}

# check_ram: local mode only. WSL2 gives Linux half of the PC's RAM by default; the study's evaluation holds two fact
# memories of the study size at once (A3.5). Warns (never stops) when MemTotal is below RAM_NEED_GB.
check_ram() {
  [ "$LOCAL" = 1 ] || return 0
  if [ "$DRY_RUN" = 1 ]; then
    say "would check that this Linux has at least $RAM_NEED_GB GiB of RAM (MemTotal in /proc/meminfo; WSL2 uses half of the PC's RAM unless .wslconfig sets more)"
    return 0
  fi
  local total
  total="$(awk '$1 == "MemTotal:" {print $2}' "${UCM_MEMINFO:-/proc/meminfo}" 2>/dev/null || true)"
  if [ -z "$total" ]; then
    warn "could not read MemTotal from ${UCM_MEMINFO:-/proc/meminfo}; the study needs about $RAM_NEED_GB GiB of RAM in Linux (LOCAL_WSL.md section 1.6)"
    return 0
  fi
  # MemTotal is in KiB and a little below the configured size (the kernel keeps some): compare with 95% of the need
  # (RAM_NEED_GB GiB = RAM_NEED_GB * 1024 * 1024 KiB)
  if [ "$total" -lt $((RAM_NEED_GB * 1024 * 1024 * 95 / 100)) ]; then
    warn "this Linux has $(awk -v k="$total" 'BEGIN { printf "%.1f", k / 1048576 }') GiB of RAM (MemTotal); the study needs about $RAM_NEED_GB GiB (its evaluation holds two fact memories of the study size at once; PREREG.md Amendment 3). WSL2 gives Linux only half of the PC's RAM unless C:\\Users\\<you>\\.wslconfig says more: create it with the two lines [wsl2] and memory=${RAM_NEED_GB}GB (the PC needs at least $((RAM_NEED_GB + 4)) GiB), then 'wsl --shutdown' in PowerShell, reopen Ubuntu and rerun (LOCAL_WSL.md section 1.6). Too little RAM ends a run with 'Killed'"
    return 0
  fi
  say "RAM: $(awk -v k="$total" 'BEGIN { printf "%.1f", k / 1048576 }') GiB in this Linux >= about $RAM_NEED_GB GiB needed"
}

# ------------------------------------------------------------------ setup
phase_setup() {
  check_python
  check_driver
  run mkdir -p "$STATE"
  check_disk
  check_ram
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
    net_try "cloning $REPO_URL" env GIT_TERMINAL_PROMPT=0 git clone --quiet "$REPO_URL" "$REPO" || \
      die "could not clone $REPO_URL (no internet?); rerun setup when the connection is back"
  fi
  if [ "$DRY_RUN" != 1 ] && [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
    die "$REPO has local changes to tracked files; the study needs a clean tree (git -C $REPO status)"
  fi
  say "checking out $REF"
  net_try "fetching $REF" env GIT_TERMINAL_PROMPT=0 git -C "$REPO" fetch --quiet origin "$REF" || \
    die "could not fetch $REF (no internet?); nothing was changed; rerun setup when the connection is back"
  run git -C "$REPO" checkout --quiet --detach FETCH_HEAD
  [ "$DRY_RUN" = 1 ] || say "at $(git -C "$REPO" rev-parse HEAD)"
  need_usd
  set_venv
  local tag; tag="$(cuda_tag)"
  say "GPU $(gpu_name): torch wheel index $tag, venv $VENV"
  if [ "$LOCAL" = 1 ]; then
    with_ledger setup setup_local_steps "$tag"
  else
    with_ledger setup run env UCM_MODE=setup UCM_VENV="$VENV" UCM_CUDA_TAG="$tag" UCM_DATA="$DATA" \
      UCM_DEV_DATA="$DEV_DATA" UCM_DATA_CACHE="$DATA_CACHE" UCM_SKIP_TESTS="${UCM_SKIP_TESTS:-0}" \
      PIP_NO_CACHE_DIR=1 bash "$UNIFIED/scripts/run_s1_gpu.sh"
  fi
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

# setup_local_steps TAG: local mode. 1. the venv and PyTorch only; 2. the GPU check (stops with the fix when
# this PyTorch build cannot run on this GPU, before any download); 3. the rest of setup (tests and data).
setup_local_steps() {
  local tag="$1"
  run env UCM_MODE=setup UCM_STOP_AFTER_VENV=1 UCM_VENV="$VENV" UCM_CUDA_TAG="$tag" PIP_NO_CACHE_DIR=1 \
    bash "$UNIFIED/scripts/run_s1_gpu.sh"
  check_gpu_local
  run env UCM_MODE=setup UCM_VENV="$VENV" UCM_CUDA_TAG="$tag" UCM_DATA="$DATA" \
    UCM_DEV_DATA="$DEV_DATA" UCM_DATA_CACHE="$DATA_CACHE" UCM_SKIP_TESTS="${UCM_SKIP_TESTS:-0}" \
    PIP_NO_CACHE_DIR=1 bash "$UNIFIED/scripts/run_s1_gpu.sh"
}

# The GPU check: one line "UCM_GPU_CHECK key=value ..." from the venv's Python (no spaces inside values)
# shellcheck disable=SC2016
GPU_CHECK_PY='
import torch
f = {"cuda": int(torch.cuda.is_available()), "torch": torch.__version__, "cudaver": torch.version.cuda or "none"}
if f["cuda"]:
    cap = torch.cuda.get_device_capability(0)
    f["sm"] = "sm_%d%d" % cap
    f["name"] = torch.cuda.get_device_name(0).replace(" ", "_")
    f["arch"] = ",".join(torch.cuda.get_arch_list()) or "none"
    try:
        a = torch.randn(256, 256, device="cuda", dtype=torch.float16)
        v = float((a @ a).float().abs().sum())
        torch.cuda.synchronize()
        f["matmul"] = "ok" if v == v else "nan"
    except Exception as exc:
        f["matmul"] = "error:" + type(exc).__name__
print("UCM_GPU_CHECK " + " ".join("%s=%s" % kv for kv in f.items()))
'

# check_gpu_local: the venv's PyTorch sees the GPU, lists its sm_XY and runs an fp16 matmul; else the fix
check_gpu_local() {
  set_venv
  if [ "$DRY_RUN" = 1 ]; then
    say "would check with $PY that torch sees the GPU, that its sm_XY is in torch.cuda.get_arch_list() and that an fp16 CUDA matmul runs"
    return 0
  fi
  [ -x "$PY" ] || die "no venv at $VENV; run setup first"
  local out line k v cuda="" tv="" cv="" sm="" gname="" arch="" mm=""
  out="$("$PY" -c "$GPU_CHECK_PY" 2>&1)" || true
  line="$(printf '%s\n' "$out" | grep '^UCM_GPU_CHECK ' | tail -n 1 || true)"
  [ -n "$line" ] || die "the venv's Python could not import torch or run the check: $(printf '%s' "$out" | tail -n 3). Fix: delete $VENV and rerun setup"
  for kv in ${line#UCM_GPU_CHECK }; do
    k="${kv%%=*}"; v="${kv#*=}"
    case "$k" in cuda) cuda="$v" ;; torch) tv="$v" ;; cudaver) cv="$v" ;; sm) sm="$v" ;; name) gname="${v//_/ }" ;;
                 arch) arch="$v" ;; matmul) mm="$v" ;; esac
  done
  local fix="rerun setup with the CUDA 12.6 build of PyTorch, which supports older GPUs such as the RTX 2060 Super (sm_75): export UCM_CUDA_TAG=cu126; bash $SELF setup (it installs a separate venv-cu126; once its GPU check passes, every later phase uses it; LOCAL_WSL.md section 8)"
  if [ "$cuda" != 1 ]; then
    die "PyTorch $tv (CUDA $cv) does not see a GPU. Check 'nvidia-smi' in Ubuntu first$(local_driver_hint). If nvidia-smi works, $fix"
  fi
  case ",$arch," in
    *",$sm,"*) ;;
    *) die "this PyTorch build ($tv, CUDA $cv) has no kernels for this GPU ($gname, $sm); it was built for $arch. Fix: $fix" ;;
  esac
  [ "$mm" = ok ] || die "an fp16 matmul on the GPU did not run ($mm) with PyTorch $tv (CUDA $cv) on $gname ($sm). Fix: $fix"
  say "GPU check: $gname ($sm) is supported by PyTorch $tv (CUDA $cv); fp16 matmul ok"
  if [ "$LOCAL" = 1 ]; then
    local tag; tag="$(cuda_tag)"
    mkdir -p "$STATE"
    if [ "$(cat "$STATE/cuda_tag" 2>/dev/null || true)" != "$tag" ]; then
      printf '%s\n' "$tag" > "$STATE/cuda_tag"
      say "the $tag build is remembered ($STATE/cuda_tag): every later phase uses $VENV"
    fi
    if [ "$tag" != cu128 ] && [ -d "$ROOT/venv-cu128" ]; then
      say "note: $ROOT/venv-cu128 is no longer used; to free its disk space (about 8 GB): rm -rf $ROOT/venv-cu128"
    fi
  fi
}

# ------------------------------------------------------------------ probe, push-probe and plan
probe_dir() { printf '%s/dev-probe-%s' "$PROBES" "$(slug "$(gpu_name)")"; }

phase_probe() {
  need_repo
  need_usd
  set_venv
  [ -x "$PY" ] || [ "$DRY_RUN" = 1 ] || die "no venv at $VENV; run setup on this $HOST first"
  [ "$LOCAL" != 1 ] || check_gpu_local
  check_ram
  local name out arms=()
  name="$(gpu_name)"
  out="$(probe_dir)"
  if [ -n "$ARMS" ]; then
    # PREREG.md Amendment 6: only arm D's training step changed; its variants are timed again and merged into the
    # existing probe.json (ucm.probe refuses without one, or without the Amendment 5 record)
    [ "$ARMS" = D ] || die "--arms takes only D (PREREG.md Amendment 6: re-time arm D); for every arm run probe without --arms"
    [ -f "$out/probe.json" ] || [ "$DRY_RUN" = 1 ] || die "--arms D re-times arm D into this ${HOST}'s probe, but there is none yet ($out/probe.json); run the full probe first: bash $SELF probe"
    arms=(--arms D)
    say "re-timing arm D only on $name -> $out/probe.json (timing probe, not study; the other arms' timings are kept; PREREG.md Amendment 6)"
  else
    say "timing probe on $name -> $out (timing probe, not study; dev data; seconds per step and peak memory only)"
  fi
  in_unified with_ledger "probe-$(slug "$name")" run "$PY" -m ucm.experiments_s1 --timing-probe \
    --config s1 --data "$DEV_DATA" --probe-study-data "$DATA" --out "$out" --seeds 900 --device cuda --amp \
    ${arms[@]+"${arms[@]}"}
  # this pod's probe only, at this pod's price; the plan phase combines the GPU types
  local rc=0 lim=()
  [ "$LOCAL" != 1 ] || lim=(--local)
  ucm_budget plan --probe "$out/probe.json" --price "$name=$USD" --ledger "$LEDGER" ${lim[@]+"${lim[@]}"} \
    --out "$ROOT/plan-$(slug "$name").json" || rc=$?
  if [ "$LOCAL" = 1 ]; then
    say "next: bash $SELF plan (this machine's probe at its electricity price), then send the plan output to the owner"
    return 0
  fi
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
  if [ "$LOCAL" = 1 ]; then plan_local; return $?; fi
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

# plan_local: one GPU type, this machine's probe, its electricity price (PREREG.md Amendment 2), without time and
# budget limits (--local, Amendment 4): the registered steps and the projected hours of every run and of the study
plan_local() {
  need_usd
  [ "${#PRICES[@]}" -eq 0 ] || die "local mode plans this machine's GPU at --usd-per-hour (its electricity cost); --price is for RunPod"
  local name probe rc=0
  name="$(gpu_name)"
  probe="$(probe_dir)/probe.json"
  [ -f "$probe" ] || [ "$DRY_RUN" = 1 ] || die "no probe of this machine yet ($probe); run the probe phase"
  local extra=()
  for p in ${PROBE_ARGS[@]+"${PROBE_ARGS[@]}"}; do extra+=(--probe "$p"); done
  ucm_budget plan --probe "$probe" ${extra[@]+"${extra[@]}"} --price "$name=$USD" --ledger "$LEDGER" --local \
    --out "$PLAN" || rc=$?
  return "$rc"
}

# k1_time_note PLAN_JSON: repeat the plan's warning when A101 projects more than 72 h (Amendment 2, A2.3). Not used
# on the local path any more (Amendment 4: no K1 there); kept for a plan made without --local.
k1_time_note() {
  [ "$DRY_RUN" != 1 ] && [ -f "$1" ] || return 0
  local w
  w="$(cd "$UNIFIED" && PYTHONPATH="$UNIFIED" python3 -c 'import json, sys
from ucm import budget as B
c = (json.load(open(sys.argv[1])).get("chosen") or {})
if ((c.get("a101") or {}).get("k1_time") or {}).get("fires"):
    print(B.k1_time_warning(c))' "$1" 2>/dev/null || true)"
  [ -z "$w" ] || say "$w; send this to the owner before tuning"
}

# ------------------------------------------------------------------ tune
phase_tune() {
  need_repo
  need_usd
  set_venv
  [ "$LOCAL" != 1 ] || check_gpu_local
  local grid=full chosen
  if [ -f "$PLAN" ] && [ -f "$(probe_dir)/probe.json" ] && [ "$(probe_dir)/probe.json" -nt "$PLAN" ]; then
    die "the plan ($PLAN) is older than this $HOST's latest timing probe; run 'bash $SELF plan' first, then tune"
  fi
  if [ -f "$PLAN" ]; then
    grid="$(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])).get("chosen") or {}; print((c.get("tuning") or {}).get("grid") or "full")' "$PLAN")"
    chosen="$(python3 -c 'import json,sys; print((json.load(open(sys.argv[1])).get("chosen") or {}).get("gpu") or "")' "$PLAN")"
    [ -n "$chosen" ] || die "the plan chose no GPU type (the budget does not fit); tell the owner"
    [ "$chosen" = "$(gpu_name)" ] || die "the plan chose '$chosen' but this $HOST has '$(gpu_name)'; tuning and the study run on the chosen type"
  elif [ "$DRY_RUN" != 1 ]; then
    die "no $PLAN; run the plan phase on this $HOST first (it combines the probes of every GPU type)"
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
  local lim=()
  [ "$LOCAL" != 1 ] || lim=(--local)                     # Amendment 4: the fragment gets "local_limits": "none"
  ucm_budget plan --probe "$probe" --price "$name=$USD" --ledger "$LEDGER" ${lim[@]+"${lim[@]}"} \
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

# ------------------------------------------------------------------ bench-read (dev benchmark, not study)
# bench-read: the memory-read benchmark of PREREG.md Amendment 4 on this GPU, after the GPU check: a synthetic int8
# bank of the study size (944,173 x 1024, built on the GPU; never the study data), the s1 query counts (8,192 and
# 2,048), exact fp32 reads against the fp16 pre-search (M 16 and 64): seconds per read (forward + backward) and the
# share of queries whose entries differ. A third of the rows copy another row's key, as in the real banks, and two
# planted groups of 100 and 300 equal keys (larger than M = 64, spread over many pre-search blocks) check the tie
# rule on this GPU: the pre-search must read the lowest entry ids of a group. Do not run it while the study runs
# (it needs the GPU's memory).
BENCH_DIR="$ROOT/bench-read"
phase_bench_read() {
  need_repo
  set_venv
  [ -x "$PY" ] || [ "$DRY_RUN" = 1 ] || die "no venv at $VENV; run setup first"
  [ "$LOCAL" != 1 ] || check_gpu_local
  local name out
  name="$(gpu_name)"
  out="$BENCH_DIR/bench-read-$(slug "$name").json"
  run mkdir -p "$BENCH_DIR"
  say "memory-read benchmark on $name -> $out (dev benchmark, not study; synthetic bank of the study size)"
  if [ "$DRY_RUN" != 1 ] && [ -f "$UNIFIED/experiments/s1/results/$TAG/manifest.json" ]; then
    warn "a study results directory exists ($TAG); make sure the study is not running now (the benchmark needs the GPU's memory)"
  fi
  local rc=0
  in_unified with_ledger bench-read run "$PY" scripts/bench_memory_read.py --device cuda --entries 944173 \
    --dup-frac 0.35 --dup-group 100,300 --queries 8192,2048 --kinds random,near --m 16,64 --repeats 3 \
    --out "$out" || rc=$?
  if [ "$rc" = 0 ]; then say "done: send the lines above (or $out) to the owner"; fi
  return "$rc"
}

# ------------------------------------------------------------------ push (separate temporary clone)
# push_tree SRC DEST BRANCH MESSAGE: commit the contents of SRC at DEST (a path inside the repository) on
# BRANCH (created from the checked-out ref when it does not exist yet) and push it. The study tree on the
# volume is never touched. Fetches use no credential; only the push uses the token, and only to
# https://github.com/...
push_tree() {
  local src="$1" dest="$2" branch="$3" msg="$4"
  if [ "$LOCAL" = 1 ]; then
    [ -n "${GITHUB_TOKEN:-}" ] || die "GITHUB_TOKEN is not set: in this terminal type  read -rs GITHUB_TOKEN; export GITHUB_TOKEN  and paste the token (it is not shown and not saved; never put it in ~/.bashrc; LOCAL_WSL.md section 4)"
  fi
  [ -n "${GITHUB_TOKEN:-}" ] || die "GITHUB_TOKEN is not set: add it as a RunPod secret and expose it to the pod as GITHUB_TOKEN (RUNPOD.md)"
  local remote="${UCM_PUSH_REMOTE:-$REPO_URL}" base="" tmp clone rc=0
  check_github_remote "$remote"
  base="$(cat "$STATE/ref" 2>/dev/null || true)"
  if [ "$DRY_RUN" = 1 ]; then
    say "would push $src to $remote branch $branch at $dest"
    return 0
  fi
  tmp="$(mktemp -d)"
  clone="$tmp/clone"
  push_tree_in "$clone" "$src" "$dest" "$branch" "$msg" "$remote" "$base" || rc=$?
  if [ "${UCM_PUSH_KEEP:-0}" = 1 ]; then say "kept the push clone at $clone"; else rm -rf "$tmp"; fi
  [ "$rc" = 0 ] || die "the push to $branch did not complete (see above). Nothing is lost: the files stay on" \
    "this $HOST. Rerun '$(basename "$SELF") $PHASE' when the internet is back."
}

# remote_branch CLONE BRANCH: prints yes or no; a non-zero return means the remote could not be reached
remote_branch() {
  local rc=0
  GIT_TERMINAL_PROMPT=0 git -C "$1" ls-remote --exit-code --heads origin "refs/heads/$2" >/dev/null 2>&1 || rc=$?
  case "$rc" in
    0) echo yes ;;
    2) echo no ;;
    *) return "$rc" ;;
  esac
}

# push_tree_in CLONE SRC DEST BRANCH MESSAGE REMOTE BASE: the work of push_tree in a temporary clone. A
# network error stops it (after the retries); it never rebuilds an existing branch from the base ref.
push_tree_in() {
  local clone="$1" src="$2" dest="$3" branch="$4" msg="$5" remote="$6" base="$7" exists
  # called as 'push_tree_in ... || rc=$?', where bash ignores set -e: every local step checks itself
  git init --quiet "$clone" && git -C "$clone" remote add origin "$remote" || return 2
  exists="$(net_try "checking for branch $branch" remote_branch "$clone" "$branch")" || return 1
  if [ "$exists" = yes ]; then
    net_try "fetching $branch" env GIT_TERMINAL_PROMPT=0 git -C "$clone" fetch --quiet --depth 1 origin \
      "refs/heads/$branch" || return 1
  else
    [ -n "$base" ] || base="$(git -C "$REPO" rev-parse HEAD 2>/dev/null || true)"
    [ -n "$base" ] || { warn "no base ref to create $branch from (run setup with --ref)"; return 2; }
    net_try "fetching $base to create $branch" env GIT_TERMINAL_PROMPT=0 git -C "$clone" fetch --quiet \
      --depth 1 origin "$base" || return 1
  fi
  git -C "$clone" checkout --quiet -B "$branch" FETCH_HEAD || return 2
  rm -rf "${clone:?}/$dest" && mkdir -p "$clone/$dest" && cp -a "$src/." "$clone/$dest/" || return 2
  git -C "$clone" add -A --force -- "$dest" || return 2
  if git -C "$clone" diff --cached --quiet; then
    say "nothing new to push on $branch"
  else
    git -C "$clone" -c user.name="s1 runpod" -c user.email="s1-runpod@users.noreply.github.com" \
      commit --quiet -m "$msg" || return 2
    net_try "pushing to $branch" gitauth -C "$clone" push --quiet origin "HEAD:refs/heads/$branch" || return 1
    say "pushed to $branch: $dest"
  fi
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
  if [ "$LOCAL" = 1 ]; then
    check_gpu_local
    check_host_drive warn
  fi
  [ -f "$UNIFIED/experiments/s1/FREEZE.md" ] || [ "$DRY_RUN" = 1 ] || \
    die "experiments/s1/FREEZE.md is not in the checked-out ref; merge it, then rerun setup (git pull)"
  if [ -z "${TMUX:-}" ] && [ -z "${STY:-}" ]; then
    if [ "$LOCAL" = 1 ]; then
      say "note: not inside tmux; a closed terminal window stops the study (tmux new -s s1, then rerun)"
    else
      say "note: not inside tmux; a closed web terminal stops the study (tmux new -s s1, then rerun)"
    fi
  fi
  if [ "$LOCAL" = 1 ]; then
    say "local path: if FREEZE.md has \"local_limits\": \"none\" (PREREG.md Amendment 4) every run trains all its steps however long it takes (no time cap, no K1, no budget pause); this takes weeks: look at 'bash $SELF status' once a day"
  fi
  local args=(--config s1 --study --data "$DATA" --out "experiments/s1/results/$TAG" --arms A,B,C,D
              --seeds 101,102,103 --device cuda --amp --ledger "$LEDGER" --usd-per-hour "$USD")
  if [ -n "$BUDGET" ]; then args+=(--budget-usd "$BUDGET"); fi
  if [ "$ACCEPT" = 1 ]; then args+=(--accept-overrun); fi
  if [ -n "${GITHUB_TOKEN:-}" ]; then
    # after every evaluated run: push the small results (no checkpoints); a push error is only a warning.
    # Short retry waits here: the GPU waits meanwhile, and the next run's push sends everything anyway.
    args+=(--after-run-cmd "$(printf '%q ' env "UCM_NET_WAITS=${UCM_AFTER_RUN_NET_WAITS:-10 30}" bash "$SELF" \
      push-results --tag "$TAG")")
  elif [ "$LOCAL" = 1 ]; then
    say "note: GITHUB_TOKEN is not set, so results are not pushed after each run; run push-results later (LOCAL_WSL.md)"
  else
    say "note: GITHUB_TOKEN is not set, so results are not pushed after each run (a Community Cloud pod's disk can be lost with its host; RUNPOD.md)"
  fi
  local rc=0
  in_unified with_ledger study run "$PY" -m ucm.experiments_s1 "${args[@]}" || rc=$?
  case "$rc" in
    0) say "study done: $UNIFIED/experiments/s1/results/$TAG; next: push-results" ;;
    3) say "PAUSED by the budget rule (projected total over budget). Nothing was dropped. Send the status" \
           "output to the owner; resume with --budget-usd <raised> or --accept-overrun only on their decision." ;;
    4) if [ "$LOCAL" = 1 ]; then
         say "STOPPED by contingency K1 at step 1,500 of A101 (see the K1 lines above: which check fired and the" \
             "step count it gives). Do not rerun. Send those lines and 'bash $SELF status' to the owner. The owner" \
             "decides (PREREG.md Amendment 2): the reduced step count on this machine (after the new FREEZE.md is" \
             "committed: setup, then study with a new --tag), or the RunPod path of Amendment 1 (RUNPOD.md)." \
             "Either way A101 starts again from scratch."
       else
         say "STOPPED by contingency K1 at step 1,500 of A101 (see the K1 lines above: which check fired and the" \
             "step count it gives). Do not rerun. Send those lines and 'bash $SCRIPT_DIR/runpod_s1.sh status' to the" \
             "owner; after the owner commits the new FREEZE.md, run setup, then study with a new --tag."
       fi ;;
    130) say "interrupted; rerun the same command to resume" ;;
    *) say "the harness stopped with exit code $rc (see above); rerun to resume after fixing the cause" ;;
  esac
  [ "$DRY_RUN" = 1 ] || push_state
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
  # recorded before the push, so a push that is killed (for example by the harness's timeout) still shows
  if [ "$DRY_RUN" != 1 ]; then mkdir -p "$STATE" && date -u '+%Y-%m-%d %H:%M UTC' > "$STATE/push-pending-$TAG"; fi
  ( push_tree "$src" "unified/experiments/s1/results/$TAG" "s1-results-$TAG" \
    "S1 study results $TAG (no checkpoints)" ) || rc=$?
  [ -z "$stage" ] || rm -rf "$stage"
  if [ "$DRY_RUN" != 1 ]; then
    mkdir -p "$STATE"
    if [ "$rc" = 0 ]; then
      rm -f "$STATE/push-pending-$TAG"
      date -u '+%Y-%m-%d %H:%M UTC' > "$STATE/push-ok-$TAG"
    fi
  fi
  return "$rc"
}

# push_state: one line on whether the study results on this machine are also on GitHub
push_state() {
  if [ -f "$STATE/push-pending-$TAG" ]; then
    say "NOTE: the last push of the results (s1-results-$TAG) did not go through ($(cat "$STATE/push-pending-$TAG"))." \
        "Nothing is lost: the results are on this $HOST. They go up with the push after the next run, or" \
        "run '$(basename "$SELF") push-results' when the internet is back."
  elif [ -f "$STATE/push-ok-$TAG" ]; then
    say "results last pushed to s1-results-$TAG at $(cat "$STATE/push-ok-$TAG")"
  fi
}

# ------------------------------------------------------------------ check-token
# check-token: is GITHUB_TOKEN set, cleanly pasted, accepted by GitHub and allowed to push? The token is never
# printed (only its first 11 characters, which name its type) and is sent only to the GitHub API, from the
# environment inside Python, never on a command line. UCM_GITHUB_API may point at http://127.0.0.1 (tests).
phase_check_token() {
  local tok="${GITHUB_TOKEN:-}" hint
  hint="in this terminal type  read -rs GITHUB_TOKEN; export GITHUB_TOKEN  then paste the token (right-click or Ctrl+Shift+V; nothing is shown while you paste) and press Enter"
  [ -n "$tok" ] || die "GITHUB_TOKEN is not set or empty: $hint"
  local shown="${tok:0:11}"
  shown="${shown//[^[:print:]]/?}"
  say "token starts with $shown... and is ${#tok} characters long"
  local ok=1
  if [[ "$tok" =~ [[:space:][:cntrl:]] ]]; then
    warn "the token contains spaces or control characters (a paste key may have typed one, e.g. ^V): $hint"; ok=0
  fi
  case "$tok" in
    github_pat_*|ghp_*) ;;
    *) warn "the token does not start with github_pat_ (fine-grained token) or ghp_ (classic token); check that you pasted the token itself"; ok=0 ;;
  esac
  local remote="${UCM_PUSH_REMOTE:-$REPO_URL}"
  check_github_remote "$remote"
  local slug="${remote#https://github.com/}"
  slug="${slug%.git}"
  slug="${slug%/}"
  local api="${UCM_GITHUB_API:-https://api.github.com}"
  case "$api" in
    https://api.github.com|http://127.0.0.1:*) ;;
    *) die "UCM_GITHUB_API must be https://api.github.com (the token is sent nowhere else)" ;;
  esac
  if [ "$DRY_RUN" = 1 ]; then
    say "would ask $api whether this token may push to $slug"
    return 0
  fi
  local rc=0
  python3 - "$api" "$slug" <<'PYEOF' || rc=$?
import json, os, sys, urllib.error, urllib.request
api, slug = sys.argv[1], sys.argv[2]
req = urllib.request.Request(f"{api}/repos/{slug}", headers={
    "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"], "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "s1-check-token"})
handlers = [urllib.request.ProxyHandler({})] if api.startswith("http://127.0.0.1:") else []
try:
    with urllib.request.build_opener(*handlers).open(req, timeout=30) as r:
        data = json.load(r)
except urllib.error.HTTPError as e:
    sys.exit({401: 4, 403: 5, 404: 5}.get(e.code, 7))
except (OSError, ValueError):
    sys.exit(6)
sys.exit(0 if (data.get("permissions") or {}).get("push") is True else 3)
PYEOF
  case "$rc" in
    0) if [ "$ok" = 1 ]; then say "token OK: GitHub accepts it and it can push to $slug"
       else say "GitHub accepts the token and it can push to $slug, but see the WARNING above"; fi ;;
    3) die "GitHub accepts the token, but it cannot push to $slug. In the token's settings on GitHub: Repository access must include $slug, and Repository permissions, Contents must be Read and write (LOCAL_WSL.md step 4)" ;;
    4) die "GitHub refuses the token (bad credentials): it is mistyped, revoked or expired. Paste it again ($hint), or make a new token (LOCAL_WSL.md step 4)" ;;
    5) die "GitHub does not let this token see $slug: give the token access to that repository (Repository access, Only select repositories; LOCAL_WSL.md step 4)" ;;
    6) die "could not reach GitHub (no internet?); the token was not checked. Try again when the connection is back" ;;
    *) die "GitHub answered unexpectedly (code $rc); try again in a few minutes" ;;
  esac
}

# ------------------------------------------------------------------ status
phase_status() {
  need_repo
  check_host_drive warn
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
  push_state
  return 0
}

usage() { sed -n '2,/^set -euo pipefail$/p' "$SCRIPT_DIR/runpod_s1.sh" | sed '$d; s/^# \{0,1\}//'; }

main() {
  PHASE="${1:-}"
  [ -n "$PHASE" ] || { usage; exit 2; }
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) DRY_RUN=1 ;;
      --ref) REF="${2:?--ref needs a value}"; shift ;;
      --tag) TAG="${2:?--tag needs a value}"; shift ;;
      --usd-per-hour) USD="${2:?--usd-per-hour needs a value}"; USD_SRC=flag; shift ;;
      --price) PRICES+=("${2:?--price needs NAME=USD}"); shift ;;
      --probe) PROBE_ARGS+=("${2:?--probe needs a path}"); shift ;;
      --arms) ARMS="${2:?--arms needs a value (D)}"; shift ;;
      --budget-usd) BUDGET="${2:?--budget-usd needs a value}"; shift ;;
      --accept-overrun) ACCEPT=1 ;;
      -h|--help) usage; exit 0 ;;
      *) die "unknown option $1 (see --help)" ;;
    esac
    shift
  done
  [[ "$TAG" =~ ^[A-Za-z0-9._-]+$ ]] || die "--tag must be letters, digits, '.', '_' or '-'"
  [ -z "$ARMS" ] || [ "$PHASE" = probe ] || die "--arms applies to the probe phase only (probe --arms D, PREREG.md Amendment 6)"
  case "$PHASE" in -h|--help|help) ;; *) refuse_windows_drive ;; esac
  load_saved_usd
  # local mode: a price given with --usd-per-hour is checked and remembered whatever the phase
  if [ "$LOCAL" = 1 ] && [ "$USD_SRC" = flag ]; then need_usd; fi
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
    check-gpu) check_gpu_local ;;
    check-token) phase_check_token ;;
    bench-read) phase_bench_read ;;
    -h|--help|help) usage ;;
    *) die "unknown phase '$PHASE' (setup | probe | push-probe | plan | tune | push-tune | study | push-results | status | check-gpu | check-token | bench-read)" ;;
  esac
}

# main and exit are parsed together before they run, so a checkout that rewrites this file during setup
# cannot make bash read new text afterwards.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
  exit $?
fi
