"""S1 comparison harness: four learning rules, same architecture, data and budget (owner: S1.2 harness).

Usage::

    python -m ucm.experiments_s1 --config {s1|smoke|tiny} --data DIR --out DIR \\
        --arms A,B,C,D --seeds 900,901,902 [--device cpu|cuda] [--amp] [--study] \\
        [--steps N] [--arm-config FILE] [--eval-profile smoke] [--max-hours H] [--allow-open-gates] \
        [--train-only] [--usd-per-hour X --budget-usd Y [--accept-overrun] --ledger FILE]
    python -m ucm.experiments_s1 --timing-probe --config s1 --data DIR --out runs/dev-probe-<gpu> \
        --seeds 900 --device cuda --amp             # PREREG.md Amendment 1; timing probe, not study

The study itself (``experiments/s1/PREREG.md``)::

    python -m ucm.experiments_s1 --config s1 --study --data data_cache/s1 \\
        --out experiments/s1/results/<tag> --arms A,B,C,D --seeds 101,102,103 --device cuda --amp \\
        [--ledger /workspace/s1/ledger.jsonl] [--usd-per-hour X] [--budget-usd 60] [--accept-overrun]

What it does, in the registered run order (seed-major: A, B, C, D on the
first seed, then the next seed):

1. **Guard (HARD RULE, PREREG.md header and section 9).** ``--config s1``
   needs ``--study``, the seeds exactly {101, 102, 103}, all four arms,
   ``--device cuda``, ``experiments/s1/FREEZE.md`` tracked by git and
   identical to HEAD (``git ls-files --error-unmatch``, ``git diff --quiet
   HEAD``; ignore rules cannot hide it), a clean git tree (changes inside
   ``--out``, which this harness writes, are not counted) and an ``--out``
   that is a new subdirectory of ``experiments/s1/results/`` without
   tracked files (or a study this harness started there, to resume).
   ``--freeze`` is refused with ``--study`` unless it is that FREEZE.md.
   The freeze-json block must hold both hashes and, per arm, an explicit
   ``lr`` (section 9 grid x 0.6) and, for B and C, every tuned rule
   hyperparameter on its grid (``check_frozen_arms``). Before anything is
   written, ``<data>/manifest.json`` must have FREEZE.md's sha256,
   ``small: false`` and ``leakage_ok: true``, and the planned
   ``shared_config_sha256`` must equal FREEZE.md's (``check_study_inputs``).
   Any other config refuses ``--study``, every study seed and every seed
   below 900, and its ``--out`` directory name must start with "dev-".
   Refusals happen before anything is written.
2. **Plans.** One run per (arm, seed). Every arm gets the same preset
   (``ModelConfig.preset`` / ``TrainConfig.preset``), the same data, steps
   and batches. Only the fields PREREG.md section 2 allows differ: ``lr``,
   the rule hyperparameters and the plastic-layer fields (A, B, C:
   ``plastic_eta`` 0; D: 0.05 / 0.95 learnable, gradient through F).
   ``check_budgets`` refuses any other difference. In a study the per-arm
   ``lr`` and rule hyperparameters come from the ``freeze-json`` block of
   FREEZE.md; in development from ``--arm-config`` (same schema) or the
   preset and rule defaults.
3. **Training** with the arm's trainer: A ``train_hybrid.run_backprop``
   (``train_bp.train`` unchanged, plus the batch digest), B ``train_pc``,
   C ``train_ff``, D ``train_hybrid.train``. Resumable: a finished pair is
   skipped, an interrupted one resumes from ``ckpt/last.pt``. A crash
   (non-finite loss) is resumed once from the last regular checkpoint in a
   branch; a second crash within 2,000 steps marks the run ``diverged``
   (PREREG.md section 7.3). The wall-clock cap (section 6:
   ``min(72 h, 3 x W_A)`` with ``W_A`` from A on the first seed whatever
   its status: its training wall-clock, or 72 h when it was capped; never
   updated from a later seed; or ``--max-hours``) stops a run at a step
   boundary with a checkpoint; it is flagged ``capped`` and evaluated there.
4. **Evaluation** of each final checkpoint (a diverged run: its newest
   checkpoint whose evaluation is finite, ``evaluate_planned``) with ``ucm.eval.run``
   (``run_suites`` with the fixed arguments of PREREG.md section 3 for the
   ``s1`` profile), captured per item, plus the adaptation-steps protocol
   of section 3.4 (``adaptation_protocol``), which also gives P10 to P12.
5. **Outputs** in ``--out``::

       manifest.json   git sha, FREEZE.md sha256, config hashes (full and shared), data
                       manifest hashes, environment (torch, CUDA, GPU), start/end times, run statuses
       runs/<arm>-s<seed>/   trainer run directory + harness.json + eval/ (eval.json,
                       metrics.json, qa_predictions.jsonl, items.tsv, adapt_steps.json)
       items.tsv       one row per run, metric and item (numerators / denominators)
       results.tsv     one row per arm x seed x metric
       gates.tsv       gates G1-G5 of section 7.4 (plus item alignment)
       stats.tsv       the primary family: (B, C, D vs A) x P1-P12, paired bootstrap, Holm
       secondary.tsv   descriptive bootstrap (unadjusted): B vs C, secondary metrics
       compute.tsv     seconds per step, peak memory, analytic FLOPs per byte
       decision.json   the decision rule of section 8.2 applied to stats.tsv

   ``results.tsv`` and the statistics are written only when every planned
   run is evaluated (no peeking, section 7.3), and the statistics only when
   every gate is closed (``--allow-open-gates`` overrides that in
   development only).

Statistics (PREREG.md section 7, ``bootstrap_tests``): ``Delta_s`` = metric
of X minus metric of A on seed s, signed so that positive means X is better;
``Delta`` = mean over seeds. 10,000 paired two-level resamples with
``numpy.random.default_rng(20261213)``: each resample draws len(seeds) seeds
with replacement and, independently, the items with replacement (one item
draw for every arm and seed). Ratio metrics are recomputed from summed
numerators and denominators in every resample. RNG order: metrics in the
order P1..P12; per metric first the seed draws of all resamples
(``integers(0, S, (R, S))``), then the item draws in blocks of
``BOOT_CHUNK`` resamples (``integers(0, n, (block, n))``); the three
comparisons share these draws. CI = 95% percentile interval; p = min(1,
2 * min(share <= 0, share >= 0)); Holm over the family at alpha 0.05.
Win: Holm p < 0.05, Delta > SESOI and every Delta_s > 0; Loss: the same
with the opposite sign; Non-inferior: CI low > -SESOI; Equivalent: CI inside
(-SESOI, SESOI); else inconclusive. The secondary analyses use the same
procedure with a fresh ``default_rng(20261213)``, unadjusted.

Development runs (``smoke``, ``tiny``) are labelled "dev/smoke, not study"
in every output file and printed line (trainer ``config.json``, a header
record in ``logs/train.jsonl``, ``logs/moments.jsonl`` and
``eval/qa_predictions.jsonl``, a "label" key in ``eval/eval.json`` and
``eval/metrics.json``); study outputs carry no such label. Not implemented
here (reported by hand, see PREREG.md): the equal-wall-clock analysis of
section 3.5, REPORT.md.

Contingency K2 (PREREG.md section 10, Amendment 2): an arm that runs out of
GPU memory trains with 2, 4 or 8 micro-batches (``ucm.train.micro``: the same
batch and update, gradient accumulation with whole-batch reductions). In a
study the counts come from FREEZE.md's optional ``"micro_batches": {"A": 1,
"B": 1, "C": 1, "D": 2}`` (all four arms, values 1, 2, 4 or 8;
``check_frozen_micro_batches``; missing means 1 for every arm), the same for
all three seeds of an arm. Development runs take ``--micro-batches ARM=N``
(refused with ``--study``). Each run records its count in ``harness.json``
and the trainer manifest ("micro_batches"); the results manifest records the
counts of every arm.

PREREG.md Amendment 6: arm D's training-time backward recomputes the plastic
loop in segments of ``model.config.PLASTIC_CHECKPOINT_SEGMENT`` steps (16)
instead of storing every F_t: the same values and gradients with far less
GPU memory. Like the micro-batch count it is an implementation setting,
in no config and no config hash; the trainer manifest and the results
manifest record it ("plastic_checkpoint"). ``--timing-probe --arms D``
re-times only arm D and merges it into the existing probe.json
(``ucm.probe``).

FREEZE.md holds one fenced code block with the info string ``freeze-json``::

    {"arms": {"A": {"lr": 3.6e-4}, "B": {"lr": 1.8e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05}},
              "C": {"lr": 6e-4, "rule_config": {"theta": 2.0, "rho": 0.5}}, "D": {"lr": 3.6e-4}},
     "data_manifest_sha256": "...", "shared_config_sha256": "...", "steps": 50000}

(both hashes are required in a study, checked before the first run and
again by gates G1 and G2.) PREREG.md Amendment 1 adds, required in a study
(``check_frozen_budget``): "steps" (an integer, a multiple of 1,000,
10,000 <= steps <= 50,000; 20,000 unless the budget rule reduced it),
"gpu" (the GPU name the timing probe recorded; the study refuses any other
GPU, and a resumed study refuses a GPU other than the one it started on),
"usd_per_hour" and "projection" (written by ``python -m ucm.budget plan``:
per-arm seconds per step, overhead, evaluation allowance, budget and
reserve). In a study the budget pause rule is always on: before each run
the harness computes spent + (1 + reserve) x the projected cost of what is
left (``ucm.budget.running_projection``; spent from ``--ledger``, else
FREEZE.md's ``spent_usd`` plus this study's own wall-clock) and stops with
exit code 3 at that run boundary when it exceeds the budget (60 USD, or
``--budget-usd``). Resuming then needs an owner decision: a raised
``--budget-usd`` or ``--accept-overrun``. Nothing is dropped. FREEZE.md's
projection must carry the registered budget (60) and reserve (0.15); the
manifest's ``budget_events`` keeps, across invocations, the registered
budget, every invocation's budget settings, every pause and the K1 check.
Contingency K1 (A1.7) is automatic: while A trains on the first seed, a
watcher reads its train log (step and elapsed_s only); at step 1,500 it
applies ``ucm.budget.k1_decision`` (time: 72 h / 48 h; money: the running
projection) and, when either fires, stops the run at the next step boundary
with a checkpoint, records the decision and the recommended step count in
the manifest (``k1``) and exits with code 4. ``--after-run-cmd CMD`` runs
CMD after each evaluated run (RunPod: push the small results); its errors
only print a warning.

Local path without limits (PREREG.md Amendment 4): FREEZE.md's optional
``"local_limits": "none"`` (``check_frozen_local_limits``; valid only when
FREEZE.md's "gpu" is the local RTX 2060 Super of Amendment 2) switches off,
for that study, the wall-clock cap (every run trains its FREEZE.md steps
however long it takes), contingency K1 and the budget pause rule. The spend
is still computed and logged at every run boundary and recorded in the
manifest's ``budget_events``; resume, the ledger, killed-segment accounting
and ``--after-run-cmd`` are unchanged; ``--budget-usd`` and
``--accept-overrun`` have no effect there. Without the field (the RunPod path
of Amendment 1) everything is as described above.

``--timing-probe`` (Amendment 1) runs ``ucm.probe`` instead of the harness:
with ``--config s1`` it times every arm on the s1 and smoke presets, with a
single dev seed >= 900 and an ``--out`` named ``dev-probe-*``; it refuses
``--study`` and records seconds per step and peak memory only (no loss, no
evaluation). ``--train-only`` (development) trains and skips evaluation and
statistics (the tuning queue, ``ucm.tune``).

``--arm-config`` files use the same schema. ``--plan-only`` (with
``--arm-config`` holding the selected values) prints the budget,
``shared_config_sha256`` and every run's ``config_sha256`` for FREEZE.md;
it trains, evaluates and writes nothing. It and ``--timing-probe`` are the
only calls that accept ``--config s1`` without ``--study``.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as _dt
import hashlib
import io
import json
import math
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Sequence

import numpy as np

from .train import local_rules as LR
from .train import train_bp as TB
from .train import train_hybrid as TH

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    from .model.config import ModelConfig

# --------------------------------------------------------------------------- registered constants

DEV_LABEL = LR.DEV_LABEL
STUDY_LABEL = "study"
STUDY_SEEDS = LR.STUDY_SEEDS
DEV_SEED_MIN = LR.DEV_SEED_MIN
ARMS = ("A", "B", "C", "D")
ARM_RULES = {"A": "bp", "B": "pc", "C": "ff", "D": "hybrid"}
CONFIGS = ("tiny", "smoke", "s1")
STUDY_CONFIG = "s1"
UNIFIED_DIR = Path(__file__).resolve().parents[1]
FREEZE_PATH = LR.FREEZE_PATH

#: Plastic-layer fields of arms A, B and C (PREREG.md section 2): the layer computes tanh(W_slow pre).
PLASTIC_OFF = {"plastic_eta": 0.0, "plastic_lambda": 0.95, "plastic_learnable": False,
               "plastic_grad_through_F": False}

#: Model fields that may differ between arms (PREREG.md section 2). ``plastic`` (the layer
#: exists) is not one of them: it is True in every arm and stays in the shared config (gate G2).
ARM_MODEL_FIELDS = ("plastic_eta", "plastic_lambda", "plastic_learnable", "plastic_grad_through_F")

#: Train fields that may differ between arms (``lr``) or runs (``seed``, ``name``).
ARM_TRAIN_FIELDS = ("lr",)
RUN_TRAIN_FIELDS = ("seed", "name")

#: Study bookkeeping (PREREG.md section 6): every checkpoint kept for the equal-wall-clock analysis.
STUDY_CKPT_EVERY = 2500
STUDY_KEEP_CKPTS = 21

#: Statistics (PREREG.md section 7.2).
BOOT_RESAMPLES = 10_000
BOOT_SEED = 20261213
BOOT_CHUNK = 250
ALPHA = 0.05

#: Wall-clock cap (PREREG.md section 6).
CAP_HOURS = 72.0
CAP_FACTOR_OF_A = 3.0

#: Divergence rule (PREREG.md section 7.3).
DIVERGE_WINDOW = 2000

LN2 = math.log(2.0)


@dataclass(frozen=True)
class MetricSpec:
    """One metric. ``kind`` says how the value comes from the summed item
    columns (``metric_value``); ``better`` is "lower" or "higher"; ``sesoi``
    is the smallest effect of interest (None for descriptive metrics)."""

    id: str
    kind: str
    better: str
    sesoi: float | None
    desc: str


#: Primary metrics P1-P12 (PREREG.md section 3.1 and 7.1).
PRIMARY = (
    MetricSpec("P1", "bpb", "lower", 0.02, "val bits per byte (item: 4096-byte block of one row)"),
    MetricSpec("P2", "rate", "higher", 0.02, "QA accuracy, learned parse, train memory (item: question)"),
    MetricSpec("P3", "rate", "higher", 0.03, "effective abstention precision, learned parse"),
    MetricSpec("P4", "rate", "higher", 0.03, "effective abstention recall, learned parse"),
    MetricSpec("P5", "rmse_ratio", "lower", 0.05, "physics position RMSE / constant velocity, h=1 (item: episode)"),
    MetricSpec("P6", "rmse_ratio", "lower", 0.05, "physics ratio to constant velocity, h=5"),
    MetricSpec("P7", "rmse_ratio", "lower", 0.05, "physics ratio to constant velocity, h=20"),
    MetricSpec("P8", "bpb", "lower", 0.02, "AdaptBPB(0) (item: adaptation article)"),
    MetricSpec("P9", "bpb", "lower", 0.02, "AdaptBPB(16)"),
    MetricSpec("P10", "rate", "higher", 0.02, "adaptation QA after memory writes, learned parse"),
    MetricSpec("P11", "bpb_diff", "lower", 0.02, "forgetting: val bpb after - before (item: 4096-byte block)"),
    MetricSpec("P12", "rate_diff", "lower", 0.02, "forgetting: reference QA accuracy before - after"),
)

#: Secondary metrics with items (descriptive, PREREG.md section 3.5).
SECONDARY = (
    MetricSpec("S_test_bpb", "bpb", "lower", None, "test-split bpb (robustness check of P1)"),
    MetricSpec("S_qa_template", "rate", "higher", None, "QA accuracy, template (oracle) parse, train memory"),
    MetricSpec("S_qa_learned_open_book", "rate", "higher", None, "QA accuracy, learned parse, open-book memory"),
    MetricSpec("S_phys_h10", "rmse_ratio", "lower", None, "physics ratio to constant velocity, h=10"),
    MetricSpec("S_phys_h25", "rmse_ratio", "lower", None, "physics ratio to constant velocity, h=25"),
    MetricSpec("S_phys_h50", "rmse_ratio", "lower", None, "physics ratio to constant velocity, h=50"),
    MetricSpec("S_adapt_bpb_N128", "bpb", "lower", None, "AdaptBPB(128)"),
    MetricSpec("S_bpb_fresh_N0", "bpb", "lower", None, "second halves from a fresh state, N=0"),
    MetricSpec("S_bpb_fresh_N16", "bpb", "lower", None, "second halves from a fresh state, N=16"),
    MetricSpec("S_bpb_fresh_N128", "bpb", "lower", None, "second halves from a fresh state, N=128"),
    MetricSpec("S_P10_after_N16", "rate", "higher", None, "P10 after 16 adaptation steps"),
)
METRICS = {m.id: m for m in PRIMARY + SECONDARY}
PHYS_HORIZONS = {"P5": 1, "P6": 5, "P7": 20, "S_phys_h10": 10, "S_phys_h25": 25, "S_phys_h50": 50}

#: Decision layers (PREREG.md section 8.2).
LAYER_F_WIN = ("P8", "P9", "P10")
LAYER_F_NONINF = ("P1", "P2", "P3", "P4", "P5", "P6", "P7", "P11", "P12")


@dataclass(frozen=True)
class EvalProfile:
    """Arguments of the evaluation (PREREG.md sections 3 and 3.4 for "s1").

    max_bytes: val bytes of P1; episodes / warmup / horizons: physics;
    max_items: QA, edit and adaptation sample size (None = full sets);
    ref_items: reference questions per kind (P12); adapt_article_bytes,
    adapt_rows, adapt_seq_patches, adapt_n (N values; P8 = N[0], P9 = N[1]):
    adaptation protocol; forget_bytes / rows: P11; test_bytes: secondary
    test-split bpb; chunk_patches and chunks_per_item: the P1/P11 item is
    ``chunks_per_item`` chunks of one row."""

    name: str
    max_bytes: int
    episodes: int
    warmup: int
    horizons: str
    max_items: int | None
    ref_items: int
    adapt_article_bytes: int = 8192
    adapt_rows: int = 8
    adapt_seq_patches: int = 64
    adapt_n: tuple[int, int, int] = (0, 16, 128)
    forget_bytes: int = 500_000
    forget_rows: int = 8
    test_bytes: int = 2_000_000
    bpb_rows: int = 8
    chunk_patches: int = 128
    chunks_per_item: int = 8
    unigram_train_bytes: int = 2_000_000
    min_article_patches: int = 8
    calibration_items: int = 400

    def eval_argv(self, ckpt: Path, data: Path, out: Path, device: str, amp: bool) -> list[str]:
        """Command-line arguments of ``ucm.eval.run`` for this profile."""
        argv = ["--ckpt", str(ckpt), "--data", str(data), "--out", str(out), "--device", device, "--seed", "0",
                "--max-bytes", str(self.max_bytes), "--episodes", str(self.episodes), "--warmup", str(self.warmup),
                "--horizons", self.horizons, "--parse", "template,learned", "--conditions", "train,open_book",
                "--unigram-train-bytes", str(self.unigram_train_bytes)]
        if self.max_items is not None:
            argv += ["--max-items", str(self.max_items)]
        if amp:
            argv.append("--amp")
        return argv


PROFILES = {
    "s1": EvalProfile("s1", max_bytes=2_000_000, episodes=512, warmup=8, horizons="1,5,10,20,25,50",
                      max_items=None, ref_items=400),
    "smoke": EvalProfile("smoke", max_bytes=200_000, episodes=64, warmup=8, horizons="1,5,10,20,25,50",
                         max_items=200, ref_items=100, forget_bytes=100_000, test_bytes=200_000,
                         unigram_train_bytes=200_000),
    "tiny": EvalProfile("tiny", max_bytes=4096, episodes=4, warmup=2, horizons="1,5,20", max_items=12,
                        ref_items=6, adapt_article_bytes=512, adapt_rows=2, adapt_seq_patches=4, adapt_n=(0, 1, 2),
                        forget_bytes=2048, forget_rows=2, test_bytes=2048, bpb_rows=2, chunk_patches=4,
                        chunks_per_item=2, unigram_train_bytes=2048, min_article_patches=4, calibration_items=40),
}


# --------------------------------------------------------------------------- small helpers

def utc_now() -> str:
    """Current UTC time, ISO-8601 with seconds."""
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def canonical_sha256(obj: Any) -> str:
    """sha256 of the canonical JSON of ``obj`` (sorted keys, separators "," ":")."""
    text = json.dumps(TB._jsonable(obj), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str | None:
    """Hex sha256 of a file, None when it does not exist."""
    if not Path(path).exists():
        return None
    return TB._sha256_file(Path(path))


def read_json(path: Path) -> dict[str, Any]:
    """JSON object of ``path`` ({} when missing or unreadable)."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return d if isinstance(d, dict) else {}


