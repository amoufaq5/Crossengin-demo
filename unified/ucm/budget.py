"""Budget plan and spend ledger of the S1 study on rented GPUs (PREREG.md Amendment 1).

Usage::

    # choose the GPU type and the step budget from timing probes (one probe.json per GPU type)
    python -m ucm.budget plan --probe probes/dev-probe-rtx5090/probe.json --probe probes/  \\
        --price "RTX 5090=<USD/h>" --price "A40=<USD/h>" [--ledger ledger.jsonl | --spent-usd 1.2] \\
        [--budget 60] [--reserve 0.15] [--eval-hours-per-run 1.0] [--b-inference-iters 16] \\
        [--tuning-done] [--out plan.json]

    # spend ledger on the persistent volume
    python -m ucm.budget ledger --file ledger.jsonl start --phase probe --gpu "NVIDIA A40" --usd-per-hour <USD/h>
    python -m ucm.budget ledger --file ledger.jsonl heartbeat --phase probe
    python -m ucm.budget ledger --file ledger.jsonl stop --phase probe
    python -m ucm.budget ledger --file ledger.jsonl add --usd 0.35 --note "pod idle between phases"
    python -m ucm.budget ledger --file ledger.jsonl import --from other-pod-ledger.jsonl --prefix pod-a40
    python -m ucm.budget ledger --file ledger.jsonl report [--freeze experiments/s1/FREEZE.md | --projection plan.json]
        [--results experiments/s1/results/<tag>]

Budget rule (PREREG.md Amendment 1, item d). For one GPU type at ``r`` USD per hour::

    s_eff(arm)  = s_per_step(arm) + overhead_s_per_step         (s1 preset, measured by the timing probe)
    training    = sum over the 4 arms of 3 seeds x steps x s_eff(arm)          [seconds]
    evaluation  = 12 runs x eval_hours_per_run                                 [hours, fixed allowance]
    projected   = spent + (1 + reserve) x (tuning_usd + r x (training + evaluation))

``spent`` is what the ledger has recorded so far (setup, probe and, once
done, tuning); ``tuning_usd`` is the projection of the tuning queue
(``tuning_projection``, zero once tuning is done and in ``spent``). The
reserve (15%) applies to everything not yet spent. The registered budget is
20,000 steps per run; when the projection at 20,000 steps exceeds the budget
(60 USD), the steps of every arm are reduced equally to
``floor(fit / 1000) * 1000`` (``fit`` = the largest step count whose
projection fits), at least 10,000; when 10,000 does not fit, the plan says
so and the study is not started. No arm, seed, metric or test is ever
dropped for budget.

``--probe`` takes a probe.json or a directory (every ``probe.json`` below
it). Prices are the ones the operator reads on the RunPod deploy page; no
price is built in.

GPU choice: among the probed types that fit at 20,000 steps, the one with
the lowest projected total (not the lowest hourly price); when none fits at
20,000, the type that allows the most steps (ties: the lower total).

``overhead_s_per_step`` covers the periodic validation pass, logging and
checkpoints (``overhead_a_steps_per_step`` of the probe times A's seconds
per step); see ``ucm.probe.overhead_a_steps``.

Contingency K1 (Amendment 1, A1.7) is decided by ``k1_decision`` from A101's
measured seconds per step at step 1,500 (the harness calls it then).

Contingency K2 (Amendment 2): a probe variant that needed micro-batches
records the smallest count that fit and its seconds per step at that count;
``plan`` uses those times, prints the counts and puts them in the FREEZE.md
fragment (``"micro_batches"``). A variant that ran but stayed above the
headroom at every count (``"headroom_exceeded"``, not out of memory) is
planned at the smallest count that ran, with a warning: the owner decides,
never K3. Amendment 2 also allows the owner's local GPU as the one type,
priced at its electricity cost (``local_s1.sh``); time is then the binding
limit, and the plan warns when A101 projects more than 72 h (K1 time would
fire at step 1,500; A2.3).

Amendment 4 (local path only, ``plan --local``): no wall-clock cap, no K1
and no budget pause. The plan keeps the registered 20,000 steps whatever the
projection, plans the full tuning grid (the 8 USD tuning share does not
apply), prints the projected hours of every run, every arm and the whole
study instead of the 72 h / K1 lines, and its FREEZE.md fragment carries
``"local_limits": "none"``. The electricity spend is still projected and
recorded (ledger, status), never as a limit.

Amendment 4 also changed the memory read the probe times (fp16 pre-search
on CUDA), so probe.json records the read mode of each config
("memory_read"). ``plan --local`` refuses a probe without it or with another
mode than the ``s1`` preset's (a probe made before the amendment timed the
exact float32 scoring); the RunPod plan prints a WARNING for such a probe.

Amendment 5 changed arm B's training step (its reads after the first reuse
the step's memory candidates), so probe.json also records that
("memory_candidates"); ``plan --local`` refuses a probe without it (one made
before the amendment timed B with a full search at every read) and the
RunPod plan prints a WARNING, as for Amendment 4.

Amendment 6 changed arm D's training-time backward (the plastic loop is
recomputed in segments instead of stored: same results, far less GPU
memory), so probe.json records the segment ("plastic_checkpoint"; a full
probe, or ``bash $L probe --arms D``, which re-times only D and merges it
into the existing probe). ``plan --local`` refuses a probe without it or
with another segment than this code's, telling the owner to run
``bash $L probe --arms D``; the RunPod plan prints a WARNING. Before tuning
the smoke record is checked too (``plan_read_mode_issue``: the tuning
projection reads smoke's timings, and ``--arms D`` marks only the configs
it re-timed).

Nothing here reads a loss, a metric or an evaluation result: only seconds
per step, peak memory, prices and wall-clock.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

#: Amendment 1 constants. BUDGET_USD and RESERVE are the registered values: FREEZE.md's projection must
#: carry exactly these (``experiments_s1.check_frozen_budget``); a higher budget is possible only through the
#: harness's recorded ``--budget-usd`` or ``--accept-overrun`` (owner decisions).
BUDGET_USD = 60.0
RESERVE = 0.15
STEPS_REGISTERED = 20_000
STEPS_MIN = 10_000
STEPS_MAX = 50_000
STEP_QUANTUM = 1000
EVAL_HOURS_PER_RUN = 1.0
TUNING_SHARE_USD = 8.0
ARMS = ("A", "B", "C", "D")
N_SEEDS = 3
N_RUNS = len(ARMS) * N_SEEDS

#: Contingency K1 (A1.7): checked at step 1,500 of A on the first study seed, from the median seconds per
#: step over steps 500 to 1,500. K1 (time) fires when the FREEZE steps project more than 72 h for that run
#: and sets the steps to floor(48 h / s / 1000) * 1000; K1 (money) fires when the running projection exceeds
#: the budget and sets the steps by the A1.4 rule. Both: at least 10,000, else the owner decides.
K1_STEP = 1500
K1_FROM_STEP = 500
K1_TRIGGER_H = 72.0
K1_TARGET_H = 48.0

#: Amendment 4: the FREEZE.md field (and its only value) of the local path without time and budget limits.
LOCAL_LIMITS_KEY = "local_limits"
LOCAL_LIMITS_NONE = "none"
#: The local GPU type of Amendment 2 (A2.1), as it occurs in the GPU name the probe records (lower case).
LOCAL_GPU = "rtx 2060 super"


def is_local_gpu(name: Any) -> bool:
    """True when ``name`` is the local GPU type of Amendment 2 (case and spacing do not matter)."""
    return LOCAL_GPU in " ".join(str(name or "").lower().split())

#: Seconds without a heartbeat after which an open ledger session counts as ended at its last heartbeat.
LIVE_WINDOW_S = 900.0

PROBE_LABEL = "timing probe, not study"


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: str | Path) -> dict[str, Any]:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return d if isinstance(d, dict) else {}


# --------------------------------------------------------------------------- steps validation

def check_steps(steps: Any) -> int:
    """Amendment 1: FREEZE.md ``steps`` is an integer, a multiple of 1,000,
    and 10,000 <= steps <= 50,000. Returns it; raises ValueError."""
    if isinstance(steps, bool) or not isinstance(steps, int):
        if isinstance(steps, float) and steps.is_integer():
            steps = int(steps)
        else:
            raise ValueError(f"steps must be an integer, got {steps!r}")
    if steps % STEP_QUANTUM != 0:
        raise ValueError(f"steps must be a multiple of {STEP_QUANTUM}, got {steps}")
    if not STEPS_MIN <= steps <= STEPS_MAX:
        raise ValueError(f"steps must be in [{STEPS_MIN}, {STEPS_MAX}], got {steps}")
    return int(steps)


# --------------------------------------------------------------------------- probe access

def _variant(cfg_block: Mapping[str, Any], arm: str, b_inference_iters: int | None) -> Mapping[str, Any]:
    variants = cfg_block.get("variants") or {}
    if arm != "B":
        if arm not in variants:
            raise ValueError(f"the probe has no measurement of arm {arm}")
        return variants[arm]
    bs = {int(v["rule_config"]["inference_iters"]): v for k, v in variants.items() if v.get("arm") == "B"}
    if not bs:
        raise ValueError("the probe has no measurement of arm B")
    n = max(bs) if b_inference_iters is None else int(b_inference_iters)
    if n not in bs:
        raise ValueError(f"the probe has no measurement of B with inference_iters {n} (has {sorted(bs)})")
    return bs[n]


def s_per_step(probe: Mapping[str, Any], config: str, arm: str, b_inference_iters: int | None = None) -> float:
    """Median seconds per step of ``arm`` on ``config`` from a probe.json (B: at
    ``b_inference_iters``, default the largest measured, an upper bound)."""
    block = (probe.get("configs") or {}).get(config)
    if not block:
        raise ValueError(f"the probe has no {config!r} measurements")
    rec = _variant(block, arm, b_inference_iters)
    if rec.get("out_of_memory"):
        raise ValueError(f"probe {config}/{arm}: out of memory on this GPU even with the micro-batches the probe "
                         f"tried; contingency K2 (micro-batching, PREREG.md section 10, Amendment 2) is exhausted: K3 "
                         f"for D, otherwise an owner decision before a plan")
    v = float(rec["s_per_step"])
    if not (math.isfinite(v) and v > 0):
        raise ValueError(f"probe {config}/{arm}: s_per_step {v} is not a positive number")
    return v


def micro_batches_of(probe: Mapping[str, Any], config: str, arm: str, b_inference_iters: int | None = None) -> int:
    """Contingency K2 (Amendment 2): the smallest micro-batch count the probe
    found to fit for ``arm`` on ``config`` (1 for a probe without K2 retries).
    The probe's seconds per step of the arm were measured at that count."""
    block = (probe.get("configs") or {}).get(config) or {}
    rec = _variant(block, arm, b_inference_iters)
    n = rec.get("micro_batches")
    return int(n) if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 1