def write_json(path: Path, obj: Any) -> None:
    """Write ``obj`` as sorted, indented JSON atomically (NaN becomes null)."""
    TB._atomic_write_text(Path(path), json.dumps(TB._jsonable(obj), sort_keys=True, indent=2) + "\n")


def parse_seeds(text: str) -> list[int]:
    """"101,102,103" or "900-902" (or a mix) -> sorted unique list; raises ValueError on a repeat."""
    out: list[int] = []
    for part in [p.strip() for p in str(text).split(",") if p.strip()]:
        if re.fullmatch(r"\d+-\d+", part):
            a, b = (int(x) for x in part.split("-"))
            out += list(range(a, b + 1))
        elif re.fullmatch(r"\d+", part):
            out.append(int(part))
        else:
            raise ValueError(f"bad seed {part!r}")
    if len(set(out)) != len(out):
        raise ValueError(f"seed listed twice in {text!r}")
    if not out:
        raise ValueError("no seeds given")
    return sorted(out)


def parse_arms(text: str) -> list[str]:
    """"A,B,C,D" -> arms in registered order; raises ValueError on an unknown or repeated arm."""
    arms = [a.strip().upper() for a in str(text).split(",") if a.strip()]
    bad = [a for a in arms if a not in ARMS]
    if bad or not arms or len(set(arms)) != len(arms):
        raise ValueError(f"--arms must list distinct arms of {ARMS}, got {text!r}")
    return [a for a in ARMS if a in arms]


def git_state(out_dir: Path | None = None, repo_dir: Path = UNIFIED_DIR) -> dict[str, Any]:
    """Read-only git facts: {"sha", "dirty" (any change), "dirty_outside_out"
    (a change outside ``out_dir``; None when git is unavailable), "changes"
    (up to 20 changed paths outside ``out_dir``)}. Never changes git state."""
    base = TB.git_info(repo_dir)
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")

    def run(*args: str) -> str | None:
        try:
            res = subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, text=True, timeout=30,
                                 env=env, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return res.stdout if res.returncode == 0 else None

    top = run("rev-parse", "--show-toplevel")
    status = run("status", "--porcelain=v1", "-z", "--untracked-files=all")
    if base["sha"] == "unknown" or top is None or status is None:
        return {"sha": base["sha"], "dirty": base["dirty"], "dirty_outside_out": None, "changes": []}
    root = Path(top.strip())
    out_abs = Path(out_dir).resolve() if out_dir is not None else None
    entries = status.split("\0")
    changes: list[str] = []
    i = 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4:
            continue
        code, path = e[:2], e[3:]
        if "R" in code or "C" in code:
            i += 1  # the source path of a rename or copy follows
        p = (root / path).resolve()
        if out_abs is not None and (p == out_abs or out_abs in p.parents):
            continue
        changes.append(path)
    return {"sha": base["sha"], "dirty": bool(status.strip("\0").strip()), "dirty_outside_out": bool(changes),
            "changes": changes[:20]}


def read_freeze(path: Path) -> tuple[str | None, dict[str, Any]]:
    """(sha256 of FREEZE.md, its ``freeze-json`` block) or (None, {}) when the file is missing.
    Raises ValueError when the block is missing or not a JSON object."""
    path = Path(path)
    if not path.exists():
        return None, {}
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^```freeze-json[ \t]*\n(.*?)^```", text, flags=re.S | re.M)
    if not m:
        raise ValueError(f"{path} has no ```freeze-json block")
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: freeze-json block is not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: freeze-json block must be a JSON object")
    return sha256_file(path), data


def environment(device: str, amp: bool) -> dict[str, Any]:
    """Python, torch, numpy, CUDA and GPU facts for the manifest."""
    import torch

    cuda = torch.cuda.is_available()
    return {"python": platform.python_version(), "platform": platform.platform(), "torch": torch.__version__,
            "numpy": np.__version__, "cuda_available": cuda, "cuda_version": torch.version.cuda,
            "gpu_name": torch.cuda.get_device_name(0) if cuda else None, "device": device,
            "amp": "fp16" if amp and device == "cuda" else "none"}


# --------------------------------------------------------------------------- guard (HARD RULE)

#: Tuning grids of PREREG.md section 9 (the lr values are the smoke grid; the study uses lr * LR_TRANSFER).
STUDY_GRIDS: dict[str, dict[str, tuple]] = {
    "A": {"lr": (3e-4, 6e-4, 1e-3, 2e-3)},
    "B": {"lr": (3e-4, 1e-3), "inference_iters": (4, 8, 16), "state_lr": (0.05, 0.2)},
    "C": {"lr": (3e-4, 1e-3, 3e-3), "theta": (1.0, 2.0), "rho": (0.25, 0.5)},
    "D": {"lr": (3e-4, 6e-4, 1e-3, 2e-3)},
}
#: ``lr_s1 = lr_smoke * 0.6`` (PREREG.md section 9, "Transfer to s1").
LR_TRANSFER = 0.6
#: Registered fixed (not tuned) settings of the rules (PREREG.md section 2).
FIXED_RULE_SETTINGS = {"B": {"step_control": "backtrack"}}


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess | None:
    """``git -C repo_dir args`` (read-only uses only), or None when git cannot run."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        return subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, text=True, timeout=30,
                              env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def freeze_uncommitted(path: Path) -> str | None:
    """None when ``path`` is tracked by git and identical to HEAD; else the reason.
    Uses ``git ls-files --error-unmatch`` and ``git diff --quiet HEAD --``, which
    ignore rules (``.gitignore``) cannot affect. Never changes git state."""
    path = Path(path).resolve()
    repo = path.parent
    res = _git(repo, "ls-files", "--error-unmatch", "--", path.name)
    if res is None:
        return "git is not available"
    if res.returncode != 0:
        return "it is not tracked by git (commit it first)"
    res = _git(repo, "diff", "--quiet", "HEAD", "--", path.name)
    if res is None or res.returncode not in (0, 1):
        return "git diff failed"
    if res.returncode == 1:
        return "it differs from the committed version"
    return None


def study_results_root(freeze_path: Path | None = None) -> Path:
    """``experiments/s1/results`` (next to FREEZE.md)."""
    return Path(freeze_path if freeze_path is not None else FREEZE_PATH).resolve().parent / "results"


def check_study_out(out_dir: Path, freeze_path: Path | None = None) -> None:
    """Refuse a study ``--out`` that is not a new subdirectory of
    ``experiments/s1/results/`` (PREREG.md section 13): it must lie strictly
    below that directory, hold no file tracked by git, and be missing, empty
    (``.gitignore`` of this harness allowed) or a study this harness started
    (``manifest.json`` with "study": true, so an interrupted study resumes).
    The harness ignores changes inside ``--out`` in its clean-tree check and
    writes a ``.gitignore`` there, so a wider ``--out`` could hide changes."""
    root = study_results_root(freeze_path)
    out = Path(out_dir).resolve()
    if root not in out.parents:
        raise LR.HardRuleError(f"the study writes to a new subdirectory of {root} (PREREG.md section 13), got "
                               f"--out {out_dir}")
    if out.exists():
        if not out.is_dir():
            raise LR.HardRuleError(f"--out {out_dir} exists and is not a directory")
        res = _git(root, "ls-files", "--", str(out))
        if res is None or res.returncode != 0:
            raise LR.HardRuleError("the study needs git to check --out for tracked files")
        if res.stdout.strip():
            raise LR.HardRuleError(f"--out {out_dir} holds files tracked by git; use a new subdirectory of {root}")
        names = {p.name for p in out.iterdir()}
        if names - {".gitignore"} and read_json(out / "manifest.json").get("study") is not True:
            raise LR.HardRuleError(f"--out {out_dir} is not empty and holds no study started by this harness; use "
                                   f"a new subdirectory of {root}")


def _on_grid(value: Any, grid: Sequence[float], factor: float = 1.0) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return any(math.isclose(v, g * factor, rel_tol=1e-6, abs_tol=0.0) for g in grid)


def check_frozen_arms(arms: Mapping[str, Any]) -> None:
    """Study mode: every arm of FREEZE.md's ``arms`` has an explicit ``lr`` on
    its PREREG.md section 9 grid times ``LR_TRANSFER``; B and C give every
    tuned rule hyperparameter (on its grid) and nothing else may differ from
    the registered rule settings; A and D have no rule hyperparameters (D's
    plastic settings are the registered ones). Raises ``HardRuleError``."""
    for arm in ARMS:
        p = dict(arms.get(arm) or {})
        grid = STUDY_GRIDS[arm]
        if "lr" not in p:
            raise LR.HardRuleError(f"FREEZE.md arm {arm}: \"lr\" is required in the study (PREREG.md section 9)")
        if not _on_grid(p["lr"], grid["lr"], LR_TRANSFER):
            raise LR.HardRuleError(f"FREEZE.md arm {arm}: lr {p['lr']} is not a grid value x {LR_TRANSFER} "
                                   f"({[g * LR_TRANSFER for g in grid['lr']]}, PREREG.md section 9)")
        rc = dict(p.get("rule_config") or {})
        tuned = [k for k in grid if k != "lr"]
        if arm in ("A", "D"):
            if arm == "A" and rc:
                raise LR.HardRuleError("FREEZE.md arm A: backprop has no rule hyperparameters")
            if arm == "D" and not TH.HybridConfig.from_dict({**TH.HybridConfig().to_dict(), **rc}).registered():
                raise LR.HardRuleError(f"FREEZE.md arm D: the plastic settings must be the registered ones, got {rc}")
            continue
        missing = [k for k in tuned if k not in rc]
        if missing:
            raise LR.HardRuleError(f"FREEZE.md arm {arm}: rule_config needs {missing} (PREREG.md section 9)")
        for k in tuned:
            if not _on_grid(rc[k], grid[k]):
                raise LR.HardRuleError(f"FREEZE.md arm {arm}: {k} {rc[k]} is not on the grid {list(grid[k])}")
        full = _rule_config(arm, rc)
        if arm == "B":
            for k, v in FIXED_RULE_SETTINGS["B"].items():
                if full.get(k) != v:
                    raise LR.HardRuleError(f"FREEZE.md arm B: {k} is registered as {v!r} (fixed, not tuned), got "
                                           f"{full.get(k)!r}")
        if arm == "C":
            from .train.train_ff import FFConfig
            if not FFConfig.from_dict(full).registered():
                raise LR.HardRuleError(f"FREEZE.md arm C: the negatives must be the registered ones, got {rc}")


def check_frozen_budget(freeze: Mapping[str, Any]) -> None:
    """Study mode (PREREG.md Amendment 1): FREEZE.md's freeze-json block has
    "steps" (``ucm.budget.check_steps``: integer, multiple of 1,000, 10,000 to
    50,000), "gpu" (the probed GPU name), "usd_per_hour" (> 0) and
    "projection" with seconds per step for every arm, the registered budget
    (``budget_usd`` 60) and reserve (0.15) and an evaluation allowance > 0. A
    higher budget is possible only through the recorded ``--budget-usd`` or
    ``--accept-overrun`` (owner decisions). Raises ``HardRuleError``."""
    from . import budget as BU

    try:
        BU.check_steps(freeze.get("steps"))
    except ValueError as exc:
        raise LR.HardRuleError(f"FREEZE.md \"steps\": {exc} (PREREG.md Amendment 1)") from exc
    gpu = freeze.get("gpu")
    if not (isinstance(gpu, str) and gpu.strip()):
        raise LR.HardRuleError("FREEZE.md needs \"gpu\", the GPU name recorded by the timing probe (PREREG.md "
                               "Amendment 1, one GPU type)")
    rate = freeze.get("usd_per_hour")
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not (math.isfinite(rate) and rate > 0):
        raise LR.HardRuleError(f"FREEZE.md needs \"usd_per_hour\" > 0 (PREREG.md Amendment 1), got {rate!r}")
    proj = freeze.get("projection")
    sps = proj.get("s_per_step") if isinstance(proj, dict) else None
    if not isinstance(sps, dict) or any(not isinstance(sps.get(a), (int, float)) or not sps[a] > 0 for a in ARMS):
        raise LR.HardRuleError("FREEZE.md needs \"projection\" with \"s_per_step\" > 0 for A, B, C and D "
                               "(python -m ucm.budget plan; PREREG.md Amendment 1)")
    for key, want in (("budget_usd", BU.BUDGET_USD), ("reserve", BU.RESERVE)):
        got = proj.get(key)
        if isinstance(got, bool) or not isinstance(got, (int, float)) or not math.isclose(float(got), want,
                                                                                         rel_tol=0, abs_tol=1e-9):
            raise LR.HardRuleError(f"FREEZE.md projection \"{key}\" must be the registered {want:g}, got {got!r} "
                                   f"(PREREG.md Amendment 1; a raised budget is an owner decision given to the "
                                   f"harness with --budget-usd or --accept-overrun, which the manifest records)")
    ev = proj.get("eval_hours_per_run")
    if isinstance(ev, bool) or not isinstance(ev, (int, float)) or not (math.isfinite(ev) and ev > 0):
        raise LR.HardRuleError(f"FREEZE.md projection \"eval_hours_per_run\" must be > 0, got {ev!r} "
                               f"(PREREG.md Amendment 1, A1.4)")


def check_frozen_local_limits(freeze: Mapping[str, Any]) -> bool:
    """PREREG.md Amendment 4: FREEZE.md's optional ``"local_limits"``. The only
    value is "none" (the local path without time and budget limits: no
    wall-clock cap, no contingency K1, no budget pause), and it is valid only
    with the local GPU type of Amendment 2 (FREEZE.md "gpu" the RTX 2060
    Super). Returns True when it is set; False when the key is missing (the
    RunPod path, limits as before); raises ``HardRuleError`` otherwise."""
    from . import budget as BU

    if BU.LOCAL_LIMITS_KEY not in freeze:
        return False
    value = freeze[BU.LOCAL_LIMITS_KEY]
    if value != BU.LOCAL_LIMITS_NONE:
        raise LR.HardRuleError(f"FREEZE.md \"{BU.LOCAL_LIMITS_KEY}\" must be \"{BU.LOCAL_LIMITS_NONE}\" (PREREG.md "
                               f"Amendment 4), got {value!r}")
    if not BU.is_local_gpu(freeze.get("gpu")):
        raise LR.HardRuleError(f"FREEZE.md \"{BU.LOCAL_LIMITS_KEY}\": \"none\" is valid only on the local GPU path of "
                               f"Amendment 2 (the RTX 2060 Super); FREEZE.md \"gpu\" is {freeze.get('gpu')!r}. The "
                               f"RunPod path keeps its wall-clock cap, K1 and budget rule (PREREG.md Amendment 4)")
    return True


def check_frozen_micro_batches(freeze: Mapping[str, Any]) -> dict[str, int]:
    """Contingency K2 in a study (PREREG.md section 10, Amendment 2): FREEZE.md's
    optional ``"micro_batches"`` is {"A": n, "B": n, "C": n, "D": n} with every
    arm given and n in 1, 2, 4, 8 (the smallest count the timing probe found
    to fit; used for all three seeds of the arm). Missing: 1 for every arm.
    Returns {arm: n}; raises ``HardRuleError``."""
    from .train.micro import MICRO_BATCHES

    if "micro_batches" not in freeze:
        return {a: 1 for a in ARMS}
    mb = freeze["micro_batches"]
    if not isinstance(mb, dict) or set(mb) != set(ARMS):
        raise LR.HardRuleError(f"FREEZE.md \"micro_batches\" must give every arm A, B, C and D (contingency K2, "
                               f"Amendment 2), got {mb!r}")
    for a in ARMS:
        n = mb[a]
        if isinstance(n, bool) or not isinstance(n, int) or n not in MICRO_BATCHES:
            raise LR.HardRuleError(f"FREEZE.md \"micro_batches\" of arm {a} must be one of {list(MICRO_BATCHES)} "
                                   f"(PREREG.md section 10, K2), got {n!r}")
    return {a: int(mb[a]) for a in ARMS}


def parse_micro_batches(items: Sequence[str] | None) -> dict[str, int]:
    """``--micro-batches`` values ("A=2", "B=2,D=4"; development only) as {arm: n}."""
    from .train.micro import check_micro_batches

    out: dict[str, int] = {}
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            arm, sep, val = part.partition("=")
            arm = arm.strip().upper()
            if not sep or arm not in ARMS:
                raise ValueError(f"--micro-batches takes ARM=N with ARM in {list(ARMS)}, got {part!r}")
            try:
                out[arm] = check_micro_batches(int(val))
            except ValueError as exc:
                raise ValueError(f"--micro-batches {part}: {exc}") from exc
    return out


def _gpu_key(name: Any) -> str:
    return " ".join(str(name or "").lower().split())


def check_study_gpu(freeze: Mapping[str, Any], gpu_name: str | None, started_on: str | None) -> None:
    """One GPU type (PREREG.md section 6, Amendment 1): the study runs only on
    the GPU recorded in FREEZE.md ("gpu"), and a resumed study only on the
    GPU it started on. Raises ``HardRuleError``."""
    want = freeze.get("gpu")
    if want and _gpu_key(gpu_name) != _gpu_key(want):
        raise LR.HardRuleError(f"this GPU is {gpu_name!r}; FREEZE.md records {want!r}. The study runs on that one "
                               f"GPU type only (PREREG.md section 6, Amendment 1)")
    if started_on and _gpu_key(gpu_name) != _gpu_key(started_on):
        raise LR.HardRuleError(f"this study started on {started_on!r}; this GPU is {gpu_name!r}. Runs are never "
                               f"split across GPU types (PREREG.md section 6)")


def check_study_inputs(freeze: Mapping[str, Any], data_dir: Path, plans: Sequence["RunPlan"]) -> None:
    """Study mode, before anything is written: ``<data>/manifest.json`` has the
    sha256 recorded in FREEZE.md, ``small: false`` and ``leakage_ok: true``
    (PREREG.md section 4), and the planned runs' ``shared_config_sha256``
    equals FREEZE.md's (gates G1 and G2 checked up front). Raises ``HardRuleError``."""
    path = Path(data_dir) / "manifest.json"
    if not path.exists():
        raise LR.HardRuleError(f"the study data has no {path} (python -m ucm.data.prepare, PREREG.md section 4)")
    got = sha256_file(path)
    if got != freeze.get("data_manifest_sha256"):
        raise LR.HardRuleError(f"{path} has sha256 {got}; FREEZE.md records {freeze.get('data_manifest_sha256')} "
                               f"(gate G1, PREREG.md section 4)")
    man = read_json(path)
    steps = man.get("steps") if isinstance(man.get("steps"), dict) else {}
    leak = steps.get("leakage_ok", man.get("leakage_ok"))
    if man.get("small") is not False:
        raise LR.HardRuleError(f"{path}: the study needs the full data set (small: false), got small: "
                               f"{man.get('small')!r}")
    if leak is not True:
        raise LR.HardRuleError(f"{path}: the study needs leakage_ok: true, got {leak!r}")
    shared = {shared_config_sha256(p.config_dict()) for p in plans}
    if shared != {freeze.get("shared_config_sha256")}:
        raise LR.HardRuleError(f"the planned shared_config_sha256 {sorted(shared)} differs from FREEZE.md "
                               f"{freeze.get('shared_config_sha256')} (gate G2, PREREG.md section 7.4)")