def headroom_exceeded_of(probe: Mapping[str, Any], config: str, arm: str,
                         b_inference_iters: int | None = None) -> bool:
    """Contingency K2 (Amendment 2, A2.4): True when the probe ran ``arm`` on
    ``config`` but its peak memory stayed above the headroom (90% of the
    GPU's memory) at every count up to 8. Not an out-of-memory fact (never
    K3): the plan warns and the owner decides."""
    block = (probe.get("configs") or {}).get(config) or {}
    try:
        rec = _variant(block, arm, b_inference_iters)
    except ValueError:
        return False
    return bool(rec.get("headroom_exceeded")) and not rec.get("out_of_memory")


def k1_time_preview(steps: int, s_eff: float) -> dict[str, Any]:
    """What contingency K1 (time, A1.7) would do to A101 at ``s_eff`` seconds
    per step (the probe's A plus the overhead): {"hours", "fires" (over 72 h),
    "steps" (floor(48 h / s / 1000) x 1000, at most ``steps``; None below the
    10,000 floor: an owner decision)}. A preview from probe timings only; the
    harness decides from A101's measured step times at step 1,500."""
    hours = int(steps) * float(s_eff) / 3600.0
    fires = hours > K1_TRIGGER_H
    k_steps: int | None = None
    if fires:
        q = min(int(steps), int(math.floor(K1_TARGET_H * 3600.0 / float(s_eff) / STEP_QUANTUM)) * STEP_QUANTUM)
        k_steps = q if q >= STEPS_MIN else None
    return {"hours": hours, "fires": fires, "steps": k_steps, "limit_hours": K1_TRIGGER_H}


def overhead_s_per_step(probe: Mapping[str, Any], config: str) -> float:
    """Validation, logging and checkpoint allowance per step (seconds): the
    probe's ``overhead_a_steps_per_step`` times A's seconds per step."""
    block = (probe.get("configs") or {}).get(config) or {}
    return float(block.get("overhead_a_steps_per_step", 0.0)) * s_per_step(probe, config, "A")


# --------------------------------------------------------------------------- tuning projection

def tuning_projection(probe: Mapping[str, Any], usd_per_hour: float, share_usd: float = TUNING_SHARE_USD,
                      grid: str | None = None) -> dict[str, Any]:
    """Projected tuning cost on this GPU from the probe's ``smoke`` timings.

    Every grid configuration (``ucm.tune.grid``) is a smoke run of
    ``ucm.tune.TUNE_STEPS`` steps on seed 900; the selected configuration
    of each arm is rerun on 901 and 902 (counted at the arm's most expensive
    grid configuration, an upper bound). ``grid`` None chooses by the
    Amendment 1 rule: the full registered grid when its projection is at most
    ``share_usd``, else the reduced grid (``ucm.tune.reduce_grid``).
    Returns {"grid", "hours", "usd", "full_usd", "reduced_usd", "runs"}."""
    from . import tune

    ov = overhead_s_per_step(probe, "smoke")

    def cost(kind: str) -> tuple[float, int]:
        secs, runs = 0.0, 0
        for arm in ARMS:
            per = []
            for c in tune.grid(arm, reduced=(kind == "reduced")):
                n = (c.get("rule_config") or {}).get("inference_iters") if arm == "B" else None
                per.append(tune.TUNE_STEPS * (s_per_step(probe, "smoke", arm, n) + ov))
            secs += sum(per) + len(tune.RERUN_SEEDS) * max(per)
            runs += len(per) + len(tune.RERUN_SEEDS)
        return secs, runs

    full_s, full_n = cost("full")
    red_s, red_n = cost("reduced")
    full_usd = usd_per_hour * full_s / 3600.0
    red_usd = usd_per_hour * red_s / 3600.0
    if grid is None:
        grid = "full" if full_usd <= share_usd else "reduced"
    if grid not in ("full", "reduced"):
        raise ValueError(f"grid must be full or reduced, got {grid!r}")
    secs, n = (full_s, full_n) if grid == "full" else (red_s, red_n)
    return {"grid": grid, "hours": secs / 3600.0, "usd": usd_per_hour * secs / 3600.0, "full_usd": full_usd,
            "reduced_usd": red_usd, "runs": n, "share_usd": share_usd}


# --------------------------------------------------------------------------- study projection

def study_seconds_per_step(probe: Mapping[str, Any], b_inference_iters: int | None = None) -> dict[str, float]:
    """{arm: s1 seconds per step} (B at ``b_inference_iters``, default its upper bound)."""
    return {a: s_per_step(probe, "s1", a, b_inference_iters) for a in ARMS}


def project_total(steps: int, sps: Mapping[str, float], overhead_s: float, usd_per_hour: float, spent_usd: float,
                  tuning_usd: float, eval_hours_per_run: float = EVAL_HOURS_PER_RUN, reserve: float = RESERVE,
                  n_seeds: int = N_SEEDS) -> dict[str, float]:
    """The Amendment 1 projection for ``steps`` per run (module docstring)."""
    train_s = sum(n_seeds * steps * (float(sps[a]) + overhead_s) for a in ARMS)
    eval_h = len(ARMS) * n_seeds * float(eval_hours_per_run)
    future = float(tuning_usd) + usd_per_hour * (train_s / 3600.0 + eval_h)
    return {"steps": steps, "training_hours": train_s / 3600.0, "eval_hours": eval_h,
            "study_usd": usd_per_hour * (train_s / 3600.0 + eval_h), "tuning_usd": float(tuning_usd),
            "spent_usd": float(spent_usd), "reserve_usd": reserve * future,
            "total_usd": float(spent_usd) + (1.0 + reserve) * future}


def fit_steps(sps: Mapping[str, float], overhead_s: float, usd_per_hour: float, spent_usd: float, tuning_usd: float,
              budget_usd: float = BUDGET_USD, eval_hours_per_run: float = EVAL_HOURS_PER_RUN,
              reserve: float = RESERVE, registered: int = STEPS_REGISTERED, minimum: int = STEPS_MIN,
              n_seeds: int = N_SEEDS) -> dict[str, Any]:
    """Steps per run under the budget rule: ``registered`` when it fits, else
    ``floor(fit / 1000) * 1000`` (all arms equal), None when even ``minimum``
    does not fit. Returns {"steps", "fits", "reduced", "fit_steps_exact", "at_registered", "at_steps"}."""
    at_reg = project_total(registered, sps, overhead_s, usd_per_hour, spent_usd, tuning_usd, eval_hours_per_run,
                           reserve, n_seeds)
    per_step_usd = usd_per_hour * sum(n_seeds * (float(sps[a]) + overhead_s) for a in ARMS) / 3600.0
    avail = (budget_usd - spent_usd) / (1.0 + reserve) - tuning_usd \
        - usd_per_hour * len(ARMS) * n_seeds * eval_hours_per_run
    exact = avail / per_step_usd if per_step_usd > 0 else math.inf
    if at_reg["total_usd"] <= budget_usd + 1e-9:
        steps: int | None = registered
    else:
        q = int(math.floor(max(exact, 0.0) / STEP_QUANTUM)) * STEP_QUANTUM
        q = min(q, registered)
        steps = q if q >= minimum else None
        # guard against float rounding at the boundary
        while steps is not None and project_total(steps, sps, overhead_s, usd_per_hour, spent_usd, tuning_usd,
                                                  eval_hours_per_run, reserve, n_seeds)["total_usd"] > budget_usd + 1e-9:
            steps -= STEP_QUANTUM
            if steps < minimum:
                steps = None
    at = None if steps is None else project_total(steps, sps, overhead_s, usd_per_hour, spent_usd, tuning_usd,
                                                  eval_hours_per_run, reserve, n_seeds)
    return {"steps": steps, "fits": steps is not None, "reduced": steps is not None and steps < registered,
            "fit_steps_exact": exact, "at_registered": at_reg, "at_steps": at}


def study_durations(steps: int, sps: Mapping[str, float], overhead_s: float,
                    eval_hours_per_run: float = EVAL_HOURS_PER_RUN, tuning_hours: float = 0.0,
                    n_seeds: int = N_SEEDS) -> dict[str, Any]:
    """Projected running time on the local path (Amendment 4: no time limit): {"run_hours": {arm: hours of one
    run's training}, "arm_hours": {arm: n_seeds runs}, "training_hours", "eval_hours" (the allowance),
    "tuning_hours", "study_hours" (training + evaluation), "total_hours" (+ tuning), "study_days", "total_days"}."""
    run_h = {a: int(steps) * (float(sps[a]) + float(overhead_s)) / 3600.0 for a in ARMS}
    arm_h = {a: n_seeds * h for a, h in run_h.items()}
    train_h = sum(arm_h.values())
    eval_h = len(ARMS) * n_seeds * float(eval_hours_per_run)
    study_h = train_h + eval_h
    total_h = study_h + float(tuning_hours)
    return {"steps": int(steps), "run_hours": run_h, "arm_hours": arm_h, "training_hours": train_h,
            "eval_hours": eval_h, "tuning_hours": float(tuning_hours), "study_hours": study_h,
            "total_hours": total_h, "study_days": study_h / 24.0, "total_days": total_h / 24.0}


def probe_read_mode_issue(pr: Mapping[str, Any], config: str = "s1") -> str | None:
    """Why the probe ``pr`` did not time ``config``'s registered memory read (PREREG.md Amendment 4), or None.

    probe.json records under "memory_read" the read mode each config timed ({"presearch", "m", "on_this_device",
    "gemm_mode"}). A probe without it was made before Amendment 4, with the exact float32 scoring; a probe whose
    mode is not the preset's (``memory_presearch``, ``memory_presearch_m``), or that did not run the pre-search on
    its GPU, timed another read than the study's. Its seconds per step are then not the study's.

    PREREG.md Amendment 5: probe.json also records under "memory_candidates" that arm B's training-time reads
    reuse memory candidates ({"amendment": 5, "m": M} per config, ``model.config.candidate_read_mode``). A
    probe without it (or with another M) timed B with a full memory search at every read, before the
    amendment.

    PREREG.md Amendment 6: probe.json records under "plastic_checkpoint" the segment length of arm D's
    recomputed plastic loop ({"amendment": 6, "segment": S} per config, ``model.config.plastic_checkpoint_mode``).
    A probe without it (or with another S) timed D with the full-storage loop (or another segment); only D
    needs timing again (``bash $L probe --arms D``)."""
    from .model.config import ModelConfig

    want = ModelConfig.preset(config)
    rec = (pr.get("memory_read") or {}).get(config) if isinstance(pr.get("memory_read"), Mapping) else None
    rerun = "run the timing probe again with this code (bash $L probe, or the probe phase) before planning"
    if not isinstance(rec, Mapping):
        return (f"the probe of {pr.get('gpu_name')!r} does not record its memory read mode: it predates PREREG.md "
                f"Amendment 4 and timed the exact float32 memory scoring, not the registered fp16 pre-search; {rerun}")
    if (rec.get("presearch"), rec.get("m")) != (want.memory_presearch, int(want.memory_presearch_m)):
        return (f"the probe of {pr.get('gpu_name')!r} timed the memory read {rec.get('presearch')!r} with M "
                f"{rec.get('m')!r}, but the {config} preset registers {want.memory_presearch!r} with M "
                f"{want.memory_presearch_m} (PREREG.md Amendment 4); {rerun}")
    if want.memory_presearch != "off" and pr.get("gpu_name") and not rec.get("on_this_device"):
        return (f"the probe of {pr.get('gpu_name')!r} did not run the fp16 pre-search on its GPU (PREREG.md "
                f"Amendment 4); {rerun}")
    # Amendment 5: arm B's training-time reads reuse memory candidates; probe.json records it ("memory_candidates")
    from .model.config import candidate_read_mode

    cands = pr.get("memory_candidates")
    crec = cands.get(config) if isinstance(cands, Mapping) else None
    if not isinstance(crec, Mapping):
        return (f"the probe of {pr.get('gpu_name')!r} does not record arm B's memory candidate reuse: it predates "
                f"PREREG.md Amendment 5 and timed B with a full memory search at every read; {rerun}")
    cwant = candidate_read_mode(want)
    if (crec.get("amendment"), crec.get("m")) != (cwant["amendment"], cwant["m"]):
        return (f"the probe of {pr.get('gpu_name')!r} timed arm B's memory candidates as {dict(crec)!r}, but the "
                f"{config} preset reuses {cwant!r} (PREREG.md Amendment 5); {rerun}")
    # Amendment 6: arm D's backward recomputes the plastic loop in segments; probe.json records it
    # ("plastic_checkpoint"); only arm D needs timing again
    from .model.config import plastic_checkpoint_mode

    retime = ("re-time arm D with this code before planning: bash $L probe --arms D (it times only arm D and keeps "
              "the other arms' timings)")
    marks = pr.get("plastic_checkpoint")
    prec = marks.get(config) if isinstance(marks, Mapping) else None
    if not isinstance(prec, Mapping):
        return (f"the probe of {pr.get('gpu_name')!r} does not record arm D's plastic-loop recompute: it predates "
                f"PREREG.md Amendment 6 and timed D storing every fast-weight step (the slow, memory-heavy D); "
                f"{retime}")
    pwant = plastic_checkpoint_mode()
    if (prec.get("amendment"), prec.get("segment")) != (pwant["amendment"], pwant["segment"]):
        return (f"the probe of {pr.get('gpu_name')!r} timed arm D's plastic loop as {dict(prec)!r}, but this code "
                f"recomputes it as {pwant!r} (PREREG.md Amendment 6); {retime}")
    return None