def check_request(config: str, arms: Sequence[str], seeds: Sequence[int], study: bool, out_dir: Path,
                  device: str = "cpu", git: Mapping[str, Any] | None = None,
                  freeze_path: Path | None = None) -> dict[str, Any]:
    """Enforce the HARD RULE of PREREG.md before anything is written.

    ``--config s1``: needs ``study``, seeds exactly ``STUDY_SEEDS``, all
    four arms, device "cuda", ``FREEZE_PATH`` (``freeze_path``, when given,
    must be that file) committed and unmodified, a study ``out_dir``
    (``check_study_out``), a clean git tree outside ``out_dir``, and a
    freeze-json block with both hashes and valid arm parameters
    (``check_frozen_arms``). Any other config: refuses ``study``, study seeds, seeds
    below 900, and an ``out_dir`` whose name does not start with "dev-".
    Returns {"label", "study", "freeze_sha256", "freeze"}; raises
    ``local_rules.HardRuleError`` (a ValueError)."""
    if config not in CONFIGS:
        raise ValueError(f"--config must be one of {CONFIGS}, got {config!r}")
    seeds = [int(s) for s in seeds]
    if config == STUDY_CONFIG:
        if not study:
            raise LR.HardRuleError("--config s1 is the study config; it runs only with --study (PREREG.md HARD "
                                   "RULE). Development uses --config smoke or tiny with dev seeds >= 900")
        if sorted(seeds) != sorted(STUDY_SEEDS):
            raise LR.HardRuleError(f"--config s1 runs exactly the study seeds {list(STUDY_SEEDS)} (PREREG.md "
                                   f"section 5), got {seeds}")
        if list(arms) != list(ARMS):
            raise LR.HardRuleError(f"the study runs all arms {list(ARMS)}, got {list(arms)}")
        if device != "cuda":
            raise LR.HardRuleError("the study runs on one GPU type (--device cuda, PREREG.md section 6)")
        fpath = Path(FREEZE_PATH)
        if freeze_path is not None and Path(freeze_path).resolve() != fpath.resolve():
            raise LR.HardRuleError(f"--freeze {freeze_path} is refused with --study: the study reads FREEZE.md from "
                                   f"{fpath} only (PREREG.md section 9)")
        sha, freeze = read_freeze(fpath)
        if sha is None:
            raise LR.HardRuleError(f"--study needs {fpath} (committed after tuning, PREREG.md section 9)")
        check_study_out(out_dir, fpath)
        why = freeze_uncommitted(fpath)
        if why:
            raise LR.HardRuleError(f"--study needs {fpath} committed and unmodified (PREREG.md section 9): {why}")
        g = dict(git) if git is not None else git_state(out_dir)
        if g.get("dirty_outside_out") is not False:
            raise LR.HardRuleError("--study needs a clean git tree (PREREG.md section 9); changes: "
                                   f"{g.get('changes') or 'git unavailable'}")
        if not isinstance(freeze.get("arms"), dict) or set(freeze["arms"]) != set(ARMS):
            raise LR.HardRuleError(f"{fpath}: the freeze-json block needs \"arms\" with A, B, C and D")
        for key in ("data_manifest_sha256", "shared_config_sha256"):
            if not (isinstance(freeze.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", freeze[key])):
                raise LR.HardRuleError(f"{fpath}: the freeze-json block needs \"{key}\" (a sha256 hex string; "
                                       f"gates G1 and G2, PREREG.md sections 7.4 and 9)")
        check_frozen_arms(freeze["arms"])
        check_frozen_budget(freeze)
        check_frozen_micro_batches(freeze)
        check_frozen_local_limits(freeze)
        return {"label": STUDY_LABEL, "study": True, "freeze_sha256": sha, "freeze": freeze}
    if study:
        raise LR.HardRuleError(f"--study applies to --config s1 only (got --config {config})")
    bad = [s for s in seeds if s in STUDY_SEEDS]
    if bad:
        raise LR.HardRuleError(f"seed(s) {bad} are study seeds; they run only with --config s1 --study "
                               f"(PREREG.md HARD RULE)")
    low = [s for s in seeds if s < DEV_SEED_MIN]
    if low:
        raise LR.HardRuleError(f"seed(s) {low} are below {DEV_SEED_MIN}; development uses dev seeds >= "
                               f"{DEV_SEED_MIN} (PREREG.md section 5)")
    if not Path(out_dir).name.startswith("dev-"):
        raise LR.HardRuleError(f"development output directories are named dev-* (PREREG.md section 9), got "
                               f"{Path(out_dir).name!r}")
    return {"label": DEV_LABEL, "study": False, "freeze_sha256": None, "freeze": {}}


# --------------------------------------------------------------------------- plans and budgets

@dataclass
class RunPlan:
    """One (arm, seed) run: resolved configs and its directory."""

    arm: str
    seed: int
    rule: str
    mcfg: "ModelConfig"
    tcfg: TB.TrainConfig
    rule_config: dict[str, Any]
    run_dir: Path
    micro_batches: int = 1          # contingency K2 (Amendment 2): not part of the config hashes

    @property
    def name(self) -> str:
        return f"{self.arm}-s{self.seed}"

    def config_dict(self) -> dict[str, Any]:
        """The ``config.json`` the trainer writes for this run."""
        return {"model": self.mcfg.to_dict(), "train": self.tcfg.to_dict(), "rule": self.rule,
                "rule_config": dict(self.rule_config)}


def shared_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """``config.json`` without the arm-specific fields of PREREG.md section 2
    (rule, rule_config, train.lr, the plastic-layer fields), train.name and
    train.seed (gate G2)."""
    out = copy.deepcopy(dict(config))
    out.pop("rule", None)
    out.pop("rule_config", None)
    out.pop("label", None)          # the dev label of config.json (never in a study run)
    for k in ARM_MODEL_FIELDS:
        out.get("model", {}).pop(k, None)
    for k in ARM_TRAIN_FIELDS + RUN_TRAIN_FIELDS:
        out.get("train", {}).pop(k, None)
    return out


def shared_config_sha256(config: Mapping[str, Any]) -> str:
    """sha256 of the canonical JSON of ``shared_config(config)`` (gate G2)."""
    return canonical_sha256(shared_config(config))


def _rule_config(arm: str, given: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validated rule config of ``arm`` (defaults of the rule's config class updated with ``given``)."""
    given = dict(given or {})
    if arm == "A":
        if given:
            raise ValueError("arm A (backprop) has no rule hyperparameters")
        return {}
    if arm == "B":
        from .train.train_pc import PCConfig
        return PCConfig.from_dict({**PCConfig().to_dict(), **given}).to_dict()
    if arm == "C":
        from .train.train_ff import FFConfig
        return FFConfig.from_dict({**FFConfig().to_dict(), **given}).to_dict()
    return TH.HybridConfig.from_dict({**TH.HybridConfig().to_dict(), **given}).to_dict()


def build_plans(config: str, arms: Sequence[str], seeds: Sequence[int], out_dir: Path,
                arm_params: Mapping[str, Any] | None = None, steps: int | None = None, amp: bool = False,
                study: bool = False, micro_batches: Mapping[str, int] | None = None) -> list[RunPlan]:
    """Run plans in the registered order (seed-major, arms A, B, C, D).

    ``arm_params`` = {"A": {"lr", "rule_config"}, ...} (FREEZE.md or
    ``--arm-config``). Every plan starts from the same presets; only lr,
    the rule config and the plastic fields differ by arm. Study plans keep
    every checkpoint (``STUDY_CKPT_EVERY`` / ``STUDY_KEEP_CKPTS``).
    ``micro_batches`` = {arm: 1, 2, 4 or 8} (contingency K2; missing arms 1)."""
    from .model.config import ModelConfig
    from .train.micro import check_divisible, check_micro_batches

    params = dict(arm_params or {})
    unknown = sorted(set(params) - set(ARMS))
    if unknown:
        raise ValueError(f"unknown arm(s) in the arm parameters: {unknown}")
    plans: list[RunPlan] = []
    for seed in seeds:
        for arm in arms:
            p = dict(params.get(arm) or {})
            extra = sorted(set(p) - {"lr", "rule_config"})
            if extra:
                raise ValueError(f"arm {arm}: only lr and rule_config may be set per arm, got {extra}")
            rc = _rule_config(arm, p.get("rule_config"))
            base = ModelConfig.preset(config)
            if arm == "D":
                mcfg = TH.hybrid_model_config(base, TH.HybridConfig.from_dict(rc))
            else:
                mcfg = ModelConfig.from_dict({**base.to_dict(), **PLASTIC_OFF})
            tcfg = TB.TrainConfig.preset(config, seed=int(seed))
            if "lr" in p:
                tcfg.lr = float(p["lr"])
            if steps is not None:
                tcfg.steps = int(steps)
            if amp:
                tcfg.amp = "fp16"
            if study:
                tcfg.ckpt_every, tcfg.keep_ckpts = STUDY_CKPT_EVERY, STUDY_KEEP_CKPTS
            else:
                tcfg.keep_ckpts = max(int(tcfg.keep_ckpts), int(tcfg.steps) // int(tcfg.ckpt_every) + 1)
            tcfg.validate()
            mb = check_micro_batches((micro_batches or {}).get(arm, 1))
            check_divisible(tcfg, mb, mcfg.dropout)
            plans.append(RunPlan(arm, int(seed), ARM_RULES[arm], mcfg.validate(), tcfg, rc,
                                 Path(out_dir) / "runs" / f"{arm}-s{seed}", mb))
    return plans


def budget_of(plan: RunPlan) -> dict[str, Any]:
    """Everything a run's budget and data depend on: the train config
    without lr, seed and name, and the model config without the plastic
    fields (PREREG.md section 2, "held equal across arms")."""
    return shared_config(plan.config_dict())


def check_budgets(plans: Sequence[RunPlan]) -> dict[str, Any]:
    """Raise ValueError unless every plan has the same budget
    (``budget_of``): same steps, batches, sequence lengths, optimizer
    settings except lr, schedule, precision, data streams and
    architecture. Returns {"steps", "examples_per_step", "budget_sha256"}."""
    if not plans:
        raise ValueError("no runs planned")
    ref = budget_of(plans[0])
    for p in plans[1:]:
        b = budget_of(p)
        if b != ref:
            diff = sorted({f"train.{k}" for k in set(b["train"]) | set(ref["train"])
                           if b["train"].get(k) != ref["train"].get(k)}
                          | {f"model.{k}" for k in set(b["model"]) | set(ref["model"])
                             if b["model"].get(k) != ref["model"].get(k)})
            raise ValueError(f"budgets differ between {plans[0].name} and {p.name}: {diff} (PREREG.md section 2 "
                             f"allows only lr, the rule hyperparameters and the plastic fields to differ)")
    t = ref["train"]
    examples = {"text_rows": t["text_batch"], "text_patches": t["text_seq_patches"], "phys_rows": t["phys_batch"],
                "phys_steps": t["phys_seq_len"], "align_rows": t["align_batch"]}
    return {"steps": t["steps"], "examples_per_step": examples, "budget_sha256": canonical_sha256(ref)}


# --------------------------------------------------------------------------- training

def _call_trainer(plan: RunPlan, out: Path, data_dir: Path, device: str, resume: str | None, branch: str | None,
                  study: bool, freeze_path: Path | None, verbose: bool) -> dict[str, Any]:
    """Run the arm's trainer (``TRAINERS``) on ``out``."""
    return TRAINERS[plan.rule](plan, out=out, data_dir=data_dir, device=device, resume=resume, branch=branch,
                               study=study, freeze_path=freeze_path, verbose=verbose)


def _trainer_bp(plan: RunPlan, out: Path, data_dir: Path, device: str, resume: str | None, branch: str | None,
                study: bool, freeze_path: Path | None, verbose: bool) -> dict[str, Any]:
    return TH.run_backprop("bp", {}, plan.mcfg, plan.tcfg, data_dir, out, device=device, resume=resume,
                           argv=_argv(plan), verbose=verbose, branch=branch, study=study, freeze_path=freeze_path,
                           micro_batches=plan.micro_batches)


def _trainer_hybrid(plan: RunPlan, out: Path, data_dir: Path, device: str, resume: str | None, branch: str | None,
                    study: bool, freeze_path: Path | None, verbose: bool) -> dict[str, Any]:
    return TH.train(plan.mcfg, plan.tcfg, data_dir, out, hcfg=plan.rule_config, device=device, resume=resume,
                    argv=_argv(plan), verbose=verbose, branch=branch, study=study, freeze_path=freeze_path,
                    micro_batches=plan.micro_batches)


def _trainer_pc(plan: RunPlan, out: Path, data_dir: Path, device: str, resume: str | None, branch: str | None,
                study: bool, freeze_path: Path | None, verbose: bool) -> dict[str, Any]:
    from .train import train_pc
    if study and freeze_path is not None and Path(freeze_path) != FREEZE_PATH:
        raise ValueError("train_pc reads FREEZE.md from its default location only")
    return train_pc.train(plan.mcfg, plan.tcfg, data_dir, out, device=device, resume=resume, argv=_argv(plan),
                          verbose=verbose, branch=branch, pc=plan.rule_config, study=study,
                          micro_batches=plan.micro_batches)


def _trainer_ff(plan: RunPlan, out: Path, data_dir: Path, device: str, resume: str | None, branch: str | None,
                study: bool, freeze_path: Path | None, verbose: bool) -> dict[str, Any]:
    from .train import train_ff
    return train_ff.train(plan.mcfg, plan.tcfg, data_dir, out, fcfg=train_ff.FFConfig.from_dict(plan.rule_config),
                          device=device, resume=resume, argv=_argv(plan), verbose=verbose, branch=branch,
                          study=study, freeze_path=freeze_path, micro_batches=plan.micro_batches)


def _argv(plan: RunPlan) -> list[str]:
    return ["python", "-m", "ucm.experiments_s1", f"arm={plan.arm}", f"seed={plan.seed}", f"rule={plan.rule}"]


#: Trainer per rule (tests may replace entries with stand-ins).
TRAINERS: dict[str, Callable[..., dict[str, Any]]] = {"bp": _trainer_bp, "hybrid": _trainer_hybrid,
                                                      "pc": _trainer_pc, "ff": _trainer_ff}


def _regular_checkpoint(train_dir: Path, ckpt_every: int, before: int) -> Path | None:
    """Newest ``step-N.pt`` in ``train_dir/ckpt`` with N a multiple of ``ckpt_every`` and N <= ``before``."""
    best: tuple[int, Path] | None = None
    for p in (train_dir / "ckpt").glob("step-*.pt"):
        n = TB._ckpt_step(p)
        if n is not None and n > 0 and n % max(1, ckpt_every) == 0 and n <= before and (best is None or n > best[0]):
            best = (n, p)
    return best[1] if best else None


@contextlib.contextmanager
def wall_clock_cap(seconds: float | None, fired: dict[str, bool]) -> Iterator[None]:
    """After ``seconds`` send SIGINT to the main thread (the trainers then stop
    at the next step boundary with a checkpoint); sets ``fired["cap"]``."""
    if seconds is None or not math.isfinite(seconds):
        yield
        return
    import _thread

    def fire() -> None:
        fired["cap"] = True
        _thread.interrupt_main(signal.SIGINT)

    timer = threading.Timer(max(0.0, float(seconds)), fire)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _segment_wall(state: Mapping[str, Any]) -> float:
    return float(sum(float(s.get("wall_s") or 0.0) for s in state.get("segments", [])))


#: Seconds between two writes of the open training segment's wall-clock to ``harness.json`` (PREREG.md
#: Amendment 2, A2.6: a segment cut by a reboot, a power loss or a kill still counts; tests lower it).
SEGMENT_HEARTBEAT_S = 60.0


@contextlib.contextmanager
def segment_heartbeat(path: Path, state: dict[str, Any], seg: dict[str, Any], t0: float,
                      every: float | None = None) -> Iterator[None]:
    """While a training segment runs, write its wall-clock so far
    (``seg["wall_s"]``, ``seg["heartbeat_utc"]``) into ``state`` and
    ``path`` every ``every`` seconds (default ``SEGMENT_HEARTBEAT_S``).
    ``seg`` is ``state["open_segment"]``. A process that is killed without
    returning (reboot, power loss, ``wsl --shutdown``, SIGKILL) leaves the
    open segment with its last heartbeat, and the next run closes it
    (``close_open_segment``), so its training time counts toward the
    wall-clock cap, ``W_A`` and ``train_wall_s``. The main thread does not
    touch ``state`` while the trainer runs, and the thread is joined before
    it does again."""
    every = float(SEGMENT_HEARTBEAT_S if every is None else every)
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(every):
            seg["wall_s"] = time.perf_counter() - t0
            seg["heartbeat_utc"] = utc_now()
            try:
                write_json(path, state)
            except OSError:
                pass                                  # the next beat (or the segment's end) writes again

    th = threading.Thread(target=beat, name="segment-heartbeat", daemon=True)
    th.start()
    try:
        yield
    finally:
        stop.set()
        th.join()


def close_open_segment(state: dict[str, Any], say: Callable[[str], None] | None = None,
                       name: str = "") -> dict[str, Any] | None:
    """Close a training segment that a killed process left open in ``state``
    (``"open_segment"``): it is appended to ``state["segments"]`` with status
    "killed" and the wall-clock of its last heartbeat (at most
    ``SEGMENT_HEARTBEAT_S`` short), so ``_segment_wall`` counts it. The steps
    after the segment's last checkpoint are trained again on resume, and
    their time then counts twice, as for a crashed segment (PREREG.md
    Amendment 2, A2.6). Returns the closed segment, or None."""
    seg = state.pop("open_segment", None)
    if not isinstance(seg, dict):
        return None
    seg = dict(seg)
    seg["wall_s"] = float(seg.get("wall_s") or 0.0)
    seg["end_utc"] = seg.get("heartbeat_utc") or seg.get("start_utc")
    seg["status"] = "killed"
    seg["note"] = ("the process ended without closing this segment (reboot, power loss or kill); wall_s is the "
                   "training time up to its last heartbeat")
    state.setdefault("segments", []).append(seg)
    if say is not None:
        say(f"{name}: the previous training segment was cut off (reboot, power loss or kill) after about "
            f"{seg['wall_s'] / 3600.0:.2f} h; counted in the run's training time and toward the wall-clock cap "
            f"where there is one (PREREG.md Amendment 2, A2.6)")
    return seg


def ensure_trained(plan: RunPlan, data_dir: Path, device: str, guard: Mapping[str, Any], cap_s: float | None,
                   freeze_path: Path | None, say: Callable[[str], None], verbose: bool = True,
                   watch: Callable[[Path, dict[str, Any]], Any] | None = None) -> dict[str, Any]:
    """Train ``plan`` unless done (``harness.json`` in the run directory);
    resume an interrupted run; apply the divergence rule and the wall-clock
    cap. Returns the run's harness state. Raises KeyboardInterrupt when the
    run was interrupted by the operator (the run stays resumable), and
    ``K1Stop`` when ``watch`` (a context manager factory taking the train log
    path and the ``fired`` dict, e.g. ``k1_watch``) stopped it (contingency
    K1; status "k1_stopped")."""
    path = plan.run_dir / "harness.json"
    st = read_json(path)
    cfg_sha = canonical_sha256(plan.config_dict())
    if st and st.get("config_sha256") != cfg_sha:
        raise ValueError(f"{plan.run_dir} holds a run with another config ({st.get('config_sha256')}); use a "
                         f"new --out")
    if not st:
        st = {"arm": plan.arm, "seed": plan.seed, "rule": plan.rule, "label": guard["label"],
              "config_sha256": cfg_sha, "shared_config_sha256": shared_config_sha256(plan.config_dict()),
              "train_dir": ".", "status": "pending", "segments": [], "crashes": [], "capped": False,
              "evaluated": False}
    if close_open_segment(st, say, plan.name) is not None:
        write_json(path, st)
    if st["status"] in ("trained", "capped", "diverged"):
        return st
    if st.get("micro_batches", plan.micro_batches) != plan.micro_batches:
        say(f"{plan.name}: note: micro-batches {st.get('micro_batches')} -> {plan.micro_batches} (contingency K2; "
            f"the same update, recorded per segment)")
    st["micro_batches"] = plan.micro_batches
    plan.run_dir.mkdir(parents=True, exist_ok=True)
    while True:
        tdir = (plan.run_dir / st["train_dir"]).resolve()
        man = read_json(tdir / "manifest.json")
        if man.get("status") == "completed":
            st["status"] = "trained"
            break
        resume = "" if (tdir / "ckpt" / "last.pt").exists() else None
        branch = None
        pending_retry = st.get("retry_from")
        if pending_retry:
            resume, branch = pending_retry["ckpt"], pending_retry["branch"]
        if resume is None and (tdir / "logs").exists():
            # a fresh start in a directory with logs (a run killed before its first checkpoint)
            stale = tdir / f"logs.stale-{len(st['segments'])}"
            (tdir / "logs").rename(stale)
            say(f"{plan.name}: no checkpoint to resume; earlier logs moved to {stale.name}")
        remaining = None if cap_s is None else max(0.0, cap_s - _segment_wall(st))
        fired: dict[str, Any] = {"cap": False}
        wlog = ((tdir / "branches" / branch) if branch else tdir) / "logs" / "train.jsonl"
        seg = {"start_utc": utc_now(), "resumed_from": resume, "branch": branch, "micro_batches": plan.micro_batches,
               "wall_s": 0.0}
        st["status"] = "training"
        st["open_segment"] = seg                   # kept current by segment_heartbeat (A2.6)
        write_json(path, st)
        say(f"{plan.name}: {'resuming' if resume is not None else 'training'} rule {plan.rule} "
            f"({plan.tcfg.steps} steps, seed {plan.seed})" + (f" in branch {branch}" if branch else "")
            + (f", {plan.micro_batches} micro-batches (K2)" if plan.micro_batches > 1 else ""))
        t0 = time.perf_counter()
        crash: BaseException | None = None
        summary: dict[str, Any] = {}
        try:
            try:
                with segment_heartbeat(path, st, seg, t0), wall_clock_cap(remaining, fired), \
                        (watch(wlog, fired) if watch else contextlib.nullcontext()):
                    summary = _call_trainer(plan, tdir, data_dir, device, resume, branch, guard["study"],
                                            freeze_path, verbose)
            except KeyboardInterrupt:
                if not (fired["cap"] or fired.get("k1")):
                    raise
                summary = {"status": "interrupted"}
            except Exception as exc:  # noqa: BLE001 - a crashed run is recorded and handled by the divergence rule
                wrote = (tdir / "branches" / branch) if branch else tdir
                if read_json(wrote / "manifest.json").get("status") != "crashed":
                    st.pop("open_segment", None)   # refused or misconfigured before training: not a crash, and
                    write_json(path, st)           # no training segment either
                    raise
                if _is_out_of_memory(exc):
                    # PREREG.md Amendment 2 (A2.4): an infrastructure interruption, not a crash under the
                    # divergence rule; the trainer rolled the step back and checkpointed, so a rerun resumes exactly
                    seg.update(end_utc=utc_now(), wall_s=time.perf_counter() - t0, status="out_of_memory")
                    st.pop("open_segment", None)
                    st["segments"].append(seg)
                    st["status"] = "interrupted"
                    write_json(path, st)
                    raise OutOfMemoryStop(f"{plan.name}: CUDA out of memory with {plan.micro_batches} "
                                          f"micro-batch(es) (contingency K2). The run is resumable from its last "
                                          f"checkpoint: rerun the same command. If it happens again, tell the owner "
                                          f"(PREREG.md Amendment 2, A2.4)") from exc
                crash = exc
        except BaseException as exc:
            if st.get("open_segment") is seg:
                # leaving while the segment is open (an operator interrupt, an error that is not a crash of the
                # run): the segment is closed with its time so far, so it counts like every other segment
                st.pop("open_segment", None)
                seg.update(end_utc=utc_now(), wall_s=time.perf_counter() - t0,
                           status="interrupted" if isinstance(exc, KeyboardInterrupt) else "error")
                st["segments"].append(seg)
                write_json(path, st)
            raise
        st.pop("open_segment", None)
        seg.update(end_utc=utc_now(), wall_s=time.perf_counter() - t0)
        if branch:
            st["train_dir"] = os.path.relpath(tdir / "branches" / branch, plan.run_dir)
            st.pop("retry_from", None)
            tdir = (plan.run_dir / st["train_dir"]).resolve()
        man = read_json(tdir / "manifest.json")
        step = int((man.get("final") or {}).get("step") or 0)
        seg.update(status="crashed" if crash else summary.get("status"), step=step)
        st["segments"].append(seg)
        if crash is not None:
            st["crashes"].append(step)
            say(f"{plan.name}: crashed at step {step}: {type(crash).__name__}: {crash}")
            if len(st["crashes"]) >= 2 and abs(st["crashes"][-1] - st["crashes"][-2]) <= DIVERGE_WINDOW:
                st["status"] = "diverged"
                say(f"{plan.name}: crashed again within {DIVERGE_WINDOW} steps; marked diverged (PREREG.md 7.3)")
                break
            reg = _regular_checkpoint(tdir, plan.tcfg.ckpt_every, step)
            if reg is None:
                st["train_dir"] = os.path.relpath(plan.run_dir / f"retry{len(st['crashes'])}", plan.run_dir)
                say(f"{plan.name}: no regular checkpoint; restarting in {st['train_dir']}")
            else:
                st["retry_from"] = {"ckpt": str(reg), "branch": f"retry{len(st['crashes'])}"}
                st["train_dir"] = os.path.relpath(tdir, plan.run_dir)
                say(f"{plan.name}: resuming once from the regular checkpoint {reg.name} in a branch")
            write_json(path, st)
            continue
        if fired.get("k1") and summary.get("status") != "completed":
            st["status"] = "k1_stopped"
            st["wall_s"] = _segment_wall(st)
            write_json(path, st)
            raise K1Stop(step)
        if summary.get("status") == "completed":
            st["status"] = "trained"
            break
        if fired["cap"]:
            st["status"], st["capped"] = "capped", True
            say(f"{plan.name}: wall-clock cap reached at step {step}; evaluated there (flag capped)")
            break
        write_json(path, st)
        raise KeyboardInterrupt(f"{plan.name} interrupted at step {step}; rerun the same command to resume")
    st["wall_s"] = _segment_wall(st)
    write_json(path, st)
    return st


class OutOfMemoryStop(ValueError):
    """A run stopped by CUDA out-of-memory (PREREG.md Amendment 2, A2.4): resumable, not a divergence."""


def _is_out_of_memory(exc: BaseException) -> bool:
    import torch

    oom = getattr(torch.cuda, "OutOfMemoryError", None)
    return (oom is not None and isinstance(exc, oom)) or (isinstance(exc, RuntimeError)
                                                          and "out of memory" in str(exc).lower())


def reference_wall_s(state: Mapping[str, Any]) -> float | None:
    """``W_A`` of PREREG.md section 6 from the harness state of A on the first
    seed, whatever its status: a capped run counts as ``CAP_HOURS``; a
    trained or diverged run counts its training wall-clock. None when unknown."""
    if state.get("status") == "capped":
        return CAP_HOURS * 3600.0
    w = float(state.get("wall_s") or 0.0)
    return w if w > 0 else None


def study_cap_s(w_a: float | None) -> float:
    """Wall-clock cap of a study run: ``min(72 h, 3 x W_A)`` (72 h while ``W_A`` is not known)."""
    if w_a is None:
        return CAP_HOURS * 3600.0
    return min(CAP_HOURS * 3600.0, CAP_FACTOR_OF_A * float(w_a))


#: Primary metrics computed from the model's own outputs; a diverged run's evaluation is "finite" when
#: these are (PREREG.md section 7.3).
FINITE_METRICS = ("P1", "P5", "P6", "P7", "P8")


def _finite_eval(values: Mapping[str, Any]) -> bool:
    for k in FINITE_METRICS:
        v = values.get(k)
        if v is None or not math.isfinite(float(v)):
            return False
    return True


def diverged_candidates(train_dir: Path) -> list[Path]:
    """Checkpoints of a diverged run, newest first: ``last.pt`` of the final
    training directory (the last finite step), its older ``step-N.pt``, and,
    when that directory is a branch (``.../branches/<name>``), the parent's
    ``step-N.pt`` up to the step the branch resumed from (recursively)."""
    out: list[Path] = []
    tdir = Path(train_dir)
    last = tdir / "ckpt" / "last.pt"
    limit = int((read_json(tdir / "manifest.json").get("final") or {}).get("step") or 10 ** 12)
    if last.exists():
        out.append(last)
    first = True
    while True:
        steps = sorted(((TB._ckpt_step(p), p) for p in (tdir / "ckpt").glob("step-*.pt")
                        if TB._ckpt_step(p) is not None), key=lambda x: x[0], reverse=True)
        for n, p in steps:
            # in the final directory last.pt stands for the newest step; below a branch point, steps up to it
            if (n < limit if (first and last.exists()) else n <= limit):
                out.append(p)
        if tdir.parent.name != "branches":
            break
        resumed = read_json(tdir / "manifest.json").get("resumed_from")
        n = TB._ckpt_step(Path(resumed)) if resumed else None
        if n is None:
            break
        tdir, limit, first = tdir.parent.parent, int(n), False
    return out


def evaluate_planned(plan: RunPlan, st: dict[str, Any], data_dir: Path, profile: EvalProfile, device: str,
                     amp: bool, say: Callable[[str], None]) -> dict[str, Any]:
    """Evaluate a trained run (``evaluate_run``) and record it in its harness
    state. A trained or capped run is evaluated at ``last.pt``. A diverged
    run is evaluated at its newest checkpoint whose evaluation is finite
    (PREREG.md section 7.3; ``diverged_candidates``, ``FINITE_METRICS``);
    checkpoints already found non-finite are listed in the state, so a rerun
    continues with the next older one. Returns the updated state."""
    tdir = (plan.run_dir / st["train_dir"]).resolve()
    primary = [m.id for m in PRIMARY]
    if st["status"] != "diverged":
        ckpt = tdir / "ckpt" / "last.pt"
        say(f"{plan.name}: evaluating {ckpt} (profile {profile.name})")
        ev = evaluate_run(plan, ckpt, data_dir, profile, device, amp, say)
        st.update(evaluated=True, values={k: v for k, v in ev["values"].items() if k in primary},
                  eval_ckpt={"path": os.path.relpath(ckpt, plan.run_dir), "step": ev.get("step")})
        write_json(plan.run_dir / "harness.json", st)
        return st
    tried = st.setdefault("nonfinite_evals", [])
    done = {t["path"] for t in tried}
    for ckpt in diverged_candidates(tdir):
        rel = os.path.relpath(ckpt, plan.run_dir)
        if rel in done:
            continue
        say(f"{plan.name}: diverged; evaluating {ckpt} (profile {profile.name}; the newest checkpoint with a "
            f"finite evaluation is used, PREREG.md 7.3)")
        try:
            ev = evaluate_run(plan, ckpt, data_dir, profile, device, amp, say)
        except (FloatingPointError, ValueError, RuntimeError) as exc:
            tried.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
            write_json(plan.run_dir / "harness.json", st)
            continue
        values = {k: v for k, v in ev["values"].items() if k in primary}
        if _finite_eval(ev["values"]):
            st.update(evaluated=True, values=values, eval_ckpt={"path": rel, "step": ev.get("step")})
            write_json(plan.run_dir / "harness.json", st)
            return st
        tried.append({"path": rel, "step": ev.get("step"), "values": values})
        write_json(plan.run_dir / "harness.json", st)
    st.update(evaluated=True, eval_ckpt=None,
              eval_note="no checkpoint of this diverged run has a finite evaluation (PREREG.md 7.3)")
    say(f"{plan.name}: {st['eval_note']}")
    write_json(plan.run_dir / "harness.json", st)
    return st


# --------------------------------------------------------------------------- evaluation: item capture

class _Capture:
    """Records ``model.text_nll`` calls and the physics rollouts of
    ``ucm.eval.run.run_suites`` per suite (the suite changes after each
    summary line ``run_suites`` logs)."""

    def __init__(self, suites: Sequence[str], log: Callable[[str], None]):
        self.suites, self._log, self.i = list(suites), log, 0
        self.text_calls: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
        self.rollouts: list[dict[str, np.ndarray]] = []

    @property
    def current(self) -> str | None:
        return self.suites[self.i] if self.i < len(self.suites) else None

    def log(self, line: str) -> None:
        self._log(line)
        self.i += 1


@contextlib.contextmanager
def record_text_nll(model: Any, sink: Callable[[np.ndarray, np.ndarray], None]) -> Iterator[None]:
    """While active, every ``model.text_nll`` call also passes its per-row
    (nll nats, bytes) to ``sink``."""
    original = model.text_nll

    def text_nll(byte_chunk: Any, state: Any = None, memory: Any = None) -> Any:
        nll, nb, st = original(byte_chunk, state=state, memory=memory)
        sink(nll.detach().double().cpu().numpy(), nb.detach().cpu().numpy().astype(np.float64))
        return nll, nb, st

    model.text_nll = text_nll
    try:
        yield
    finally:
        try:
            del model.text_nll
        except AttributeError:  # pragma: no cover - a model without instance attributes
            model.text_nll = original


@contextlib.contextmanager
def capture_eval(ctx: Any, suites: Sequence[str], log: Callable[[str], None]) -> Iterator[_Capture]:
    """Capture per-item quantities while ``run_suites`` runs (see ``_Capture``)."""
    from .eval import metrics as M

    cap = _Capture(suites, log)
    original_compare = M.compare_rollouts

    def compare(true: Any, mask: Any, rollouts: Mapping[str, Any], horizons: Any = M.DEFAULT_HORIZONS) -> Any:
        if cap.current == "physics" and "model" in rollouts and "constant_velocity" in rollouts:
            cap.rollouts.append({"true": np.asarray(true, dtype=np.float64), "mask": np.asarray(mask, dtype=bool),
                                 "model": np.asarray(rollouts["model"], dtype=np.float64),
                                 "cv": np.asarray(rollouts["constant_velocity"], dtype=np.float64)})
        return original_compare(true, mask, rollouts, horizons)

    def sink(nll: np.ndarray, nb: np.ndarray) -> None:
        cap.text_calls.setdefault(cap.current or "", []).append((nll, nb))

    M.compare_rollouts = compare
    try:
        with record_text_nll(ctx.model, sink):
            yield cap
    finally:
        M.compare_rollouts = original_compare


Items = dict[str, list[tuple[str, tuple[float, ...]]]]


def bpb_items(calls: Sequence[tuple[np.ndarray, np.ndarray]], chunks_per_item: int) -> list[tuple[str, tuple]]:
    """Items of a stream bpb: (row r, block of ``chunks_per_item`` chunks) -> (nll nats, bytes)."""
    acc: dict[tuple[int, int], list[float]] = {}
    for c, (nll, nb) in enumerate(calls):
        for r in range(len(nll)):
            a = acc.setdefault((r, c // max(1, chunks_per_item)), [0.0, 0.0])
            a[0] += float(nll[r])
            a[1] += float(nb[r])
    return [(f"r{r}b{b:05d}", (v[0], v[1])) for (r, b), v in sorted(acc.items())]


def physics_items(rollouts: Sequence[Mapping[str, np.ndarray]], horizon: int) -> list[tuple[str, tuple]]:
    """Items of the physics ratio at ``horizon``: episode -> (sum over its balls of the
    squared position error of the model, the same for constant velocity), m^2."""
    out: list[tuple[str, tuple]] = []
    e0 = 0
    for r in rollouts:
        true, mask, pm, cv = r["true"], r["mask"], r["model"], r["cv"]
        if horizon >= true.shape[1]:
            return []
        dm = ((pm[:, horizon, :, :2] - true[:, horizon, :, :2]) ** 2).sum(-1) * mask
        dc = ((cv[:, horizon, :, :2] - true[:, horizon, :, :2]) ** 2).sum(-1) * mask
        for e in range(true.shape[0]):
            out.append((f"ep{e0 + e:05d}", (float(dm[e].sum()), float(dc[e].sum()))))
        e0 += true.shape[0]
    return out


def _unique_ids(ids: Sequence[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i in ids:
        n = seen.get(i, 0)
        seen[i] = n + 1
        out.append(i if n == 0 else f"{i}#{n}")
    return out


def qa_items_from_lines(lines: Sequence[Mapping[str, Any]], condition: str, parse: str) -> dict[str, list]:
    """P2-P4 style items of ``qa_predictions.jsonl`` lines of one (condition, parse):
    {"acc": (correct, 1), "prec": (hit, abstained), "rec": (hit, should_abstain)}
    where should_abstain = gold "unknown" or not answerable, hit = abstained and should_abstain."""
    from .eval import metrics as M

    sel = [ln for ln in lines if ln.get("condition") == condition and ln.get("parse") == parse]
    ids = _unique_ids([f"{ln.get('id')}" for ln in sel])
    acc, prec, rec = [], [], []
    for i, ln in zip(ids, sel):
        should = M._is_unknown_gold({"answers": ln.get("gold") or []}) or not bool(ln.get("answerable"))
        abst = bool(ln.get("abstained"))
        hit = float(abst and should)
        acc.append((i, (float(bool(ln.get("correct"))), 1.0)))
        prec.append((i, (hit, float(abst))))
        rec.append((i, (hit, float(should))))
    return {"acc": acc, "prec": prec, "rec": rec}


def _read_jsonl(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


# --------------------------------------------------------------------------- adaptation protocol (PREREG 3.4)

class AdaptStream:
    """Deterministic text stream over ``data`` (uint8): ``rows`` contiguous
    row streams starting at ``r * len / rows``, ``seq_patches`` patches per
    step with a one-patch overlap, wrapping around at the end; ``reset`` is
    True on the first step only (carried state afterwards)."""

    def __init__(self, data: bytes, rows: int, seq_patches: int, patch_bytes: int):
        self.data = np.frombuffer(bytes(data), dtype=np.uint8)
        if self.data.size == 0:
            raise ValueError("adaptation stream needs data")
        self.rows, self.T, self.P = int(rows), int(seq_patches), int(patch_bytes)
        self.k = 0

    def next_batch(self) -> dict[str, Any]:
        import torch

        L = self.data.size
        starts = np.array([r * L // self.rows for r in range(self.rows)], dtype=np.int64)
        idx = (starts[:, None] + self.k * self.T * self.P + np.arange((self.T + 1) * self.P)[None, :]) % L
        batch = {"bytes": torch.from_numpy(self.data[idx].astype(np.int64)),
                 "reset": torch.full((self.rows,), self.k == 0, dtype=torch.bool)}
        self.k += 1
        return batch


def adaptation_articles(ctx: Any, article_bytes: int, min_patches: int) -> list[tuple[bytes, bytes]]:
    """Adaptation articles (titles in ``adaptation_exclude_titles.txt``, index
    order) with at least ``min_patches`` patches: their first
    ``article_bytes`` bytes cut at a patch boundary in the middle into
    (first half, second half)."""
    from .eval import run as R

    P = int(ctx.cfg["patch_bytes"])
    out = []
    for t in R._adaptation_texts(ctx, 10 ** 9, int(article_bytes)):
        if len(t) < min_patches * P:
            continue
        half = (len(t) // (2 * P)) * P
        out.append((t[:half], t[half:]))
    return out


def _qa_correct(ctx: Any, memory: Any, triples: Any, records: Sequence[dict], parse: str,
                config: Any = None) -> list[tuple[str, bool]]:
    """(id, correct) per record, with the correctness rule of ``ucm.eval.run._qa_run``."""
    from .eval import run as R

    buf = io.StringIO()
    R._qa_run(ctx, R.make_reasoner(ctx, memory, config=config), records, parse, triples, "harness", buf)
    lines = [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]
    ids = _unique_ids([str(ln.get("id")) for ln in lines])
    return [(i, bool(ln["correct"])) for i, ln in zip(ids, lines)]


def _adapt_bpb(ctx: Any, arts: Sequence[tuple[bytes, bytes]], bank: Any) -> tuple[list, list]:
    """Per article: (session nll, bytes) of the second half after ``read_text``
    of the first half in a new session (h and F carried), and the same from a
    fresh session."""
    from .eval import run as R

    sess, fresh = [], []
    model = ctx.model
    for i, (a, b) in enumerate(arts):
        with R._autocast(ctx):
            s = model.new_session(1, device=ctx.device)
            model.read_text(s, a, memory=bank)
            r = model.read_text(s, b, memory=bank)
            f = model.read_text(model.new_session(1, device=ctx.device), b, memory=bank)
        sess.append((f"art{i:04d}", (float(r["nll_nats"]), float(r["n_bytes"]))))
        fresh.append((f"art{i:04d}", (float(f["nll_nats"]), float(f["n_bytes"]))))
    return sess, fresh


def _stream_blocks(ctx: Any, profile: EvalProfile, split: str, max_bytes: int, rows: int, **kw: Any) -> list:
    """``ucm.eval.run.eval_bpb`` with its per-row chunk NLL captured into items."""
    from .eval import run as R

    calls: list[tuple[np.ndarray, np.ndarray]] = []
    with record_text_nll(ctx.model, lambda n, b: calls.append((n, b))):
        R.eval_bpb(ctx, split, int(max_bytes), rows=int(rows), chunk_patches=profile.chunk_patches, **kw)
    return bpb_items(calls, profile.chunks_per_item)


STEP_FNS: dict[str, str] = {"bp": "ucm.train.train_hybrid:bp_step", "hybrid": "ucm.train.train_hybrid:bp_step",
                            "pc": "ucm.train.train_pc:pc_train_step", "ff": "ucm.train.train_ff:ff_step"}
#: Rules whose step function scales its backward with a GradScaler under fp16.
SCALER_RULES = ("bp", "hybrid", "ff")


def _step_fn(rule: str) -> Callable[..., Any]:
    import importlib

    mod, name = STEP_FNS[rule].split(":")
    return getattr(importlib.import_module(mod), name)


def step_fn_for(rule: str, micro_batches: int = 1) -> Callable[..., Any]:
    """The rule's step function (``STEP_FNS``), over ``micro_batches``
    micro-batches when that is above 1 (contingency K2,
    ``ucm.train.micro.micro_step_fn``). The adaptation steps of section 3.4
    always use one micro-batch (their batch is a few text rows)."""
    from .train.micro import micro_step_fn

    return micro_step_fn(rule, micro_batches, _step_fn(rule))


def adaptation_protocol(ctx: Any, plan: RunPlan, profile: EvalProfile, calibration: Mapping[str, Any] | None,
                        say: Callable[[str], None]) -> dict[str, Any]:
    """PREREG.md section 3.4 plus P10-P12 and the secondary test-split bpb.

    From the loaded checkpoint: AdaptBPB(0); P10 (adaptation QA after the
    adaptation facts are written to a copy of the train memory, learned
    parse with this run's calibrated thresholds; the template parse too,
    for gate G4); reference QA before (P12) and val bpb before (P11). Then
    ``max(adapt_n)`` optimizer steps with the arm's own rule (fresh AdamW,
    constant lr = lr * min_lr_ratio, weight decay 0.1, clip 1.0) on the text
    stream of the concatenated first halves (``AdaptStream``, carried
    state), with AdaptBPB(N) at every N of ``adapt_n`` and, at N =
    ``adapt_n[1]``, P11 after (adapted bank, state of a session that read
    every first half), P12 after and P10 after. The model weights are
    restored afterwards. Returns {"items": Items, "summary": {...}}."""
    import torch

    from .eval import run as R
    from .model.core import MemoryBank
    from .reason import calibrated_config

    model, dev = ctx.model, torch.device(ctx.device)
    t0 = time.perf_counter()
    items: Items = {}
    summary: dict[str, Any] = {"adapt_n": list(profile.adapt_n), "rule": plan.rule}
    arts = adaptation_articles(ctx, profile.adapt_article_bytes, profile.min_article_patches)
    summary["articles"] = len(arts)
    mem2, triples2 = R.build_memory(ctx, ctx.data_dir, ["facts_train.jsonl", "facts_adaptation.jsonl"])
    bank2 = MemoryBank.from_memory(mem2, device=ctx.device) if ctx.bank is not None else None
    learned_cfg = calibrated_config(None, calibration) if calibration else None
    recs = R._sample(R._read_jsonl(ctx.data_dir / "eval" / "adaptation.jsonl"), profile.max_items, ctx.seed, "adapt")
    refs = R._reference_questions(ctx, profile.ref_items)
    refs0 = R._with_true_gold(ctx, refs, ctx.extra["train_triples"])
    refs1 = R._with_true_gold(ctx, refs, triples2)
    n0, n1, n2 = profile.adapt_n
    if not n0 == 0 < n1 <= n2:
        raise ValueError(f"adapt_n must be (0, N1, N2) with 0 < N1 <= N2, got {profile.adapt_n}")
    model.eval()

    sess0, fresh0 = _adapt_bpb(ctx, arts, ctx.bank)
    items["P8"], items["S_bpb_fresh_N0"] = sess0, fresh0
    learned_ok = calibration is not None
    if learned_ok:
        items["P10"] = [(i, (float(c), 1.0)) for i, c in
                        _qa_correct(ctx, mem2, triples2, recs, "learned", learned_cfg)]
        p12_before = _qa_correct(ctx, ctx.train_memory, ctx.extra["train_triples"], refs0, "learned", learned_cfg)
    template_adapt = _qa_correct(ctx, mem2, triples2, recs, "template")
    summary["template_adaptation_correct"] = template_adapt
    p11_before = _stream_blocks(ctx, profile, "val", profile.forget_bytes, profile.forget_rows)
    items["S_test_bpb"] = _stream_blocks(ctx, profile, "test", profile.test_bytes, profile.bpb_rows)

    weights = copy.deepcopy(model.state_dict())
    stats: dict[str, Any] = {}
    try:
        if arts and n2 > 0:
            data = bytes([R.DOC_SEP]).join(a for a, _ in arts) + bytes([R.DOC_SEP])
            stream = AdaptStream(data, profile.adapt_rows, profile.adapt_seq_patches, int(ctx.cfg["patch_bytes"]))
            tcfg = plan.tcfg
            lr = float(tcfg.lr) * float(tcfg.min_lr_ratio)
            groups = [g for g in model.parameter_groups(0.1) if len(g["params"])]
            opt = torch.optim.AdamW(groups, lr=lr, betas=(float(tcfg.beta1), float(tcfg.beta2)),
                                    eps=float(tcfg.adam_eps), weight_decay=0.1)
            amp_on = bool(ctx.extra.get("amp")) and dev.type == "cuda"
            scaler = torch.amp.GradScaler("cuda") if amp_on and plan.rule in SCALER_RULES else None
            sctx = LR.StepContext(model=model, bank=ctx.bank, device=dev, amp_on=amp_on, scaler=scaler, tcfg=tcfg,
                                  rule_config=dict(plan.rule_config), step=0)
            step_fn = _step_fn(plan.rule)
            carry = None
            losses = []
            model.train()
            for k in range(n2):
                batch = {"text": {kk: v.to(dev) for kk, v in stream.next_batch().items()}}
                sctx.step = k
                opt.zero_grad(set_to_none=True)
                res = step_fn(sctx, batch, carry, False)
                loss = float(torch.as_tensor(res.loss).detach())
                if not math.isfinite(loss):
                    raise FloatingPointError(f"non-finite loss {loss} at adaptation step {k + 1}")
                losses.append(loss)
                if scaler is not None:
                    scaler.unscale_(opt)
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                if scaler is not None:
                    scaler.step(opt)
                    scaler.update()
                else:
                    opt.step()
                carry = {kk: v.detach() for kk, v in res.state.items()}
                n = k + 1
                if n in (n1, n2):
                    model.eval()
                    sess, fresh = _adapt_bpb(ctx, arts, ctx.bank)
                    if n == n1:
                        items["P9"], items["S_bpb_fresh_N16"] = sess, fresh
                        session = R.adaptation_session(ctx, [a for a, _ in arts], profile.forget_rows, bank2)
                        after = _stream_blocks(ctx, profile, "val", profile.forget_bytes, profile.forget_rows,
                                               bank=bank2, use_bank=ctx.bank is not None, state=session.core)
                        before = dict(p11_before)
                        items["P11"] = [(i, (v[0], v[1], before[i][0], before[i][1])) for i, v in after if i in before]
                        if learned_ok:
                            p12_after = dict(_qa_correct(ctx, mem2, triples2, refs1, "learned", learned_cfg))
                            items["P12"] = [(i, (float(c), float(p12_after.get(i, False)), 1.0))
                                            for i, c in p12_before]
                            items["S_P10_after_N16"] = [(i, (float(c), 1.0)) for i, c in
                                                        _qa_correct(ctx, mem2, triples2, recs, "learned", learned_cfg)]
                    if n == n2:
                        items["S_adapt_bpb_N128"], items["S_bpb_fresh_N128"] = sess, fresh
                    model.train()
            stats = {"loss_first": losses[0] if losses else None, "loss_last": losses[-1] if losses else None,
                     "lr": lr, "steps": n2}
    finally:
        model.load_state_dict(weights)
        model.eval()
    summary.update(steps=stats, wall_s=time.perf_counter() - t0,
                   values={k: metric_from_items(METRICS[k], v) for k, v in items.items()})
    return {"items": items, "summary": summary}


def evaluate_run(plan: RunPlan, ckpt: Path, data_dir: Path, profile: EvalProfile, device: str, amp: bool,
                 say: Callable[[str], None]) -> dict[str, Any]:
    """Evaluate ``ckpt`` into ``<run>/eval``: ``ucm.eval.run.run_suites``
    (all suites, profile arguments) with per-item capture, then the
    adaptation protocol. Writes ``eval.json``, ``metrics.json``,
    ``qa_predictions.jsonl`` (by ``ucm.eval``), ``items.tsv``,
    ``adapt_steps.json`` and ``harness_eval.json``. Returns
    {"items", "g4_sha256", "values"}."""
    from .eval import run as R

    out = plan.run_dir / "eval"
    out.mkdir(parents=True, exist_ok=True)
    argv = profile.eval_argv(ckpt, data_dir, out, device, amp)
    args = R.build_parser().parse_args(argv)
    ctx = R.load_context(ckpt, data_dir, out, device=device, seed=0, amp=amp)
    suites = list(R.SUITES)
    with capture_eval(ctx, suites, lambda line: say(f"{plan.name} eval: {line}")) as cap:
        res = R.run_suites(ctx, suites, args, log=cap.log)
    label_eval_outputs(out, _label_of(plan))
    items: Items = {"P1": bpb_items(cap.text_calls.get("bpb", []), profile.chunks_per_item)}
    lines = _read_jsonl(out / "qa_predictions.jsonl")
    learned = qa_items_from_lines(lines, "train", "learned")
    items["P2"], items["P3"], items["P4"] = learned["acc"], learned["prec"], learned["rec"]
    items["S_qa_template"] = qa_items_from_lines(lines, "train", "template")["acc"]
    items["S_qa_learned_open_book"] = qa_items_from_lines(lines, "open_book", "learned")["acc"]
    for mid, h in PHYS_HORIZONS.items():
        items[mid] = physics_items(cap.rollouts, h)
    qa_train = (res["suites"].get("qa") or {}).get("train") or {}
    calib = (qa_train.get("learned") or {}).get("calibration")
    adapt = adaptation_protocol(ctx, plan, profile, calib, say)
    items.update(adapt["items"])
    write_json(out / "adapt_steps.json", {"label": _label_of(plan), **adapt["summary"]})
    write_items_tsv(out / "items.tsv", [(plan.arm, plan.seed, items)], _label_of(plan))
    template = sorted((json.dumps({k: v for k, v in ln.items() if "wall" not in k}, sort_keys=True)
                       for ln in lines if ln.get("parse") == "template"))
    edit = {k: v for k, v in (res["suites"].get("edit") or {}).items() if "wall" not in k}
    g4 = canonical_sha256({"template_lines": template, "template_adaptation": adapt["summary"].get(
        "template_adaptation_correct"), "edit": edit})
    values = {k: metric_from_items(METRICS[k], v) for k, v in items.items()}
    info = {"label": _label_of(plan), "ckpt": str(ckpt), "step": res.get("step"), "eval_argv": argv,
            "profile": profile.name, "g4_sha256": g4, "values": values,
            "stats": {k: (res["suites"].get("stats") or {}).get(k) for k in
                      ("s_per_step_forward", "macs_per_patch_measured", "peak_mem_mb", "params")},
            "plastic_rates": TH.plastic_rates(ctx.model)}
    write_json(out / "harness_eval.json", info)
    return {"items": items, "g4_sha256": g4, "values": values, "step": res.get("step")}


def _qa_header(label: str) -> dict[str, Any]:
    """First line of ``qa_predictions.jsonl`` in a dev run (no "condition" / "parse": readers skip it)."""
    return {"header": True, "label": label}


def label_eval_outputs(out_dir: Path, label: str) -> None:
    """Dev runs: add ``"label"`` to ``eval.json`` and ``metrics.json`` (written
    by ``ucm.eval.run.run_suites``) and make ``{"header": true, "label"}`` the
    first line of ``qa_predictions.jsonl``. Study outputs are left as they are."""
    if label == STUDY_LABEL:
        return
    for name in ("eval.json", "metrics.json"):
        d = read_json(out_dir / name)
        if d:
            d["label"] = label
            write_json(out_dir / name, d)
    qa = out_dir / "qa_predictions.jsonl"
    if qa.exists():
        text = qa.read_text(encoding="utf-8")
        first = text.split("\n", 1)[0]
        try:
            has = bool(first) and json.loads(first).get("label") == label
        except (json.JSONDecodeError, AttributeError):
            has = False
        if not has:
            TB._atomic_write_text(qa, json.dumps(_qa_header(label), sort_keys=True) + "\n" + text)


def _label_of(plan: RunPlan) -> str:
    return STUDY_LABEL if plan.tcfg.name == STUDY_CONFIG else DEV_LABEL


# --------------------------------------------------------------------------- items and results files

ITEM_COLUMNS = ("label", "arm", "seed", "metric", "item", "v0", "v1", "v2", "v3")
RESULT_COLUMNS = ("label", "arm", "rule", "seed", "metric", "family", "better", "value", "n_items", "run_status",
                  "step")


def _fmt(x: Any) -> str:
    if x is None:
        return ""
    if isinstance(x, float):
        return "nan" if not math.isfinite(x) else repr(x)
    return str(x)


def write_items_tsv(path: Path, runs: Sequence[tuple[str, int, Items]], label: str) -> None:
    """``items.tsv``: one row per run, metric and item (columns ``ITEM_COLUMNS``)."""
    rows = ["\t".join(ITEM_COLUMNS)]
    for arm, seed, items in runs:
        for mid in sorted(items, key=_metric_order):
            for iid, vals in items[mid]:
                v = list(vals) + [None] * (4 - len(vals))
                rows.append("\t".join([label, arm, str(seed), mid, iid] + [_fmt(x) for x in v[:4]]))
    TB._atomic_write_text(Path(path), "\n".join(rows) + "\n")


def read_items_tsv(path: Path) -> Items:
    """Inverse of ``write_items_tsv`` for one run's file: {metric: [(item, values)]}."""
    out: Items = {}
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    head = lines[0].split("\t")
    for line in lines[1:]:
        if not line:
            continue
        r = dict(zip(head, line.split("\t")))
        vals = tuple(float(r[c]) for c in ("v0", "v1", "v2", "v3") if r.get(c, "") != "")
        out.setdefault(r["metric"], []).append((r["item"], vals))
    return out


def _metric_order(mid: str) -> tuple[int, int, str]:
    if mid.startswith("P") and mid[1:].isdigit():
        return (0, int(mid[1:]), "")
    return (1, 0, mid)


def metric_value(kind: str, sums: np.ndarray) -> np.ndarray:
    """Metric value(s) from summed item columns ``sums`` [..., k].

    bpb: v0 nats / v1 bytes / ln 2; rate: v0 / v1; rmse_ratio: sqrt(v0 / v1);
    bpb_diff: (v0/v1 - v2/v3) / ln 2; rate_diff: (v0 - v1) / v2. An empty
    denominator gives NaN."""
    s = np.asarray(sums, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        if kind == "bpb":
            v = s[..., 0] / s[..., 1] / LN2
        elif kind == "rate":
            v = s[..., 0] / s[..., 1]
        elif kind == "rmse_ratio":
            v = np.sqrt(s[..., 0] / s[..., 1])
        elif kind == "bpb_diff":
            v = (s[..., 0] / s[..., 1] - s[..., 2] / s[..., 3]) / LN2
        elif kind == "rate_diff":
            v = (s[..., 0] - s[..., 1]) / s[..., 2]
        else:
            raise ValueError(f"unknown metric kind {kind!r}")
    return np.where(np.isfinite(v), v, np.nan)


def metric_from_items(spec: MetricSpec, items: Sequence[tuple[str, tuple]]) -> float:
    """Metric value over all ``items`` (NaN when there are none)."""
    if not items:
        return float("nan")
    k = max(len(v) for _, v in items)
    M = np.array([list(v) + [0.0] * (k - len(v)) for _, v in items], dtype=np.float64)
    return float(metric_value(spec.kind, M.sum(axis=0)))


# --------------------------------------------------------------------------- statistics (PREREG 7.2)

def holm(pvalues: Sequence[float]) -> np.ndarray:
    """Holm step-down adjusted p-values (NaN counts as 1)."""
    p = np.asarray([1.0 if (x is None or not math.isfinite(x)) else float(x) for x in pvalues], dtype=np.float64)
    m = p.size
    adj = np.empty(m)
    running = 0.0
    for rank, i in enumerate(np.argsort(p, kind="stable")):
        running = max(running, min(1.0, (m - rank) * p[i]))
        adj[i] = running
    return adj


def _counts(idx: np.ndarray, n: int) -> np.ndarray:
    """Count matrix [c, n] of item draws ``idx`` [c, n]."""
    c = idx.shape[0]
    flat = (idx + (np.arange(c)[:, None] * n)).ravel()
    return np.bincount(flat, minlength=c * n).reshape(c, n).astype(np.float64)


def orient(spec: MetricSpec, x: Any) -> Any:
    """Sign a difference X - A so that positive means X is better."""
    return -x if spec.better == "lower" else x


def bootstrap_tests(data: Mapping[tuple[str, int, str], tuple[list[str], np.ndarray]],
                    comparisons: Sequence[tuple[str, str]], specs: Sequence[MetricSpec], seeds: Sequence[int],
                    n_resamples: int = BOOT_RESAMPLES, rng_seed: int = BOOT_SEED,
                    chunk: int = BOOT_CHUNK) -> list[dict[str, Any]]:
    """Paired two-level bootstrap of PREREG.md section 7.2 (RNG order in the module docstring).

    ``data[(arm, seed, metric)] = (item ids, matrix [n_items, k])``; the item
    ids of a metric must be the same for every arm and seed (the rows are
    aligned by id). ``comparisons`` = [(X, reference)], e.g. ("B", "A").
    Returns one dict per (comparison, metric) with "delta", "delta_s"
    {seed: float}, "ci_low", "ci_high", "p", "n_items", "boot_finite"."""
    rng = np.random.default_rng(rng_seed)
    seeds = list(seeds)
    S = len(seeds)
    out: list[dict[str, Any]] = []
    for spec in specs:
        keys = [(a, s) for cmp in comparisons for a in cmp for s in seeds]
        have = all((a, s, spec.id) in data for a, s in keys)
        ids: list[str] = []
        mats: dict[tuple[str, int], np.ndarray] = {}
        if have:
            ids = sorted(data[(keys[0][0], keys[0][1], spec.id)][0])
            for a, s in set(keys):
                rid, M = data[(a, s, spec.id)]
                pos = {i: j for j, i in enumerate(rid)}
                if sorted(rid) != ids:
                    raise ValueError(f"{spec.id}: items of {a}-s{s} differ from the other runs")
                mats[(a, s)] = np.asarray(M, dtype=np.float64)[[pos[i] for i in ids]]
        n = len(ids)
        seed_draw = rng.integers(0, S, size=(n_resamples, S)) if S else np.zeros((n_resamples, 0), dtype=int)
        boot = {cmp: np.full(n_resamples, np.nan) for cmp in comparisons}
        if n > 0:
            for start in range(0, n_resamples, chunk):
                c = min(chunk, n_resamples - start)
                W = _counts(rng.integers(0, n, size=(c, n)), n)
                vals = {key: metric_value(spec.kind, W @ M) for key, M in mats.items()}
                for cmp in comparisons:
                    x, ref = cmp
                    per_seed = np.stack([orient(spec, vals[(x, s)] - vals[(ref, s)]) for s in seeds], axis=1)
                    boot[cmp][start:start + c] = np.take_along_axis(per_seed, seed_draw[start:start + c], 1).mean(1)
        for cmp in comparisons:
            x, ref = cmp
            if n > 0:
                ds = {s: 0.0 + float(orient(spec, metric_value(spec.kind, mats[(x, s)].sum(0))
                                      - metric_value(spec.kind, mats[(ref, s)].sum(0)))) for s in seeds}
            else:
                ds = {s: float("nan") for s in seeds}
            b = boot[cmp][np.isfinite(boot[cmp])]
            delta = float(np.mean(list(ds.values()))) if ds else float("nan")
            if b.size:
                lo, hi = (float(v) for v in np.percentile(b, [2.5, 97.5]))
                p = float(min(1.0, 2.0 * min(np.mean(b <= 0), np.mean(b >= 0))))
            else:
                lo = hi = p = float("nan")
            out.append({"comparison": f"{x}_vs_{ref}", "x": x, "ref": ref, "metric": spec.id, "better": spec.better,
                        "sesoi": spec.sesoi, "delta": delta, "delta_s": ds, "ci_low": lo, "ci_high": hi, "p": p,
                        "n_items": n, "n_resamples": int(n_resamples), "boot_finite": int(b.size)})
    return out


def classify(row: Mapping[str, Any], p_holm: float | None, alpha: float = ALPHA) -> dict[str, Any]:
    """Outcome of one test (PREREG.md section 7.2): win, loss, equivalent,
    non_inferior or inconclusive (``not_computed`` without a finite delta);
    also the separate flags "win", "loss", "non_inferior", "equivalent"."""
    sesoi = row.get("sesoi")
    delta, lo, hi = row["delta"], row["ci_low"], row["ci_high"]
    ds = list(row["delta_s"].values())
    if sesoi is None or not all(math.isfinite(v) for v in [delta, lo, hi] + ds):
        return {"win": False, "loss": False, "non_inferior": False, "equivalent": False, "outcome": "not_computed"}
    sig = p_holm is not None and math.isfinite(p_holm) and p_holm < alpha
    win = sig and delta > sesoi and all(v > 0 for v in ds)
    loss = sig and delta < -sesoi and all(v < 0 for v in ds)
    noninf = lo > -sesoi
    equiv = lo > -sesoi and hi < sesoi
    outcome = "win" if win else "loss" if loss else "equivalent" if equiv else "non_inferior" if noninf \
        else "inconclusive"
    return {"win": win, "loss": loss, "non_inferior": noninf, "equivalent": equiv, "outcome": outcome}


def primary_statistics(data: Mapping[tuple[str, int, str], tuple[list[str], np.ndarray]], arms: Sequence[str],
                       seeds: Sequence[int], n_resamples: int = BOOT_RESAMPLES) -> list[dict[str, Any]]:
    """The primary family: (X vs A for X in arms other than A) x P1-P12, Holm-adjusted together."""
    comps = [(x, "A") for x in arms if x != "A"]
    rows = bootstrap_tests(data, comps, PRIMARY, seeds, n_resamples=n_resamples)
    adj = holm([r["p"] for r in rows])
    for r, pa in zip(rows, adj):
        r["p_holm"] = float(pa) if math.isfinite(r["p"]) else float("nan")
        r.update(classify(r, r["p_holm"]))
    return rows


def secondary_statistics(data: Mapping[tuple[str, int, str], tuple[list[str], np.ndarray]], arms: Sequence[str],
                         seeds: Sequence[int], n_resamples: int = BOOT_RESAMPLES) -> list[dict[str, Any]]:
    """Descriptive, unadjusted: B vs C on P1-P12 and X vs A on the secondary metrics."""
    rows: list[dict[str, Any]] = []
    if "B" in arms and "C" in arms:
        rows += bootstrap_tests(data, [("B", "C")], PRIMARY, seeds, n_resamples=n_resamples)
    comps = [(x, "A") for x in arms if x != "A"]
    if "A" in arms and comps:
        rows += bootstrap_tests(data, comps, SECONDARY, seeds, n_resamples=n_resamples)
    for r in rows:
        r["p_holm"] = float("nan")
        r.update(classify(r, r["p"]))
    return rows


def decide(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Decision rule of PREREG.md section 8.2 on the primary ``rows``."""
    by = {(r["x"], r["metric"]): r for r in rows}
    pids = [m.id for m in PRIMARY]
    layer_s: dict[str, Any] = {}
    beats = []
    for x in ("B", "C"):
        if not any(k[0] == x for k in by):
            continue
        wins = sum(1 for m in pids if by.get((x, m), {}).get("win"))
        noninf = all(by.get((x, m), {}).get("non_inferior") for m in pids)
        layer_s[x] = {"wins": wins, "non_inferior_all": noninf, "beats_backprop": wins >= 1 and noninf}
        if layer_s[x]["beats_backprop"]:
            beats.append(x)
    if not beats:
        choice, note = "A", "no rule beats backprop; backprop stays (ties go to the incumbent)"
    elif len(beats) == 1:
        choice, note = beats[0], f"{beats[0]} beats backprop and carries"
    elif layer_s["B"]["wins"] != layer_s["C"]["wins"]:
        choice = max(beats, key=lambda x: layer_s[x]["wins"])
        note = f"both beat backprop; {choice} has more wins"
    else:
        choice, note = "tie", ("both beat backprop with equal wins: apply the tie-breaks of PREREG.md 8.2 step 4 "
                               "(B vs C on P1, seconds per step, peak memory, FLOPs) from secondary.tsv and "
                               "compute.tsv")
    out: dict[str, Any] = {"layer_S": {"choice": choice, "note": note, "arms": layer_s}}
    if any(k[0] == "D" for k in by):
        win = [m for m in LAYER_F_WIN if by.get(("D", m), {}).get("win")]
        nonin = all(by.get(("D", m), {}).get("non_inferior") for m in LAYER_F_NONINF)
        out["layer_F"] = {"plastic_on": bool(win) and nonin, "wins_P8_P10": win, "non_inferior_rest": nonin}
    return out


STAT_COLUMNS = ("label", "comparison", "metric", "better", "sesoi", "delta", "delta_s", "ci_low", "ci_high", "p_raw",
                "p_holm", "win", "loss", "non_inferior", "equivalent", "outcome", "n_items", "n_resamples")


def write_stats_tsv(path: Path, rows: Sequence[Mapping[str, Any]], label: str) -> None:
    """``stats.tsv`` / ``secondary.tsv`` (columns ``STAT_COLUMNS``)."""
    lines = ["\t".join(STAT_COLUMNS)]
    for r in rows:
        ds = ",".join(f"{s}:{_fmt(v)}" for s, v in r["delta_s"].items())
        lines.append("\t".join([label, r["comparison"], r["metric"], r["better"], _fmt(r["sesoi"]), _fmt(r["delta"]),
                                ds, _fmt(r["ci_low"]), _fmt(r["ci_high"]), _fmt(r["p"]), _fmt(r.get("p_holm")),
                                _fmt(r["win"]), _fmt(r["loss"]), _fmt(r["non_inferior"]), _fmt(r["equivalent"]),
                                r["outcome"], str(r["n_items"]), str(r["n_resamples"])]))
    TB._atomic_write_text(Path(path), "\n".join(lines) + "\n")


# --------------------------------------------------------------------------- gates (PREREG 7.4)

def init_sha256(mcfg: "ModelConfig", seed: int) -> str:
    """sha256 of the step-0 values of every shared parameter (gate G5):
    ``set_seeds(seed)`` then ``UnifiedModel(mcfg)``, as every trainer does;
    D's eta / lambda parameters are left out."""
    import torch

    from .model.model import UnifiedModel

    TB.set_seeds(int(seed), True)
    model = UnifiedModel(mcfg)
    h = hashlib.sha256()
    for name, p in sorted(model.named_parameters()):
        if name.endswith(("eta_raw", "lambda_raw")):
            continue
        t = p.detach().to("cpu", torch.float32).contiguous()
        h.update(name.encode("utf-8"))
        h.update(t.numpy().tobytes())
    return h.hexdigest()


def replay_digest(plan: RunPlan, data_dir: Path, steps: Sequence[int], cache_dir: Path) -> dict[int, str]:
    """Running batch digest after each of ``steps`` batches of ``plan``'s batcher (gate G3)."""
    from .reason import make_codebooks

    cb = make_codebooks(plan.mcfg.hv_dim, seed=plan.mcfg.hv_seed, kind=plan.mcfg.hv_kind)
    batcher = TB.build_batcher(plan.mcfg, plan.tcfg, data_dir, cache_dir, cb)
    want = sorted(set(int(s) for s in steps))
    out: dict[int, str] = {}
    d: str | None = None
    for k in range(1, (want[-1] if want else 0) + 1):
        d = LR.batch_digest(d, batcher.next_batch())
        if k in want:
            out[k] = d
    if 0 in want:
        out[0] = None  # type: ignore[assignment]
    return out


def check_gates(plans: Sequence[RunPlan], records: Mapping[str, Mapping[str, Any]], data_dir: Path,
                freeze: Mapping[str, Any], cache_dir: Path, study: bool = False) -> list[dict[str, Any]]:
    """Gates G1-G5 of PREREG.md section 7.4 plus item alignment. ``records[run]``
    holds the run's manifest ("manifest"), config.json ("config"), harness
    state, "g4_sha256" and "items". G1 and G2 compare with FREEZE.md's
    ``data_manifest_sha256`` / ``shared_config_sha256``; with ``study`` a
    missing FREEZE.md value leaves the gate open (in development, without
    FREEZE.md, they check that the runs agree with each other). Returns rows
    {"gate", "scope", "status" ("closed" = passed, "open"), "detail"}."""
    rows: list[dict[str, Any]] = []

    def add(gate: str, scope: str, ok: bool, detail: str) -> None:
        rows.append({"gate": gate, "scope": scope, "status": "closed" if ok else "open", "detail": detail})

    data_sha = {p.name: (records[p.name]["manifest"].get("data") or {}).get("manifest_sha256") for p in plans}
    want = freeze.get("data_manifest_sha256")
    ok = (len(set(data_sha.values())) == 1 and None not in data_sha.values()
          and (want in data_sha.values() if (study or want is not None) else True))
    add("G1", "all", ok, f"data manifest sha256 {sorted(set(map(str, data_sha.values())))}"
        + (f"; FREEZE {want}" if want else ("; FREEZE value missing" if study else "")))
    shared = {p.name: shared_config_sha256(records[p.name]["config"]) for p in plans}
    want = freeze.get("shared_config_sha256")
    ok = len(set(shared.values())) == 1 and (want in shared.values() if (study or want is not None) else True)
    add("G2", "all", ok, f"shared_config_sha256 {sorted(set(shared.values()))}"
        + (f"; FREEZE {want}" if want else ("; FREEZE value missing" if study else "")))
    for seed in sorted({p.seed for p in plans}):
        ps = [p for p in plans if p.seed == seed]
        dig = {p.name: records[p.name]["manifest"].get("batch_sha256") for p in ps}
        stp = {p.name: int((records[p.name]["manifest"].get("final") or {}).get("step") or 0) for p in ps}
        if len(set(stp.values())) == 1:
            ok = len(set(dig.values())) == 1 and None not in dig.values()
            detail = f"{len(ps)} runs, {stp[ps[0].name]} steps, digests {'equal' if ok else dig}"
        else:
            rep = replay_digest(ps[0], data_dir, list(stp.values()), cache_dir)
            ok = all(dig[n] == rep.get(stp[n]) for n in dig)
            detail = f"steps differ {stp}; each digest checked against a replay of the shared batch sequence"
        add("G3", f"seed {seed}", ok, detail)
        g4 = {p.name: records[p.name].get("g4_sha256") for p in ps}
        add("G4", f"seed {seed}", len(set(g4.values())) == 1 and None not in g4.values(),
            f"template-parse outputs {sorted(set(map(str, g4.values())))}")
        g5 = {p.name: init_sha256(p.mcfg, p.seed) for p in ps}
        add("G5", f"seed {seed}", len(set(g5.values())) == 1, f"step-0 shared parameters {sorted(set(g5.values()))}")
    g4_all = {records[p.name].get("g4_sha256") for p in plans}
    add("G4", "all", len(g4_all) == 1 and None not in g4_all, f"{len(g4_all)} distinct template-parse outputs")
    for spec in PRIMARY:
        sets = {p.name: tuple(sorted(i for i, _ in records[p.name]["items"].get(spec.id, []))) for p in plans}
        n = {len(v) for v in sets.values()}
        add("items", spec.id, len(set(sets.values())) == 1 and 0 not in n, f"items per run {sorted(n)}")
    return rows


# --------------------------------------------------------------------------- compute (PREREG 3.3)

def seconds_per_step(log_path: Path, start_step: int = 1001) -> float:
    """Median over steps >= ``start_step`` (all steps when none) of the
    elapsed seconds between consecutive ``train.jsonl`` records divided by
    the steps between them (segments of a resumed run are joined; a
    negative difference, i.e. a restart, is skipped)."""
    recs = [r for r in _read_jsonl(log_path) if "elapsed_s" in r and "step" in r]
    rates_all, rates = [], []
    for a, b in zip(recs, recs[1:]):
        ds, dt = b["step"] - a["step"], b["elapsed_s"] - a["elapsed_s"]
        if ds > 0 and dt > 0:
            rates_all.append(dt / ds)
            if b["step"] >= start_step:
                rates.append(dt / ds)
    use = rates or rates_all
    return float(np.median(use)) if use else float("nan")


def plastic_update_share(model_cfg: Mapping[str, Any]) -> float:
    """D's extra training work in forward units (PREREG.md section 3.3): the
    vector-Jacobian product through the F recurrence that only D runs
    (``plastic_grad_through_F``), 2 x the plastic update's MACs
    (``n_levels * top_k_columns * column_width^2`` per patch) over the
    analytic forward MACs per patch."""
    from .eval import metrics as M

    if not model_cfg.get("plastic", True):
        return 0.0
    upd = int(model_cfg["n_levels"]) * int(model_cfg["top_k_columns"]) * int(model_cfg["column_width"]) ** 2
    return 2.0 * upd / M.analytic_macs_per_patch(model_cfg, 0)["total"]


def flops_units(rule: str, rule_config: Mapping[str, Any], model_cfg: Mapping[str, Any] | None = None) -> float:
    """Training units per step in forward passes (PREREG.md section 3.3; a
    forward counts 1, a vector-Jacobian product 2), as the code runs them:

    * A ("bp"): 3 (forward, backward);
    * D ("hybrid"): 3 + ``plastic_update_share`` (needs ``model_cfg``);
    * B ("pc"): ``5 + 4 n_inf`` with ``step_control = "backtrack"``,
      ``5 + 3 n_inf`` with "fixed": the forward pass for the held constants
      (1) and the float32 recompute of the initial nodes (1); per inference
      step the energy (1), its VJP with respect to the nodes (2) and, with
      backtracking, the energy at the trial values (1); then the energy at
      the final nodes (1) and the local weight gradients (2);
    * C ("ff"): 6 (positive and negative passes, each with its local gradients).
    """
    if rule == "pc":
        per = 4.0 if rule_config.get("step_control", "backtrack") == "backtrack" else 3.0
        return 5.0 + per * float(rule_config.get("inference_iters", 0))
    if rule == "ff":
        return 6.0
    if rule == "hybrid":
        return 3.0 + (plastic_update_share(model_cfg) if model_cfg is not None else 0.0)
    return 3.0


COMPUTE_COLUMNS = ("label", "arm", "rule", "seed", "status", "steps", "capped", "train_wall_s", "s_per_step_median",
                   "peak_mem_mb", "flops_units", "macs_per_byte", "train_flops_per_byte", "eval_s_per_step_forward")


def compute_rows(plans: Sequence[RunPlan], records: Mapping[str, Mapping[str, Any]], label: str) -> list[list[str]]:
    """Rows of ``compute.tsv`` (descriptive)."""
    from .eval import metrics as M

    rows = []
    for p in plans:
        rec = records[p.name]
        st, man = rec["state"], rec["manifest"]
        tdir = (p.run_dir / st.get("train_dir", ".")).resolve()
        macs = M.analytic_macs_per_patch(p.mcfg.to_dict(), 0)["total"] / float(p.mcfg.patch_bytes)
        units = flops_units(p.rule, p.rule_config, p.mcfg.to_dict())
        ev = rec.get("eval_info", {}).get("stats", {}) or {}
        rows.append([label, p.arm, p.rule, str(p.seed), st.get("status", ""),
                     _fmt((man.get("final") or {}).get("step")), _fmt(bool(st.get("capped"))),
                     _fmt(st.get("wall_s")), _fmt(seconds_per_step(tdir / "logs" / "train.jsonl")),
                     _fmt(man.get("peak_mem_mb")), _fmt(units), _fmt(macs), _fmt(2.0 * units * macs),
                     _fmt(ev.get("s_per_step_forward"))])
    return rows


# --------------------------------------------------------------------------- orchestration

def _load_records(plans: Sequence[RunPlan]) -> dict[str, dict[str, Any]]:
    """Per run: harness state, manifest and config of the training directory, eval info and items."""
    out = {}
    for p in plans:
        st = read_json(p.run_dir / "harness.json")
        tdir = (p.run_dir / st.get("train_dir", ".")).resolve()
        info = read_json(p.run_dir / "eval" / "harness_eval.json")
        items_path = p.run_dir / "eval" / "items.tsv"
        out[p.name] = {"state": st, "manifest": read_json(tdir / "manifest.json"),
                       "config": read_json(tdir / "config.json"), "eval_info": info,
                       "g4_sha256": info.get("g4_sha256"),
                       "items": read_items_tsv(items_path) if items_path.exists() else {}}
    return out


def _data_for_stats(plans: Sequence[RunPlan], records: Mapping[str, Mapping[str, Any]]) -> dict:
    data: dict[tuple[str, int, str], tuple[list[str], np.ndarray]] = {}
    for p in plans:
        for mid, its in records[p.name]["items"].items():
            if not its:
                continue
            k = max(len(v) for _, v in its)
            data[(p.arm, p.seed, mid)] = ([i for i, _ in its],
                                          np.array([list(v) + [0.0] * (k - len(v)) for _, v in its]))
    return data


def write_results(out: Path, plans: Sequence[RunPlan], records: Mapping[str, Mapping[str, Any]], label: str) -> None:
    """``items.tsv`` (all runs) and ``results.tsv`` (one row per arm x seed x metric)."""
    write_items_tsv(out / "items.tsv", [(p.arm, p.seed, records[p.name]["items"]) for p in plans], label)
    lines = ["\t".join(RESULT_COLUMNS)]
    for p in plans:
        rec = records[p.name]
        step = (rec["manifest"].get("final") or {}).get("step")
        status = rec["state"].get("status", "")
        for spec in PRIMARY + SECONDARY:
            its = rec["items"].get(spec.id, [])
            fam = "primary" if spec in PRIMARY else "secondary"
            lines.append("\t".join([label, p.arm, p.rule, str(p.seed), spec.id, fam, spec.better,
                                    _fmt(metric_from_items(spec, its)), str(len(its)), status, _fmt(step)]))
        for lvl, r in sorted(((rec["eval_info"].get("plastic_rates") or {})).items()):
            for key in ("eta", "lambda"):
                lines.append("\t".join([label, p.arm, p.rule, str(p.seed), f"S_{key}_{lvl}", "secondary", "",
                                        _fmt(float(r[key])), "0", status, _fmt(step)]))
    TB._atomic_write_text(out / "results.tsv", "\n".join(lines) + "\n")


#: ``.gitignore`` written into ``--out`` before anything else. While the
#: study runs, the whole directory is ignored, so the trainers' clean-tree
#: check (``local_rules.check_hard_rule``) is not tripped by the harness's
#: own outputs. To commit the results afterwards (PREREG.md section 13),
#: replace the "*" line with the patterns in the comment.
GITIGNORE = """# Written by ucm.experiments_s1. While runs are in progress everything here is ignored,
# so the study's clean-tree check only sees the code. To commit the results afterwards
# (PREREG.md section 13), replace the next line with these patterns (checkpoints, caches
# and physics episodes are never committed):
#   runs/*/ckpt/  runs/*/cache/  runs/*/eval/cache/  runs/*/branches/  runs/*/retry*/  cache/
*
"""


def _gitignore(out: Path) -> None:
    path = out / ".gitignore"
    if not path.exists():
        TB._atomic_write_text(path, GITIGNORE)


def plan_summary(config: str, arms: Sequence[str], seeds: Sequence[int], arm_params: Mapping[str, Any] | None,
                 steps: int | None = None) -> dict[str, Any]:
    """Budget and config hashes of the plans, for FREEZE.md (``--plan-only``):
    {"config", "budget", "shared_config_sha256", "runs": {name: {"config_sha256", "lr", "rule_config"}}}.
    Trains and writes nothing."""
    study = config == STUDY_CONFIG
    plans = build_plans(config, arms, seeds, Path("plan-only"), arm_params, steps=steps, amp=study, study=study)
    budget = check_budgets(plans)
    shared = {shared_config_sha256(p.config_dict()) for p in plans}
    return {"config": config, "budget": budget, "shared_config_sha256": sorted(shared),
            "runs": {p.name: {"config_sha256": canonical_sha256(p.config_dict()), "lr": p.tcfg.lr,
                              "rule_config": p.rule_config} for p in plans}}


def _plastic_checkpoint_mode() -> dict[str, Any]:
    """``model.config.plastic_checkpoint_mode()`` (PREREG.md Amendment 6)."""
    from .model.config import plastic_checkpoint_mode

    return plastic_checkpoint_mode()


def run_timing_probe(args: argparse.Namespace, arms: Sequence[str], seeds: Sequence[int],
                     say: Callable[[str], None] | None = None) -> int:
    """``--timing-probe`` (PREREG.md Amendment 1): ``ucm.probe.run_probe`` with
    the s1 and smoke presets (``--config s1``) or the given dev preset, one dev
    seed and an ``--out`` named dev-probe-*. Refuses ``--study``."""
    from . import probe as PR

    if len(seeds) != 1:
        raise ValueError(f"--timing-probe takes one dev seed, got {list(seeds)}")
    for flag in ("plan_only", "train_only"):
        if getattr(args, flag, False):
            raise ValueError(f"--timing-probe and --{flag.replace('_', '-')} exclude each other")
    configs = ("s1", "smoke") if args.config == STUDY_CONFIG else (args.config,)
    PR.run_probe(Path(args.data), Path(args.out), args.device, bool(args.amp), configs, arms, seeds[0],
                 int(getattr(args, "probe_steps", None) or PR.DEFAULT_STEPS),
                 int(PR.DEFAULT_WARMUP if getattr(args, "probe_warmup", None) is None else args.probe_warmup),
                 study=bool(args.study), say=say or print,
                 study_data=Path(args.probe_study_data) if getattr(args, "probe_study_data", None) else None)
    return 0


def budget_settings(args: argparse.Namespace, freeze: Mapping[str, Any], study: bool) -> dict[str, Any] | None:
    """The budget pause rule's settings (PREREG.md Amendment 1 item e), or None
    when it is off. Study: on whenever FREEZE.md has a "projection" (the
    guard requires one); $/h from ``--usd-per-hour`` or FREEZE.md, budget
    from ``--budget-usd`` or the projection (60 USD). Development: on with
    ``--budget-usd`` and ``--budget-projection`` (a ``ucm.budget plan`` output)."""
    from . import budget as BU

    if study:
        proj = freeze.get("projection")
        if not isinstance(proj, dict):
            return None
        rate = args.usd_per_hour if args.usd_per_hour is not None else freeze.get("usd_per_hour")
        base = float(proj.get("spent_usd") or 0.0)
    else:
        if args.budget_usd is None:
            return None
        if not args.budget_projection:
            raise ValueError("--budget-usd in development needs --budget-projection (a ucm.budget plan output)")
        d = read_json(Path(args.budget_projection))
        frag = d.get("fragment") if isinstance(d.get("fragment"), dict) else d
        proj = frag.get("projection")
        if not isinstance(proj, dict):
            raise ValueError(f"{args.budget_projection}: no projection")
        rate = args.usd_per_hour if args.usd_per_hour is not None else frag.get("usd_per_hour")
        base = float(args.spent_usd or 0.0)
    if rate is None or not float(rate) > 0:
        raise ValueError("the budget rule needs --usd-per-hour > 0")
    if args.budget_usd is not None:
        budget = float(args.budget_usd)
    else:
        budget = BU.BUDGET_USD if study else float(proj.get("budget_usd", BU.BUDGET_USD))
    return {"projection": proj, "usd_per_hour": float(rate), "budget_usd": budget,
            "accept_overrun": bool(getattr(args, "accept_overrun", False)),
            "ledger": str(args.ledger) if getattr(args, "ledger", None) else None, "spent_base": base}


def spent_so_far(money: Mapping[str, Any], plans: Sequence[RunPlan], running_s: float = 0.0) -> tuple[float, str]:
    """(spent USD, source): the ledger (``--ledger``; a phase in progress counts
    until now), else the frozen spend plus this study's own training and
    evaluation wall-clock x $/h (``running_s``: the segment in progress)."""
    from . import budget as BU

    if money["ledger"]:
        return BU.ledger_spend(money["ledger"])["spent_usd"], "ledger"
    wall = float(running_s)
    for p in plans:
        st = read_json(p.run_dir / "harness.json")
        wall += _segment_wall(st) + float(st.get("eval_wall_s") or 0.0)
    return money["spent_base"] + money["usd_per_hour"] * wall / 3600.0, "frozen spend + this study's wall-clock"


#: Seconds between two looks of the K1 watcher at the train log (tests lower it).
K1_POLL_S = 10.0


class K1Stop(Exception):
    """Contingency K1 fired at step 1,500 of A on the first seed (PREREG.md Amendment 1, A1.7)."""

    def __init__(self, step: int):
        super().__init__(f"K1 stopped the run at step {step}")
        self.step = int(step)


@contextlib.contextmanager
def k1_watch(log_path: Path, fired: dict[str, Any], decide: Callable[[Path], dict[str, Any]],
             box: dict[str, Any], at_step: int, poll_s: float | None = None) -> Iterator[None]:
    """While a run trains: every ``poll_s`` seconds read the last logged step of
    ``log_path`` (step and elapsed_s only); once it is >= ``at_step``, call
    ``decide(log_path)`` once (``ucm.budget.k1_decision``) and store the result
    in ``box["decision"]``. When K1 fired, set ``fired["k1"]`` and send SIGINT
    to the main thread: the trainers stop at the next step boundary with a
    checkpoint, like the wall-clock cap (``wall_clock_cap``)."""
    from . import budget as BU

    import _thread

    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(K1_POLL_S if poll_s is None else poll_s):
            try:
                last, _ = BU.log_progress(log_path)
                if last < at_step:
                    continue
                d = decide(log_path)
            except Exception as exc:  # noqa: BLE001 - reported to the operator, never stops training
                box["error"] = f"{type(exc).__name__}: {exc}"
                return
            box["decision"] = d
            if d.get("triggered"):
                fired["k1"] = True
                _thread.interrupt_main(signal.SIGINT)
            return

    t = threading.Thread(target=loop, name="k1-watch", daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(timeout=30)


def budget_gate(money: Mapping[str, Any], out: Path, plans: Sequence[RunPlan], steps: int,
                log: Callable[[str], None], local: bool = False) -> dict[str, Any] | None:
    """At a run boundary: spent (``--ledger``, else the frozen spend plus this
    study's own training and evaluation wall-clock x $/h) plus the projected
    cost of what is left (``ucm.budget.running_projection``). Logs it; returns
    the projection when it exceeds the budget and ``--accept-overrun`` is not
    given (the caller pauses), else None. ``local`` (PREREG.md Amendment 4, no
    budget limit): logs the spend and the time left and never pauses."""
    from . import budget as BU

    arms = sorted({p.arm for p in plans}, key=ARMS.index)
    seeds = sorted({p.seed for p in plans})
    state = BU.runs_state(out, arms, seeds)
    spent, src = spent_so_far(money, plans)
    rp = BU.running_projection(money["projection"], steps, state, money["usd_per_hour"], spent, money["budget_usd"])
    if local:
        log(f"electricity: spent {rp['spent_usd']:.2f} USD ({src}); about {rp['remaining_hours']:.1f} h "
            f"(= {rp['remaining_hours'] / 24:.1f} days) of training and evaluation left, about "
            f"{rp['remaining_usd']:.2f} USD at {money['usd_per_hour']:.3f} USD/h; no budget or time limit on the "
            f"local path (PREREG.md Amendment 4)")
        return None
    msg = (f"budget: spent {rp['spent_usd']:.2f} USD ({src}); projected total {rp['total_usd']:.2f} USD of "
           f"{rp['budget_usd']:.2f} USD ({rp['remaining_hours']:.1f} h left at {money['usd_per_hour']:.3f} USD/h, "
           f"+{100 * rp['reserve']:.0f}% reserve)")
    log(msg)
    if rp["over"]:
        if money["accept_overrun"]:
            log("WARNING: the projection exceeds the budget; continuing because of --accept-overrun (owner decision)")
            return None
        return rp
    return None


K1_STEP_DEFAULT = 1500
K1_EXIT_NOTE = ("STOPPED by contingency K1 (PREREG.md Amendment 1, A1.7; exit code 4). Nothing else will run in "
                "this results directory. Send this output and the status output to the owner. The owner commits "
                "FREEZE.md with the new \"steps\" (or decides, when fewer than 10,000 steps would be needed); the "
                "study then restarts from scratch in a new results directory (a new --tag).")


def _k1_watch_factory(money: Mapping[str, Any], out: Path, plans: Sequence[RunPlan], plan: RunPlan,
                      freeze_steps: int, at_step: int, box: dict[str, Any]) -> Callable[[Path, dict], Any]:
    """The ``watch`` of ``ensure_trained`` for A on the first seed: K1 at
    ``at_step`` (1,500; a development run may set ``--k1-step``) from the
    median seconds per step over steps ``at_step / 3`` to ``at_step`` (500 to
    1,500) of its train log."""
    from . import budget as BU

    arms = sorted({p.arm for p in plans}, key=ARMS.index)
    seeds = sorted({p.seed for p in plans})

    def decide(log_path: Path) -> dict[str, Any]:
        _, s_a = BU.log_progress(log_path, max(1, at_step // 3), at_step)
        if s_a is None:
            _, s_a = BU.log_progress(log_path)
        if s_a is None:
            raise ValueError(f"no seconds per step in {log_path} yet")
        recs = BU._read_jsonl(Path(log_path))
        running = max((float(r["elapsed_s"]) for r in recs if "elapsed_s" in r), default=0.0)
        spent, _ = spent_so_far(money, plans, running_s=0.0 if money["ledger"] else running)
        state = BU.runs_state(out, arms, seeds)
        return BU.k1_decision(freeze_steps, s_a, money["projection"], state, money["usd_per_hour"], spent,
                              money["budget_usd"], first_a=plan.name)

    def factory(log_path: Path, fired: dict[str, Any]) -> Any:
        return k1_watch(log_path, fired, decide, box, at_step)

    return factory


def _k1_record(decision: Mapping[str, Any], run: str, at_step: int, stopped_at: int | None) -> dict[str, Any]:
    """Manifest record of a K1 check (the decision, where the run stopped, the operator message)."""
    from . import budget as BU

    return {"utc": utc_now(), "run": run, "check_step": int(at_step), "stopped_at_step": stopped_at,
            **dict(decision), "message": BU.format_k1(decision, run, at_step)}


def run_after_run_cmd(cmd: str, run: str, log: Callable[[str], None], timeout_s: float = 900.0) -> int | None:
    """``--after-run-cmd``: run ``cmd`` through the shell after ``run`` is
    evaluated (on RunPod: push the small results to the results branch). Its
    exit code is only reported; an error, a timeout or a non-zero exit code
    prints a warning and the study continues."""
    try:
        r = subprocess.run(cmd, shell=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"WARNING: the after-run command for {run} did not complete ({type(exc).__name__}); the study "
            f"continues")
        return None
    if r.returncode != 0:
        log(f"WARNING: the after-run command for {run} exited with code {r.returncode}; the study continues")
    return r.returncode


def run_experiment(args: argparse.Namespace, say: Callable[[str], None] | None = None) -> int:
    """Run the harness for parsed ``args`` (see ``build_parser``). Returns the exit code."""
    out = Path(args.out)
    arms = parse_arms(args.arms)
    seeds = parse_seeds(args.seeds)
    if getattr(args, "timing_probe", False):
        if getattr(args, "micro_batches", None):
            raise ValueError("--micro-batches does not apply to --timing-probe (the probe finds the count itself)")
        return run_timing_probe(args, arms, seeds, say)
    if getattr(args, "plan_only", False):
        params = read_json(Path(args.arm_config)).get("arms", {}) if args.arm_config else {}
        (say or print)(json.dumps(plan_summary(args.config, arms, seeds, params, args.steps), indent=2,
                                  sort_keys=True))
        return 0
    freeze_path = Path(args.freeze) if getattr(args, "freeze", None) else None
    guard = check_request(args.config, arms, seeds, args.study, out, args.device, freeze_path=freeze_path)
    study = guard["study"]
    label = guard["label"]
    prefix = "" if study else f"[{DEV_LABEL}] "
    emit = say or print

    def log(msg: str) -> None:
        emit(prefix + msg)

    if study:
        for flag in ("steps", "arm_config", "eval_profile", "max_hours", "resamples"):
            if getattr(args, flag, None) is not None:
                raise LR.HardRuleError(f"--{flag.replace('_', '-')} is a development option; the study uses the "
                                       f"registered values (PREREG.md, FREEZE.md)")
        if args.allow_open_gates:
            raise LR.HardRuleError("--allow-open-gates is a development option (PREREG.md section 7.4)")
        for flag in ("budget_projection", "spent_usd", "k1_step"):
            if getattr(args, flag, None) is not None:
                raise LR.HardRuleError(f"--{flag.replace('_', '-')} is a development option; the study reads its "
                                       f"projection from FREEZE.md and its spend from --ledger (Amendment 1)")
        if getattr(args, "train_only", False):
            raise LR.HardRuleError("--train-only is a development option; every study run is evaluated")
        if getattr(args, "micro_batches", None):
            raise LR.HardRuleError("--micro-batches is a development option; the study reads \"micro_batches\" "
                                   "from FREEZE.md only (contingency K2, PREREG.md Amendment 2)")
        arm_params = guard["freeze"]["arms"]
        steps = guard["freeze"].get("steps")
        micro = check_frozen_micro_batches(guard["freeze"])
        local = check_frozen_local_limits(guard["freeze"])        # Amendment 4: no cap, no K1, no budget pause
    else:
        arm_params = read_json(Path(args.arm_config)).get("arms", {}) if args.arm_config else {}
        if args.arm_config and not arm_params:
            raise ValueError(f"{args.arm_config}: needs {{\"arms\": {{...}}}}")
        steps = args.steps
        micro = parse_micro_batches(getattr(args, "micro_batches", None))
        local = False
    amp = bool(args.amp) or study
    plans = build_plans(args.config, arms, seeds, out, arm_params, steps=steps, amp=amp, study=study,
                        micro_batches=micro)
    if not study:
        for p in plans:
            if LR.is_study_config(p.mcfg, p.tcfg):
                raise LR.HardRuleError(f"{p.name}: resolves to the s1 study config (PREREG.md HARD RULE)")
    budget = check_budgets(plans)
    old = read_json(out / "manifest.json")
    k1_old = old.get("k1") if isinstance(old.get("k1"), dict) else None
    if k1_old and k1_old.get("triggered"):
        emit(prefix + str(k1_old.get("message") or "contingency K1 stopped this study"))
        emit(prefix + K1_EXIT_NOTE)
        return 4
    env = environment(args.device, amp)
    if study:
        check_study_inputs(guard["freeze"], Path(args.data), plans)
        check_study_gpu(guard["freeze"], env.get("gpu_name"), (old.get("env") or {}).get("gpu_name"))
    money = budget_settings(args, guard["freeze"], study)
    k1_step = int(getattr(args, "k1_step", None) or K1_STEP_DEFAULT)
    profile = PROFILES[args.eval_profile or args.config]
    if not study and args.eval_profile == STUDY_CONFIG:
        log("note: the s1 evaluation profile on a development run (allowed; the run stays dev/smoke)")
    out.mkdir(parents=True, exist_ok=True)
    _gitignore(out)
    man_path = out / "manifest.json"
    git = git_state(out)
    manifest: dict[str, Any] = {
        "label": label, "study": study, "config": args.config, "arms": arms, "seeds": seeds,
        "command": ["python", "-m", "ucm.experiments_s1", *getattr(args, "argv", [])],
        "git": git, "freeze": {"path": str(freeze_path or FREEZE_PATH), "sha256": guard["freeze_sha256"]},
        "data": TB.data_hashes(args.data), "budget": budget, "eval_profile": profile.__dict__,
        "config_hashes": {p.name: {"config_sha256": canonical_sha256(p.config_dict()),
                                   "shared_config_sha256": shared_config_sha256(p.config_dict())} for p in plans},
        "arm_params": {a: {"lr": next(p.tcfg.lr for p in plans if p.arm == a),
                           "rule_config": next(p.rule_config for p in plans if p.arm == a)} for a in arms},
        "micro_batches": {a: next(p.micro_batches for p in plans if p.arm == a) for a in arms},
        # PREREG.md Amendment 6: the plastic loop's recompute segment (arm D's backward; in no config hash)
        "plastic_checkpoint": _plastic_checkpoint_mode(),
        "env": env, "started_utc": old.get("started_utc") or utc_now(),
        "invocations": list(old.get("invocations") or []) + [utc_now()], "finished_utc": None,
        "runs": {}, "statistics": None,
        "budget_rule": None if money is None else {k: money[k] for k in ("usd_per_hour", "budget_usd",
                                                                          "accept_overrun", "ledger")},
        # history across invocations (PREREG.md Amendment 1, A1.5): never rebuilt, only appended to
        "budget_events": list(old.get("budget_events") or []),
        "budget_pause": old.get("budget_pause"), "k1": k1_old,
    }
    if local:
        manifest["limits"] = {"local_limits": "none", "wall_clock_cap": None, "k1": "not applied",
                              "budget_pause": "not applied", "source": "FREEZE.md (PREREG.md Amendment 4)"}
    if money is not None:
        now = utc_now()
        if not any(e.get("event") == "registered" for e in manifest["budget_events"]):
            proj = money["projection"]
            manifest["budget_events"].append({
                "event": "registered", "utc": now,
                "source": "FREEZE.md projection" if study else "--budget-projection (development)",
                "budget_usd": proj.get("budget_usd"), "reserve": proj.get("reserve"),
                "usd_per_hour": (guard["freeze"].get("usd_per_hour") if study else money["usd_per_hour"]),
                **({"local_limits": "none"} if local else {})})
        manifest["budget_events"].append({"event": "invocation", "utc": now,
                                          **{k: money[k] for k in ("budget_usd", "accept_overrun", "usd_per_hour",
                                                                   "ledger")},
                                          **({"local_limits": "none"} if local else {})})
    clash = sorted(k for k, v in (old.get("config_hashes") or {}).items()
                   if k in manifest["config_hashes"] and manifest["config_hashes"][k] != v)
    if clash:
        raise ValueError(f"{out} holds runs {clash} with other configs; use a new --out")
    old_freeze = (old.get("freeze") or {}).get("sha256")
    if study and old_freeze and old_freeze != guard["freeze_sha256"]:
        raise LR.HardRuleError(f"{out} was started with FREEZE.md sha256 {old_freeze}; the file now has "
                               f"{guard['freeze_sha256']}. A change to FREEZE.md after the first study run is a "
                               f"deviation (PREREG.md section 9); restore the frozen file to resume")
    write_json(man_path, manifest)
    log(f"S1 harness: config {args.config}, arms {','.join(arms)}, seeds {seeds}, {budget['steps']} steps per run, "
        f"out {out}")
    if local:
        log(f"local path without limits (FREEZE.md \"local_limits\": \"none\", PREREG.md Amendment 4): every run "
            f"trains its {budget['steps']} steps however long it takes; no wall-clock cap, no contingency K1, no "
            f"budget pause; the electricity spend is recorded")
        if args.budget_usd is not None or getattr(args, "accept_overrun", False):
            log("note: --budget-usd and --accept-overrun have no effect on the local path (no budget pause)")

    w_a: float | None = None
    for p in plans:
        if money is not None and not read_json(p.run_dir / "harness.json").get("evaluated"):
            pause = budget_gate(money, out, plans, int(budget["steps"]), log, local=local)
            if pause is not None:
                manifest["budget_pause"] = {"utc": utc_now(), "before_run": p.name, **pause}
                manifest["budget_events"].append({"event": "pause", **manifest["budget_pause"]})
                write_json(man_path, manifest)
                log(f"PAUSED before {p.name} (PREREG.md Amendment 1): projected total {pause['total_usd']:.2f} USD "
                    f"exceeds the budget of {pause['budget_usd']:.2f} USD (spent {pause['spent_usd']:.2f} USD, "
                    f"remaining {pause['remaining_usd']:.2f} USD + {100 * pause['reserve']:.0f}% reserve). Nothing "
                    f"was dropped. Ask the owner; to continue rerun the same command with a raised --budget-usd or "
                    f"with --accept-overrun.")
                return 3
        cap_s: float | None
        if args.max_hours is not None:
            cap_s = float(args.max_hours) * 3600.0
        elif study and not local:
            cap_s = study_cap_s(w_a)
        else:
            cap_s = None                     # development, or the local path without limits (Amendment 4)
        k1_box: dict[str, Any] = {}
        watch = None
        if money is not None and not local and p.arm == "A" and p.seed == seeds[0] and manifest["k1"] is None:
            watch = _k1_watch_factory(money, out, plans, p, int(budget["steps"]), k1_step, k1_box)
        k1_stopped: int | None = None
        try:
            st = ensure_trained(p, Path(args.data), args.device, guard, cap_s, freeze_path, log,
                                verbose=args.verbose, watch=watch)
        except K1Stop as exc:
            k1_stopped = exc.step
        finally:
            if k1_box.get("error"):
                log(f"WARNING: the automatic K1 check of {p.name} did not complete ({k1_box['error']}); check K1 "
                    f"by hand with the status output (PREREG.md Amendment 1, A1.7)")
            if k1_box.get("decision"):
                manifest["k1"] = _k1_record(k1_box["decision"], p.name, k1_step, k1_stopped)
                manifest["budget_events"].append({"event": "k1", **manifest["k1"]})
                write_json(man_path, manifest)
                log(manifest["k1"]["message"])
        if manifest["k1"] and manifest["k1"].get("triggered"):
            log(K1_EXIT_NOTE)
            return 4
        if p.arm == "A" and p.seed == seeds[0]:
            w_a = reference_wall_s(st)       # W_A of section 6: A on the first seed, whatever its status
        if getattr(args, "train_only", False):
            log(f"{p.name}: trained ({st['status']}); --train-only: not evaluated")
            manifest["runs"][p.name] = {"status": st["status"], "capped": st.get("capped", False),
                                        "evaluated": False}
            write_json(man_path, manifest)
            continue
        if not st.get("evaluated"):
            t_ev = time.perf_counter()
            st = evaluate_planned(p, st, Path(args.data), profile, args.device, amp, log)
            st["eval_wall_s"] = float(st.get("eval_wall_s") or 0.0) + (time.perf_counter() - t_ev)
            write_json(p.run_dir / "harness.json", st)
        else:
            log(f"{p.name}: trained and evaluated; skipped")
        manifest["runs"][p.name] = {"status": st["status"], "capped": st.get("capped", False),
                                    "evaluated": st.get("evaluated", False)}
        write_json(man_path, manifest)
        if getattr(args, "after_run_cmd", None) and st.get("evaluated"):
            run_after_run_cmd(args.after_run_cmd, p.name, log)

    if getattr(args, "train_only", False):
        manifest.update(finished_utc=utc_now(), statistics={"written": False, "reason": "--train-only"})
        write_json(man_path, manifest)
        log(f"trained in {out} (--train-only: no evaluation, no statistics)")
        return 0
    records = _load_records(plans)
    write_results(out, plans, records, label)
    gates = check_gates(plans, records, Path(args.data), guard["freeze"], out / "cache" / "replay", study=study)
    TB._atomic_write_text(out / "gates.tsv", "\n".join(
        ["\t".join(("label", "gate", "scope", "status", "detail"))]
        + ["\t".join((label, g["gate"], g["scope"], g["status"], g["detail"])) for g in gates]) + "\n")
    TB._atomic_write_text(out / "compute.tsv", "\n".join(
        ["\t".join(COMPUTE_COLUMNS)] + ["\t".join(r) for r in compute_rows(plans, records, label)]) + "\n")
    open_gates = [g for g in gates if g["status"] == "open"]
    stats_info: dict[str, Any] = {"written": False}
    if "A" not in arms or len(arms) < 2:
        stats_info["reason"] = "statistics compare arms with A; run A and at least one other arm"
    elif open_gates and not args.allow_open_gates:
        stats_info["reason"] = f"{len(open_gates)} gate(s) open; statistics not written (PREREG.md 7.4)"
    else:
        data = _data_for_stats(plans, records)
        n_boot = int(args.resamples) if (not study and args.resamples) else BOOT_RESAMPLES
        prim = primary_statistics(data, arms, seeds, n_resamples=n_boot)
        write_stats_tsv(out / "stats.tsv", prim, label)
        write_stats_tsv(out / "secondary.tsv", secondary_statistics(data, arms, seeds, n_resamples=n_boot), label)
        write_json(out / "decision.json", {"label": label, **decide(prim),
                                           "open_gates_overridden": [g["gate"] for g in open_gates]})
        stats_info = {"written": True, "tests": len(prim), "resamples": n_boot,
                      "outcomes": {o: sum(1 for r in prim if r["outcome"] == o) for o in
                                   ("win", "loss", "equivalent", "non_inferior", "inconclusive", "not_computed")}}
    manifest.update(finished_utc=utc_now(), statistics=stats_info,
                    gates={f"{g['gate']}:{g['scope']}": g["status"] for g in gates})
    write_json(man_path, manifest)
    for g in open_gates:
        log(f"gate {g['gate']} ({g['scope']}) open: {g['detail']}")
    log(f"results in {out}: results.tsv, items.tsv, gates.tsv, compute.tsv"
        + (", stats.tsv, secondary.tsv, decision.json" if stats_info["written"] else f" ({stats_info['reason']})"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the CLI in the module docstring."""
    p = argparse.ArgumentParser(prog="python -m ucm.experiments_s1",
                                description="S1 learning-rule comparison harness (PREREG.md).")
    p.add_argument("--config", required=True, choices=CONFIGS, help="preset; s1 is the study config (needs --study)")
    p.add_argument("--data", required=True, help="prepared data directory")
    p.add_argument("--out", required=True, help="results directory (development: a name starting with dev-)")
    p.add_argument("--arms", default="A,B,C,D", help="comma list of A,B,C,D")
    p.add_argument("--seeds", required=True, help="comma list or range, e.g. 900,901,902 or 900-902")
    p.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    p.add_argument("--amp", action="store_true", help="fp16 autocast + GradScaler on CUDA (never bf16)")
    p.add_argument("--study", action="store_true", help="the registered study (needs --config s1, FREEZE.md, clean git)")
    p.add_argument("--freeze", default=None, help=argparse.SUPPRESS)
    p.add_argument("--steps", type=int, default=None, help="development: optimizer steps of every run")
    p.add_argument("--arm-config", default=None, help="development: JSON {\"arms\": {A: {lr, rule_config}, ...}}")
    p.add_argument("--eval-profile", default=None, choices=sorted(PROFILES), help="development: evaluation profile")
    p.add_argument("--max-hours", type=float, default=None, help="development: wall-clock cap per run")
    p.add_argument("--resamples", type=int, default=None, help="development: bootstrap resamples")
    p.add_argument("--allow-open-gates", action="store_true", help="development: write statistics with open gates")
    p.add_argument("--quiet", dest="verbose", action="store_false", help="no per-step trainer lines")
    p.add_argument("--plan-only", action="store_true",
                   help="print the budget and config hashes (for FREEZE.md) and exit; trains and writes nothing")
    p.add_argument("--timing-probe", action="store_true",
                   help="PREREG.md Amendment 1: time every arm (s1 and smoke with --config s1), one dev seed, "
                        "--out dev-probe-*; seconds per step and peak memory only; with --arms D: re-time arm D "
                        "only and merge it into the existing probe.json (Amendment 6)")
    p.add_argument("--probe-steps", type=int, default=None,
                   help="timing probe: steps per arm (default 150; the s1 probe takes exactly 150)")
    p.add_argument("--probe-warmup", type=int, default=None,
                   help="timing probe: discarded steps (default 30; the s1 probe takes exactly 30)")
    p.add_argument("--train-only", action="store_true", help="development: train, no evaluation or statistics")
    p.add_argument("--usd-per-hour", type=float, default=None,
                   help="budget rule: GPU price (study default: FREEZE.md usd_per_hour)")
    p.add_argument("--budget-usd", type=float, default=None,
                   help="budget rule: total budget (study default: FREEZE.md projection, 60 USD); raise it to "
                        "resume after a budget pause (owner decision)")
    p.add_argument("--accept-overrun", action="store_true",
                   help="budget rule: continue although the projection exceeds the budget (owner decision)")
    p.add_argument("--ledger", default=None, help="budget rule: spend ledger JSONL (python -m ucm.budget ledger)")
    p.add_argument("--budget-projection", default=None, help="development: a ucm.budget plan output")
    p.add_argument("--spent-usd", type=float, default=None, help="development: spend before this run")
    p.add_argument("--k1-step", type=int, default=None,
                   help="development: check contingency K1 at this step of A on the first seed (study: 1,500)")
    p.add_argument("--after-run-cmd", default=None,
                   help="shell command run after each evaluated run (RunPod: push the small results); its "
                        "errors print a warning and never stop the harness")
    p.add_argument("--probe-study-data", default=None,
                   help="timing probe: the study data directory; only its manifest's fact count is read")
    p.add_argument("--micro-batches", action="append", default=None, metavar="ARM=N",
                   help="development: contingency K2, train ARM with N (1, 2, 4, 8) micro-batches, e.g. D=2 or "
                        "B=2,D=4 (the study reads FREEZE.md's micro_batches)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: 0 when done, 2 on a usage error or a HARD RULE
    refusal, 3 when the budget rule paused the study at a run boundary
    (PREREG.md Amendment 1), 4 when contingency K1 stopped A on the first
    seed at step 1,500 (Amendment 1, A1.7), 130 when interrupted (rerun the
    same command to resume)."""
    args = build_parser().parse_args(argv)
    args.argv = list(argv) if argv is not None else sys.argv[1:]
    try:
        return run_experiment(args)
    except LR.HardRuleError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt as exc:
        print(f"interrupted: {exc or 'stopped; rerun the same command to resume'}", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