def plan_read_mode_issue(pr: Mapping[str, Any], tuning_done: bool = False) -> str | None:
    """``probe_read_mode_issue`` of every config whose timings ``plan`` uses, or None: s1 always, and smoke
    too while tuning is not done (``tuning_projection`` and the tuning micro-batches read the smoke timings).
    ``--arms D`` marks only the configs it re-timed (PREREG.md Amendment 6), so a probe re-timed for s1 alone
    still holds smoke D timed with the full-storage loop."""
    issue = probe_read_mode_issue(pr, "s1")
    if issue is None and not tuning_done and "smoke" in (pr.get("configs") or {}):
        smoke = probe_read_mode_issue(pr, "smoke")
        if smoke is not None:
            issue = f"smoke timings (the tuning projection): {smoke}"
    return issue


def match_price(gpu_name: str, prices: Mapping[str, float]) -> tuple[str, float]:
    """The one ``prices`` key that occurs (case-insensitively) in ``gpu_name``; raises ValueError otherwise."""
    hits = [(k, v) for k, v in prices.items() if k.strip().lower() in str(gpu_name).lower()]
    if len(hits) != 1:
        raise ValueError(f"GPU {gpu_name!r}: need exactly one --price key contained in its name, matched "
                         f"{[k for k, _ in hits]} of {sorted(prices)}")
    return hits[0][0], float(hits[0][1])


def plan(probes: Sequence[Mapping[str, Any]], prices: Mapping[str, float], spent_usd: float = 0.0,
         budget_usd: float = BUDGET_USD, reserve: float = RESERVE, eval_hours_per_run: float = EVAL_HOURS_PER_RUN,
         b_inference_iters: int | None = None, tuning_done: bool = False, tuning_grid: str | None = None,
         tuning_share_usd: float = TUNING_SHARE_USD, registered: int = STEPS_REGISTERED,
         minimum: int = STEPS_MIN, local: bool = False) -> dict[str, Any]:
    """Apply the budget rule to every probed GPU type and choose one.
    Returns {"candidates": [...], "chosen": candidate or None, "fragment": freeze-json fragment or None}.

    ``local`` (Amendment 4: the local GPU path of Amendment 2, one probe): no time and no budget limit, so the
    steps stay ``registered`` whatever the projection, the full tuning grid is planned, every candidate gets
    "durations" (projected hours per run, per arm and of the whole study) and the fragment carries
    ``"local_limits": "none"``."""
    if not probes:
        raise ValueError("plan needs at least one probe.json")
    if local and len(probes) != 1:
        raise ValueError("--local plans the one GPU of this machine: give exactly one probe")
    if local and not is_local_gpu(probes[0].get("gpu_name")):
        raise ValueError(f"--local (Amendment 4) is the local path of Amendment 2, the RTX 2060 Super; the probe is "
                         f"of {probes[0].get('gpu_name')!r}")
    if local and plan_read_mode_issue(probes[0], tuning_done):
        # Amendments 4, 5 and 6: the plan, tune's final plan and the FREEZE.md draft must not project from the timings
        # of another memory read (exact scoring, or B with a full search at every read) or of D's full-storage loop
        # (in s1, or in smoke while the tuning projection still reads it)
        raise ValueError(f"--local: {plan_read_mode_issue(probes[0], tuning_done)}")
    cands = []
    names = set()
    for pr in probes:
        if pr.get("label") != PROBE_LABEL:
            raise ValueError(f"not a timing probe file (label {pr.get('label')!r})")
        gpu = str(pr.get("gpu_name") or "")
        if not gpu:
            raise ValueError("the probe records no GPU name (it must run on the GPU being priced)")
        if gpu in names:
            raise ValueError(f"two probes of the same GPU type {gpu!r}; give one per type")
        names.add(gpu)
        key, rate = match_price(gpu, prices)
        sps = study_seconds_per_step(pr, b_inference_iters)
        ov = overhead_s_per_step(pr, "s1")
        tun = {"grid": tuning_grid or "done", "usd": 0.0, "hours": 0.0} if tuning_done else \
            tuning_projection(pr, rate, tuning_share_usd, tuning_grid or ("full" if local else None))
        fit = fit_steps(sps, ov, rate, spent_usd, tun["usd"], budget_usd, eval_hours_per_run, reserve,
                        registered, minimum)
        if local:
            # Amendment 4: no budget limit on the local path; the registered steps stand, the money is informational
            at = project_total(registered, sps, ov, rate, spent_usd, tun["usd"], eval_hours_per_run, reserve)
            fit = {**fit, "steps": registered, "fits": True, "reduced": False, "at_steps": at}
        b_n = int(_variant(pr["configs"]["s1"], "B", b_inference_iters)["rule_config"]["inference_iters"])
        peak = {a: _variant(pr["configs"]["s1"], a, b_inference_iters).get("peak_mem_mb") for a in ARMS}
        micro = {a: micro_batches_of(pr, "s1", a, b_inference_iters) for a in ARMS}
        smoke_micro = {}
        if not tuning_done and "smoke" in (pr.get("configs") or {}):
            smoke_micro = {a: micro_batches_of(pr, "smoke", a, None) for a in ARMS}
        a_steps = fit["steps"] or registered
        a101 = {"steps": a_steps, "hours": a_steps * (sps["A"] + ov) / 3600.0,
                "k1_check_minutes": K1_STEP * (sps["A"] + ov) / 60.0,
                "k1_time": k1_time_preview(a_steps, sps["A"] + ov)}
        headroom = sorted(a for a in ARMS if headroom_exceeded_of(pr, "s1", a, b_inference_iters))
        extra = {"local": True, "durations": study_durations(a_steps, sps, ov, eval_hours_per_run,
                                                              tun.get("hours", 0.0))} if local else {}
        cands.append({**extra, "gpu": gpu, "price_key": key, "usd_per_hour": rate, "s_per_step": sps,
                      "overhead_s_per_step": ov, "b_inference_iters": b_n, "peak_mem_mb": peak,
                      "micro_batches": micro, "tuning_micro_batches": smoke_micro, "tuning": tun,
                      "headroom_exceeded": headroom, "read_mode_warning": plan_read_mode_issue(pr, tuning_done),
                      "a101": a101, "pod_hours": {"in_all": budget_usd / rate,
                                                  "after_reserve": budget_usd / rate / (1.0 + reserve)},
                      **fit, "probe": {k: pr.get(k) for k in ("torch", "cuda", "steps", "warmup", "seed",
                                                              "created_utc", "memory_bank")}})
    fits20 = [c for c in cands if c["steps"] == registered]
    if fits20:
        chosen = min(fits20, key=lambda c: c["at_steps"]["total_usd"])
    else:
        ok = [c for c in cands if c["fits"]]
        chosen = min(ok, key=lambda c: (-c["steps"], c["at_steps"]["total_usd"])) if ok else None
    frag = None
    if chosen is not None:
        at = chosen["at_steps"]
        frag = {"steps": chosen["steps"], "gpu": chosen["gpu"], "usd_per_hour": chosen["usd_per_hour"],
                "micro_batches": dict(chosen["micro_batches"]),
                "projection": {"budget_usd": budget_usd, "reserve": reserve, "s_per_step": chosen["s_per_step"],
                               "overhead_s_per_step": chosen["overhead_s_per_step"],
                               "b_inference_iters": chosen["b_inference_iters"],
                               "eval_hours_per_run": eval_hours_per_run, "tuning_grid": chosen["tuning"]["grid"],
                               "tuning_usd": round(chosen["tuning"]["usd"], 4), "spent_usd": round(spent_usd, 4),
                               "training_hours": round(at["training_hours"], 3),
                               "eval_hours": round(at["eval_hours"], 3), "total_usd": round(at["total_usd"], 2),
                               "peak_mem_mb": chosen["peak_mem_mb"], "created_utc": utc_now()}}
        if local:
            frag[LOCAL_LIMITS_KEY] = LOCAL_LIMITS_NONE
    return {"local": bool(local), "candidates": cands, "chosen": chosen, "fragment": frag, "budget_usd": budget_usd,
            "reserve": reserve, "registered_steps": registered, "min_steps": minimum}


def format_plan(res: Mapping[str, Any]) -> str:
    """Human-readable table of ``plan``'s result."""
    lines = [f"[{PROBE_LABEL}: estimates from probe timings, no study numbers]",
             f"budget {res['budget_usd']:.2f} USD, reserve {100 * res['reserve']:.0f}% of everything not yet spent, "
             f"registered steps {res['registered_steps']}, minimum {res['min_steps']}"]
    hdr = ("gpu", "usd/h", "s/step A", "B", "C", "D", "ovh", "tune grid", "tune $", "total@20k $", "steps",
           "total $", "fits")
    lines.append(" | ".join(hdr))
    for c in res["candidates"]:
        s = c["s_per_step"]
        at = c["at_steps"] or {}
        lines.append(" | ".join([
            c["gpu"], f"{c['usd_per_hour']:.3f}", f"{s['A']:.3f}", f"{s['B']:.3f} (n_inf {c['b_inference_iters']})",
            f"{s['C']:.3f}", f"{s['D']:.3f}", f"{c['overhead_s_per_step']:.3f}", str(c["tuning"]["grid"]),
            f"{c['tuning']['usd']:.2f}", f"{c['at_registered']['total_usd']:.2f}",
            str(c["steps"]) if c["steps"] else "-", f"{at.get('total_usd', float('nan')):.2f}",
            "yes" if c["fits"] else "NO"]))
    for c in res["candidates"]:
        if c.get("read_mode_warning"):
            lines.append(f"WARNING: {c['read_mode_warning']}; the seconds per step above are not the study's")
    ch = res.get("chosen")
    if ch is not None and ch.get("local"):
        lines += format_local_plan(res, ch)
        return "\n".join(lines)
    if ch is None:
        lines.append(f"NO GPU type fits even at {res['min_steps']} steps: do not start the study; report to the "
                     f"owner (PREREG.md Amendment 1).")
    else:
        lines.append(f"chosen: {ch['gpu']} at {ch['usd_per_hour']:.3f} USD/h, {ch['steps']} steps per run"
                     + (" (reduced by the budget rule)" if ch["reduced"] else "")
                     + f", projected total {ch['at_steps']['total_usd']:.2f} USD "
                       f"(training {ch['at_steps']['training_hours']:.1f} h, evaluation allowance "
                       f"{ch['at_steps']['eval_hours']:.1f} h, tuning {ch['tuning']['usd']:.2f} USD, "
                       f"spent {ch['at_steps']['spent_usd']:.2f} USD)")
        lines.append(f"A101 (arm A, first study seed): {ch['a101']['steps']} steps x "
                     f"{ch['s_per_step']['A'] + ch['overhead_s_per_step']:.3f} s = about {ch['a101']['hours']:.1f} h "
                     f"of training; the harness checks contingency K1 automatically at step {K1_STEP}, about "
                     f"{ch['a101']['k1_check_minutes']:.0f} min into A101")
        k1t = ch["a101"].get("k1_time") or {}
        if k1t.get("fires"):
            lines.append(k1_time_warning(ch))
        host = os.environ.get("UCM_HOST_WORD") or "pod"      # local_s1.sh (Amendment 2): "machine"
        mb = ch.get("micro_batches") or {}
        lines.append("micro-batches per arm (contingency K2, PREREG.md Amendment 2; the s/step above are at these "
                     "counts): " + " ".join(f"{a}={mb.get(a, 1)}" for a in ARMS)
                     + ("" if all(int(mb.get(a, 1)) == 1 for a in ARMS) else
                        "  -> FREEZE.md \"micro_batches\"; K2 is a planned contingency invoked (report it)"))
        lines.append(f"at {ch['usd_per_hour']:.3f} USD/h the {res['budget_usd']:.0f} USD budget is "
                     f"{ch['pod_hours']['in_all']:.1f} {host}-hours in all, {ch['pod_hours']['after_reserve']:.1f} "
                     f"{host}-hours after the {100 * res['reserve']:.0f}% reserve (all phases together)")
        if ch.get("headroom_exceeded"):
            lines.append("WARNING: " + ", ".join(ch["headroom_exceeded"]) + ": ran with every micro-batch count "
                         "tried, but the peak memory stayed above 90% of the GPU's memory even with 8 micro-batches "
                         "(the headroom rule; NOT out of memory, so NOT contingency K3). The counts above are the "
                         "smallest that ran; the owner decides before tuning (PREREG.md Amendment 2, A2.4)")
        smoke_mb = ch.get("tuning_micro_batches") or {}
        if any(int(v) != 1 for v in smoke_mb.values()):
            lines.append("WARNING: the smoke preset needs more than one micro-batch on this GPU for "
                         + ", ".join(f"{a}={v}" for a, v in smoke_mb.items() if int(v) != 1)
                         + "; tuning runs with one micro-batch (Amendment 2, A2.4): tell the owner before tuning")
        if ch["tuning"]["grid"] == "reduced":
            lines.append(f"tuning: the full grid projects {ch['tuning']['full_usd']:.2f} USD > "
                         f"{ch['tuning']['share_usd']:.2f} USD share: use the reduced grid (Amendment 1 item f)")
    return "\n".join(lines)


def format_local_plan(res: Mapping[str, Any], ch: Mapping[str, Any]) -> list[str]:
    """The local-path lines of ``format_plan`` (Amendment 4): projected hours instead of the 72 h / K1 lines."""
    d = ch["durations"]
    lines = [f"local path, no time or budget limit (PREREG.md Amendment 4): every run trains its {ch['steps']} "
             f"registered steps however long it takes; no wall-clock cap, no contingency K1, no budget pause. "
             f"Electricity is recorded in the spend ledger and shown by status, never a limit.",
             f"chosen: {ch['gpu']} at {ch['usd_per_hour']:.3f} USD/h (electricity; this machine), {ch['steps']} "
             f"steps per run",
             f"projected training time of one run (steps x (s/step + overhead {ch['overhead_s_per_step']:.3f} s)): "
             + ", ".join(f"{a} {d['run_hours'][a]:.1f} h" + (f" (n_inf {ch['b_inference_iters']})" if a == "B" else "")
                         for a in ARMS),
             "per arm (3 seeds): " + ", ".join(f"{a} {d['arm_hours'][a]:.1f} h = {d['arm_hours'][a] / 24:.1f} days"
                                             for a in ARMS),
             f"whole study: training {d['training_hours']:.1f} h + evaluation allowance {d['eval_hours']:.1f} h = "
             f"{d['study_hours']:.1f} h = about {d['study_days']:.1f} days of running time"
             + (f" (plus tuning about {d['tuning_hours']:.1f} h: {d['total_days']:.1f} days in all)"
                if d["tuning_hours"] > 0 else ""),
             f"run order A101, B101, C101, D101, then seeds 102 and 103; A101 alone is about "
             f"{d['run_hours']['A']:.1f} h",
             f"projected electricity (information only): {ch['at_steps']['total_usd']:.2f} USD including the "
             f"{100 * res['reserve']:.0f}% reserve (spent so far {ch['at_steps']['spent_usd']:.2f} USD)"]
    if (ch.get("tuning") or {}).get("grid") != "done":
        lines.append(f"(B is planned at n_inf {ch['b_inference_iters']}, the largest probed: an upper bound until "
                     f"tuning selects B's n_inf)")
    mb = ch.get("micro_batches") or {}
    lines.append("micro-batches per arm (contingency K2, PREREG.md Amendment 2; the s/step above are at these "
                 "counts): " + " ".join(f"{a}={mb.get(a, 1)}" for a in ARMS)
                 + ("" if all(int(mb.get(a, 1)) == 1 for a in ARMS) else
                    "  -> FREEZE.md \"micro_batches\"; K2 is a planned contingency invoked (report it)"))
    if ch.get("headroom_exceeded"):
        lines.append("WARNING: " + ", ".join(ch["headroom_exceeded"]) + ": ran with every micro-batch count "
                     "tried, but the peak memory stayed above 90% of the GPU's memory even with 8 micro-batches "
                     "(the headroom rule; NOT out of memory, so NOT contingency K3). The counts above are the "
                     "smallest that ran; the owner decides before tuning (PREREG.md Amendment 2, A2.4)")
    smoke_mb = ch.get("tuning_micro_batches") or {}
    if any(int(v) != 1 for v in smoke_mb.values()):
        lines.append("WARNING: the smoke preset needs more than one micro-batch on this GPU for "
                     + ", ".join(f"{a}={v}" for a, v in smoke_mb.items() if int(v) != 1)
                     + "; tuning runs with one micro-batch (Amendment 2, A2.4): tell the owner before tuning")
    if ch["tuning"]["grid"] not in ("done",):
        lines.append(f"tuning: the {ch['tuning']['grid']} grid, {ch['tuning']['runs']} smoke runs, about "
                     f"{ch['tuning']['hours']:.1f} h (no budget share on the local path, Amendment 4)")
    lines.append("FREEZE.md fragment: \"local_limits\": \"none\" (the harness then applies no cap, no K1 and no "
                 "budget pause; valid only for this local GPU)")
    return lines


def k1_time_warning(chosen: Mapping[str, Any]) -> str:
    """The plan's warning when A101 projects more than 72 h (K1 time will fire
    at step 1,500; Amendment 2, A2.3)."""
    k1t = chosen["a101"]["k1_time"]
    then = (f"reduce the steps of every run to about {k1t['steps']}" if k1t["steps"] is not None else
            f"need fewer than {STEPS_MIN} steps, which is an owner decision")
    return (f"WARNING: A101 projects {k1t['hours']:.1f} h > {k1t['limit_hours']:.0f} h: contingency K1 (time) will "
            f"fire at step {K1_STEP} of A101 and {then} (PREREG.md Amendment 1, A1.7; the harness decides from "
            f"A101's measured step times). Amendment 2, A2.3: the owner may choose the RunPod path of Amendment 1 "
            f"now, before tuning")


# --------------------------------------------------------------------------- ledger

def ledger_append(path: str | Path, event: str, phase: str, usd_per_hour: float | None = None,
                  gpu: str | None = None, usd: float | None = None, note: str | None = None,
                  now: float | None = None) -> dict[str, Any]:
    """Append one record to the JSONL ledger. ``event``: start (needs
    ``usd_per_hour``), heartbeat, stop, or add (a manual charge ``usd``)."""
    if event not in ("start", "heartbeat", "stop", "add"):
        raise ValueError(f"unknown ledger event {event!r}")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", str(phase)):
        raise ValueError(f"phase must be a plain word, got {phase!r}")
    if event == "start" and (usd_per_hour is None or not float(usd_per_hour) > 0):
        raise ValueError("a start record needs --usd-per-hour > 0")
    if event == "add" and (usd is None or not math.isfinite(float(usd))):
        raise ValueError("an add record needs --usd")
    t = time.time() if now is None else float(now)
    rec: dict[str, Any] = {"event": event, "phase": phase, "t": t,
                           "utc": _dt.datetime.fromtimestamp(t, _dt.timezone.utc).replace(microsecond=0).isoformat()}
    if usd_per_hour is not None:
        rec["usd_per_hour"] = float(usd_per_hour)
    if gpu:
        rec["gpu"] = str(gpu)
    if usd is not None:
        rec["usd"] = float(usd)
    if note:
        rec["note"] = str(note)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    torn = False
    if p.exists() and p.stat().st_size > 0:
        with open(p, "rb") as f:
            f.seek(-1, os.SEEK_END)
            torn = f.read(1) != b"\n"            # a line cut short by a crash stays on its own line
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(("\n" if torn else "") + json.dumps(rec, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return rec


def read_ledger(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue                    # a torn last line after a crash
        if isinstance(rec, dict) and "event" in rec and "t" in rec:
            out.append(rec)
    return out


IMPORT_PREFIX = "pod-"


def ledger_import(path: str | Path, src: str | Path, prefix: str) -> int:
    """Copy another pod's ledger records into this one (each pod with its own
    volume disk has its own ledger). Every record of ``src`` that is not
    itself an import (phase not starting with "pod-") is appended with its
    phase renamed ``<prefix>:<phase>`` and its original time, unless an equal
    record is already there, so a repeated import adds only new records.
    ``prefix`` must start with "pod-". Returns the number of records added."""
    if not re.fullmatch(IMPORT_PREFIX + r"[A-Za-z0-9_.-]+", str(prefix)):
        raise ValueError(f"--prefix must be {IMPORT_PREFIX}<name> (letters, digits, '.', '_', '-'), got {prefix!r}")
    have = {(r.get("event"), r.get("phase"), float(r["t"])) for r in read_ledger(path)}
    n = 0
    for r in sorted(read_ledger(src), key=lambda x: float(x["t"])):
        ph = str(r.get("phase"))
        if ph.startswith(IMPORT_PREFIX):
            continue
        key = (r["event"], f"{prefix}:{ph}", float(r["t"]))
        if key in have:
            continue
        ledger_append(path, r["event"], key[1], usd_per_hour=r.get("usd_per_hour"), gpu=r.get("gpu"),
                      usd=r.get("usd"), note=r.get("note"), now=key[2])
        have.add(key)
        n += 1
    return n


def ledger_spend(path: str | Path, now: float | None = None, live_window_s: float = LIVE_WINDOW_S) -> dict[str, Any]:
    """Spend so far from the ledger: every start..stop session costs its
    duration x its ``usd_per_hour``. A session without a stop (the pod was
    stopped or crashed) ends at its last heartbeat, or now when that
    heartbeat is within ``live_window_s`` (it is still running). A new start
    of the same phase closes an open session at its last heartbeat. Manual
    ``add`` records are added as they are.
    Returns {"spent_usd", "hours", "phases": {phase: {"hours", "usd"}}, "open": [phases]}."""
    t_now = time.time() if now is None else float(now)
    open_s: dict[str, dict[str, float]] = {}
    phases: dict[str, dict[str, float]] = {}
    spent, hours = 0.0, 0.0

    def close(phase: str, end: float) -> None:
        nonlocal spent, hours
        s = open_s.pop(phase)
        h = max(0.0, end - s["start"]) / 3600.0
        usd = h * s["rate"]
        acc = phases.setdefault(phase, {"hours": 0.0, "usd": 0.0})
        acc["hours"] += h
        acc["usd"] += usd
        spent += usd
        hours += h

    for r in sorted(read_ledger(path), key=lambda x: float(x["t"])):
        ph, t, ev = str(r.get("phase")), float(r["t"]), r["event"]
        if ev == "start":
            if ph in open_s:
                close(ph, open_s[ph]["last"])
            open_s[ph] = {"start": t, "last": t, "rate": float(r.get("usd_per_hour") or 0.0)}
        elif ev == "heartbeat":
            if ph in open_s:
                open_s[ph]["last"] = max(open_s[ph]["last"], t)
        elif ev == "stop":
            if ph in open_s:
                close(ph, t)
        elif ev == "add":
            usd = float(r.get("usd") or 0.0)
            acc = phases.setdefault(ph, {"hours": 0.0, "usd": 0.0})
            acc["usd"] += usd
            spent += usd
    still = sorted(open_s)
    for ph in list(open_s):
        last = open_s[ph]["last"]
        close(ph, t_now if t_now - last <= live_window_s else last)
    return {"spent_usd": spent, "hours": hours, "phases": phases, "open": still}


# --------------------------------------------------------------------------- running projection (study)

def _read_jsonl(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def log_progress(log_path: Path, start_step: int = 101, end_step: int | None = None) -> tuple[int, float | None]:
    """(last logged step, median seconds per step or None) from a trainer
    ``logs/train.jsonl``: the median over consecutive log records with the
    later one at step >= ``start_step`` (and, with ``end_step``, the earlier
    one at >= ``start_step`` and the later one at <= ``end_step``). Reads only
    step and elapsed_s: never a loss."""
    recs = [r for r in _read_jsonl(Path(log_path)) if "elapsed_s" in r and "step" in r]
    last = max((int(r["step"]) for r in recs), default=0)
    rates = []
    for a, b in zip(recs, recs[1:]):
        ds, dt = b["step"] - a["step"], b["elapsed_s"] - a["elapsed_s"]
        if end_step is not None and not (a["step"] >= start_step and b["step"] <= end_step):
            continue
        if ds > 0 and dt > 0 and b["step"] >= start_step:
            rates.append(dt / ds)
    rates.sort()
    med = None
    if rates:
        n = len(rates)
        med = rates[n // 2] if n % 2 else 0.5 * (rates[n // 2 - 1] + rates[n // 2])
    return last, med


def runs_state(results_dir: str | Path, arms: Iterable[str] = ARMS, seeds: Iterable[int] = (101, 102, 103)
               ) -> dict[str, dict[str, Any]]:
    """Progress of every planned run in a harness ``--out``: {name: {"arm",
    "status", "evaluated", "step", "s_per_step" (measured or None),
    "eval_wall_s"}}. Reads harness.json and the train log's step/elapsed_s only."""
    root = Path(results_dir)
    out: dict[str, dict[str, Any]] = {}
    for seed in seeds:
        for arm in arms:
            name = f"{arm}-s{seed}"
            rd = root / "runs" / name
            st = read_json(rd / "harness.json")
            tdir = rd / str(st.get("train_dir") or ".")
            step, sps = log_progress(tdir / "logs" / "train.jsonl")
            if not step:
                step = int(((read_json(tdir / "manifest.json").get("final") or {}).get("step")) or 0)
            out[name] = {"arm": arm, "seed": int(seed), "status": st.get("status", "pending"),
                         "evaluated": bool(st.get("evaluated")), "step": step, "s_per_step": sps,
                         "eval_wall_s": st.get("eval_wall_s")}
    return out


def running_projection(projection: Mapping[str, Any], steps: int, state: Mapping[str, Mapping[str, Any]],
                       usd_per_hour: float, spent_usd: float, budget_usd: float | None = None,
                       reserve: float | None = None) -> dict[str, Any]:
    """Projected total spend of the study from its current state (Amendment 1
    item e): spent + (1 + reserve) x the cost of what is left. Per arm the
    seconds per step are the measured ones of its runs so far (median of the
    runs that have one) or else FREEZE.md's projection, scaled by A's
    measured-to-projected ratio once A has a measurement (Amendment 1, K1
    "money"), plus the overhead; the evaluation time is the mean measured
    ``eval_wall_s`` so far or else the allowance."""
    budget = float(projection.get("budget_usd", BUDGET_USD) if budget_usd is None else budget_usd)
    res = float(projection.get("reserve", RESERVE) if reserve is None else reserve)
    ov = float(projection.get("overhead_s_per_step") or 0.0)
    proj_sps = dict(projection.get("s_per_step") or {})
    measured: dict[str, list[float]] = {}
    evals = []
    for r in state.values():
        if r.get("s_per_step"):
            measured.setdefault(r["arm"], []).append(float(r["s_per_step"]))
        if r.get("eval_wall_s"):
            evals.append(float(r["eval_wall_s"]))
    eval_s = (sum(evals) / len(evals)) if evals else float(projection.get("eval_hours_per_run",
                                                                           EVAL_HOURS_PER_RUN)) * 3600.0
    def med(xs: list[float]) -> float:
        m = sorted(xs)
        return m[len(m) // 2]

    scale = 1.0
    if measured.get("A") and float(proj_sps.get("A") or 0) > 0:
        scale = med(measured["A"]) / float(proj_sps["A"])
    remaining_s = 0.0
    for r in state.values():
        if r.get("evaluated"):
            continue
        arm = r["arm"]
        if measured.get(arm):
            sps = med(measured[arm])
        elif arm in proj_sps:
            sps = float(proj_sps[arm]) * scale
        else:
            raise ValueError(f"no seconds-per-step projection for arm {arm}")
        done = r.get("status") in ("trained", "capped", "diverged")
        left = 0 if done else max(0, int(steps) - int(r.get("step") or 0))
        remaining_s += left * (sps + ov) + eval_s
    remaining_usd = usd_per_hour * remaining_s / 3600.0
    total = float(spent_usd) + (1.0 + res) * remaining_usd
    return {"spent_usd": float(spent_usd), "remaining_usd": remaining_usd, "reserve": res,
            "total_usd": total, "budget_usd": budget, "over": total > budget + 1e-9,
            "eval_s_per_run": eval_s, "remaining_hours": remaining_s / 3600.0, "a_ratio": scale}


def k1_decision(freeze_steps: int, s_a: float, projection: Mapping[str, Any], state: Mapping[str, Mapping[str, Any]],
                usd_per_hour: float, spent_usd: float, budget_usd: float | None = None, first_a: str = "A-s101",
                minimum: int = STEPS_MIN) -> dict[str, Any]:
    """Contingency K1 at step 1,500 of A on the first study seed (PREREG.md
    Amendment 1, A1.7). ``s_a``: A's median measured seconds per step over
    steps 500 to 1,500; ``state``: ``runs_state`` (A's measured speed is set
    to ``s_a``).

    K1 (time): ``freeze_steps x s_a`` over 72 h; steps ``min(freeze_steps,
    floor(48 h / s_a / 1000) * 1000)``. K1 (money): ``running_projection``
    (A measured, the other arms' projection x A's measured-to-projected ratio)
    over the budget; steps by the A1.4 rule (``fit_steps``: A101 restarts from
    scratch, the spend so far stays spent). Each at least ``minimum``
    (10,000); below it the owner decides. Returns {"triggered", "time",
    "money", "recommended_steps" (the smaller of the triggered ones, None when
    none triggered or the owner decides), "owner_decides"}."""
    s_a = float(s_a)
    if not (math.isfinite(s_a) and s_a > 0):
        raise ValueError(f"K1 needs A's measured seconds per step > 0, got {s_a}")
    hours = int(freeze_steps) * s_a / 3600.0
    t_on = hours > K1_TRIGGER_H
    t_steps: int | None = None
    if t_on:
        q = min(int(freeze_steps), int(math.floor(K1_TARGET_H * 3600.0 / s_a / STEP_QUANTUM)) * STEP_QUANTUM)
        t_steps = q if q >= minimum else None
    st = {k: dict(v) for k, v in state.items()}
    if first_a in st:
        st[first_a]["s_per_step"] = s_a
    rp = running_projection(projection, int(freeze_steps), st, usd_per_hour, spent_usd, budget_usd)
    m_on = bool(rp["over"])
    m_steps: int | None = None
    if m_on:
        proj_sps = dict(projection.get("s_per_step") or {})
        ratio = s_a / float(proj_sps["A"]) if float(proj_sps.get("A") or 0) > 0 else 1.0
        sps = {a: (s_a if a == "A" else float(proj_sps[a]) * ratio) for a in ARMS}
        fit = fit_steps(sps, float(projection.get("overhead_s_per_step") or 0.0), usd_per_hour, spent_usd, 0.0,
                        rp["budget_usd"], float(projection.get("eval_hours_per_run", EVAL_HOURS_PER_RUN)),
                        rp["reserve"], registered=int(freeze_steps), minimum=minimum)
        m_steps = fit["steps"]
    fired = [x for on, x in ((t_on, t_steps), (m_on, m_steps)) if on]
    owner = any(x is None for x in fired)
    return {"triggered": bool(fired), "s_per_step_a": s_a, "freeze_steps": int(freeze_steps),
            "time": {"triggered": t_on, "projected_hours": hours, "limit_hours": K1_TRIGGER_H, "steps": t_steps},
            "money": {"triggered": m_on, "projected_total_usd": rp["total_usd"], "budget_usd": rp["budget_usd"],
                      "spent_usd": rp["spent_usd"], "steps": m_steps},
            "recommended_steps": None if (owner or not fired) else min(fired), "owner_decides": owner}


def format_k1(d: Mapping[str, Any], run: str = "A-s101", at_step: int = K1_STEP) -> str:
    """One plain message for the operator about a K1 decision."""
    t, m = d["time"], d["money"]
    head = (f"K1 check at step {at_step} of {run}: {d['s_per_step_a']:.4f} s/step measured; {d['freeze_steps']} "
            f"steps project {t['projected_hours']:.1f} h for this run (K1 time fires above {t['limit_hours']:.0f} h"
            f"{': FIRED' if t['triggered'] else ''}); projected total {m['projected_total_usd']:.2f} USD of "
            f"{m['budget_usd']:.2f} USD (K1 money{': FIRED' if m['triggered'] else ''}).")
    if not d["triggered"]:
        return head + " Not triggered; the run continues."
    if d["owner_decides"]:
        return (head + f" Fewer than {STEPS_MIN} steps per run would be needed: the study stops here and the owner "
                "decides (PREREG.md Amendment 1, A1.7).")
    return head + f" A1.7: the steps of all 12 runs become {d['recommended_steps']}."


# --------------------------------------------------------------------------- CLI

def _prices(items: Sequence[str]) -> dict[str, float]:
    out = {}
    for it in items:
        if "=" not in it:
            raise ValueError(f"--price takes NAME=USD_PER_HOUR, got {it!r}")
        k, v = it.rsplit("=", 1)
        out[k.strip()] = float(v)
        if not out[k.strip()] > 0:
            raise ValueError(f"--price {it!r}: the price must be > 0")
    return out


def probe_paths(items: Sequence[str]) -> list[Path]:
    """``--probe`` values: a file as it is, a directory as every ``probe.json``
    below it (sorted). Raises ValueError for a missing path or an empty directory."""
    out: list[Path] = []
    for it in items:
        p = Path(it)
        if p.is_dir():
            found = sorted(p.rglob("probe.json"))
            if not found:
                raise ValueError(f"{p}: no probe.json in this directory")
            out += found
        elif p.is_file():
            out.append(p)
        else:
            raise ValueError(f"{p}: no such probe file or directory")
    return out


def _freeze_block(path: str | Path) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r"^```freeze-json[ \t]*\n(.*?)^```", text, flags=re.S | re.M)
    if not m:
        raise ValueError(f"{path} has no ```freeze-json block")
    return json.loads(m.group(1))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m ucm.budget", description="S1 budget plan and spend ledger "
                                "(PREREG.md Amendment 1).")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan", help="choose the GPU type and the steps per run from timing probes")
    pl.add_argument("--probe", action="append", required=True,
                    help="probe.json, or a directory holding probe.json files (one per GPU type)")
    pl.add_argument("--price", action="append", required=True,
                    help='"NAME=USD_PER_HOUR"; NAME must occur in the probe\'s GPU name, e.g. "RTX 5090=<USD per hour from the deploy page>"')
    pl.add_argument("--budget", type=float, default=BUDGET_USD)
    pl.add_argument("--reserve", type=float, default=RESERVE)
    pl.add_argument("--eval-hours-per-run", type=float, default=EVAL_HOURS_PER_RUN)
    pl.add_argument("--b-inference-iters", type=int, default=None,
                    help="B's selected n_inf after tuning (default: the largest probed, an upper bound)")
    pl.add_argument("--spent-usd", type=float, default=None, help="spend so far (default: from --ledger)")
    pl.add_argument("--ledger", default=None, help="ledger JSONL; its spend is the 'spent' term")
    pl.add_argument("--tuning-done", action="store_true", help="tuning is finished and in the spend")
    pl.add_argument("--tuning-grid", choices=("full", "reduced"), default=None)
    pl.add_argument("--registered-steps", type=int, default=STEPS_REGISTERED)
    pl.add_argument("--local", action="store_true",
                    help="the local GPU path (Amendment 2) without time and budget limits (Amendment 4): one probe, "
                         "the registered steps, projected hours instead of the 72 h / K1 lines")
    pl.add_argument("--out", default=None, help="write the result (and the freeze-json fragment) here")
    lg = sub.add_parser("ledger", help="append to or report the spend ledger")
    lg.add_argument("--file", required=True)
    lsub = lg.add_subparsers(dest="action", required=True)
    for name in ("start", "heartbeat", "stop"):
        a = lsub.add_parser(name)
        a.add_argument("--phase", required=True)
        if name == "start":
            a.add_argument("--usd-per-hour", type=float, required=True)
            a.add_argument("--gpu", default=None)
        a.add_argument("--note", default=None)
    a = lsub.add_parser("import", help="copy another pod's ledger records in (phase renamed <prefix>:<phase>)")
    a.add_argument("--from", dest="src", required=True)
    a.add_argument("--prefix", required=True, help="pod-<name>, e.g. pod-nvidia-a40")
    a = lsub.add_parser("add")
    a.add_argument("--usd", type=float, required=True)
    a.add_argument("--phase", default="manual")
    a.add_argument("--note", default=None)
    r = lsub.add_parser("report")
    r.add_argument("--freeze", default=None, help="FREEZE.md (its projection, steps and $/h)")
    r.add_argument("--projection", default=None, help="a plan.json written by 'plan --out'")
    r.add_argument("--results", default=None, help="the study --out directory")
    r.add_argument("--usd-per-hour", type=float, default=None)
    r.add_argument("--budget", type=float, default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "plan":
            spent = args.spent_usd
            if spent is None:
                spent = ledger_spend(args.ledger)["spent_usd"] if args.ledger else 0.0
            paths = probe_paths(args.probe)
            probes = [read_json(p) for p in paths]
            for path, pr in zip(paths, probes):
                if not pr:
                    raise ValueError(f"{path}: missing or not a JSON object")
            res = plan(probes, _prices(args.price), spent_usd=spent, budget_usd=args.budget, reserve=args.reserve,
                       eval_hours_per_run=args.eval_hours_per_run, b_inference_iters=args.b_inference_iters,
                       tuning_done=args.tuning_done, tuning_grid=args.tuning_grid,
                       registered=args.registered_steps, local=args.local)
            print(format_plan(res))
            if args.out:
                Path(args.out).parent.mkdir(parents=True, exist_ok=True)
                Path(args.out).write_text(json.dumps({"label": PROBE_LABEL, **res}, indent=2, sort_keys=True,
                                                     default=str) + "\n", encoding="utf-8")
                print(f"written: {args.out} (the freeze-json fragment is its \"fragment\" key)")
            if res["fragment"] is not None:
                print("freeze-json fragment: " + json.dumps(res["fragment"], sort_keys=True))
            return 0 if res["chosen"] is not None else 4
        if args.action == "report":
            sp = ledger_spend(args.file)
            print(f"spent so far: {sp['spent_usd']:.2f} USD over {sp['hours']:.2f} h"
                  + (f" (still running: {', '.join(sp['open'])})" if sp["open"] else ""))
            for ph, v in sorted(sp["phases"].items()):
                print(f"  {ph}: {v['hours']:.2f} h, {v['usd']:.2f} USD")
            proj, steps, rate, local = None, None, args.usd_per_hour, False
            if args.freeze:
                fb = _freeze_block(args.freeze)
                proj, steps, rate = fb.get("projection"), fb.get("steps"), rate or fb.get("usd_per_hour")
                local = fb.get(LOCAL_LIMITS_KEY) == LOCAL_LIMITS_NONE
            elif args.projection:
                frag = read_json(args.projection).get("fragment") or {}
                proj, steps, rate = frag.get("projection"), frag.get("steps"), rate or frag.get("usd_per_hour")
                local = frag.get(LOCAL_LIMITS_KEY) == LOCAL_LIMITS_NONE
            if proj and steps and rate:
                if args.results:
                    state = runs_state(args.results)
                else:
                    state = {f"{a}-s{s}": {"arm": a, "status": "pending", "evaluated": False, "step": 0}
                             for s in (101, 102, 103) for a in ARMS}
                rp = running_projection(proj, int(steps), state, float(rate), sp["spent_usd"], args.budget)
                done = sum(1 for v in state.values() if v.get("evaluated"))
                if local:
                    # Amendment 4: the local path has no time and no budget limit; the spend is information only
                    print(f"study: {done}/{len(state)} runs evaluated; about {rp['remaining_hours']:.1f} h "
                          f"(= {rp['remaining_hours'] / 24:.1f} days) of training and evaluation left at the measured "
                          f"speeds (FREEZE.md projection until a run has measured one)")
                    print(f"electricity: {sp['spent_usd']:.2f} USD spent, about {rp['remaining_usd']:.2f} USD to come "
                          f"at {float(rate):.3f} USD/h; local path: no time or budget limit (PREREG.md Amendment 4), "
                          f"every run trains its {int(steps)} steps")
                    return 0
                print(f"study: {done}/{len(state)} runs evaluated; remaining {rp['remaining_hours']:.1f} h "
                      f"= {rp['remaining_usd']:.2f} USD (+{100 * rp['reserve']:.0f}% reserve)")
                print(f"projected total: {rp['total_usd']:.2f} USD of {rp['budget_usd']:.2f} USD budget"
                      + ("  WARNING: over budget; the harness pauses at the next run boundary" if rp["over"] else ""))
                return 5 if rp["over"] else 0
            return 0
        if args.action == "import":
            if not Path(args.src).exists():
                raise ValueError(f"{args.src}: no such ledger")
            n = ledger_import(args.file, args.src, args.prefix)
            print(f"imported {n} new record(s) from {args.src} as {args.prefix}:*")
        elif args.action == "add":
            ledger_append(args.file, "add", args.phase, usd=args.usd, note=args.note)
        elif args.action == "start":
            ledger_append(args.file, "start", args.phase, usd_per_hour=args.usd_per_hour, gpu=args.gpu,
                          note=args.note)
        else:
            ledger_append(args.file, args.action, args.phase, note=args.note)
        return 0
    except (ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
