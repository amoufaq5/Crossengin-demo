"""Timing probe of the S1 study (PREREG.md Amendment 1 item b). Timing probe, not study.

Usage::

    python -m ucm.probe --data DEV_DATA --out runs/dev-probe-<gpu> --device cuda --amp \\
        [--study-data data_cache/s1] [--configs s1,smoke] [--arms A,B,C,D | --arms D] [--seed 900]
    python -m ucm.experiments_s1 --timing-probe --config s1 --data DEV_DATA --out runs/dev-probe-<gpu> \\
        --seeds 900 --device cuda --amp [--probe-study-data data_cache/s1]   # the same, through the harness

What it measures, and nothing else: for every arm, the median wall-clock
seconds of one training step (the step of steps ``warmup + 1 .. steps``;
the first ``warmup`` steps are discarded) and the peak CUDA memory, on the
GPU it runs on. It is the only use of the ``s1`` config outside ``--study``
that PREREG.md allows (Amendment 1). It refuses ``--study``, study seeds and
seeds below 900, an ``--out`` directory whose name does not start with
"dev-probe-", data that are not the dev data (``small: true``; PREREG.md
section 9) and, for ``s1``, any step count other than the registered 150
steps with 30 warm-up steps.

**Data and the memory bank.** Batches come from the dev data only. The cost
of scoring the memory grows with the training bank (``1024 * N_mem`` MACs per
patch, PREREG.md section 2), and the dev bank is much smaller than the study
bank, so the bank is padded with synthetic random bipolar entries up to the
study bank size: ``N_study = ceil(facts_train(study) x entries per fact of
the dev bank)``, where ``facts_train(study)`` is the count
``steps.evalsets.facts_train`` that ``--study-data``'s ``manifest.json``
records (metadata only: no study data file is read), or, without it, the
registered constant ``STUDY_FACTS_FALLBACK`` (100,000).

The measured step is the arm's real training step: the arm's configs are
built by the harness (``experiments_s1.build_plans``: plastic layer off for
A, B and C, the registered hybrid settings for D) and each step runs exactly
what the trainers' loop runs per optimizer step: draw the mixed batch, the
running batch digest (gate G3), the arm's step function (A and D
``train_hybrid.bp_step``, the forward and backward of ``train_bp``, D with
its plastic update and the gradient through F; B ``train_pc.pc_train_step``
with its ``inference_iters`` inference steps and backtracking; C
``train_ff.ff_step`` with its negatives), the diagnostics forward on the
trainers' log steps, GradScaler unscale, the global-norm clip, AdamW, the
scheduler and the carried state, then ``torch.cuda.synchronize()``.

**Isolation from losses.** The probe has its own loop: it never calls a
trainer, never writes a log, a checkpoint or a manifest of a training run,
and never evaluates. The loss, loss terms, diagnostics and the rule's extra
record that the step function returns are dropped at once, never printed and
never written. ``probe.json`` holds only timings, memory, versions, the
GPU name and the configs that were timed. A non-finite loss skips that
step's update (its time still counts) and is neither counted nor reported.

Rule settings timed (dummy values on the registered grids, chosen for the
highest cost so the estimate is an upper bound): B at every
``inference_iters`` of its grid (4, 8, 16; ``state_lr`` 0.2, backtracking),
the largest being the upper bound used before tuning; C ``theta`` 2,
``rho`` 0.5; ``lr`` is the preset's (it does not change the cost of a step).

**Contingency K2 (PREREG.md section 10, Amendment 2).** Every variant is
first timed with one micro-batch. When that runs out of CUDA memory, or its
peak reserved memory is above ``HEADROOM`` (90%) of the GPU's total memory,
it is timed again with 2, then 4, then 8 micro-batches
(``ucm.train.micro``: the same batch and update). The smallest count that
fits is recorded with its timing and memory ("micro_batches"; every attempt
under "tried"); ``python -m ucm.budget plan`` uses that timing and puts the
counts in the FREEZE.md fragment. A variant that raised CUDA out-of-memory
at every count up to 8 is recorded as ``"out_of_memory": true`` (K2
exhausted: K3 for D, else an owner decision). A variant that ran at some
count but stayed above the headroom at every count is *not* out of memory:
it is recorded as ``"out_of_memory": false, "headroom_exceeded": true`` with
the timing of the smallest count that ran; the plan warns and the owner
decides (never K3). Still timings and memory only.

**Re-timing arm D (PREREG.md Amendment 6).** Amendment 6 changed only arm
D's training-time backward (the plastic loop is recomputed in segments of
``model.config.PLASTIC_CHECKPOINT_SEGMENT`` steps instead of storing every
F_t), so ``--arms D`` re-times only D's variants in every config timed and
merges them into the existing ``<out>/probe.json``: every other arm's
record stays as it was, the "D" variant of each config is replaced, and
"plastic_checkpoint" ({config: {"amendment": 6, "segment": S}}) plus a
"retimed" note are written once every config is done (an interrupted
re-time leaves no marker). ``--arms D`` is refused without an existing
probe.json, when that probe lacks the Amendment 5 record
("memory_candidates"; an older probe needs the full probe), when it was made
on another GPU, with other steps, warm-up or seed, on another device, with
another amp setting, other dev data (manifest hash) or another study fact
count or source (the bank size), or does not hold the configs being
re-timed; the "retimed" note records these conditions. A full probe records "plastic_checkpoint" too. The
refusals above (``--study``, seeds, ``dev-probe-*``, dev data, 150/30 steps)
apply unchanged.

The timed steps include the trainers' log steps (``log_every``), so the
whole-batch diagnostic forward pass of a micro-batched step
(``ucm.train.micro``) is in the timing and the peak memory.

``overhead_a_steps_per_step``: the trainers also run the validation pass
(``val_bytes`` every ``val_every`` steps, a forward pass of
``ceil(val_bytes / (4 rows x text_seq_patches x P))`` chunks in every arm),
logging and checkpoints. The probe does not run them (no evaluation); they
are budgeted as ``chunks / (3 x val_every) + 0.01`` A-steps per step: one
chunk forward costs at most a third of A's forward-and-backward step, plus
1% for logging and checkpoints.
"""

from __future__ import annotations

import argparse
import gc
import math
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import experiments_s1 as X
from .train import local_rules as LR
from .train import train_bp as TB

PROBE_LABEL = "timing probe, not study"
DEFAULT_STEPS = 150
DEFAULT_WARMUP = 30
DEFAULT_SEED = 900
PROBE_PREFIX = "dev-probe-"
#: Training facts assumed for the study bank when no study data manifest is given (PREREG.md Amendment 1,
#: A1.2): a conservative upper bound (twenty times the --small target of 5,000 facts).
STUDY_FACTS_FALLBACK = 100_000
#: Seed of the synthetic padding entries of the memory bank.
PAD_SEED = 1_000_003
#: Rows drawn per block when the bank is padded (host RAM of one block: 2 x 65536 x 1024 int8 = 128 MB at most).
PAD_CHUNK_ROWS = 65536
#: Contingency K2 headroom rule (Amendment 2): a micro-batch count fits when its peak reserved CUDA memory is at
#: most this share of the GPU's total memory (room for the allocator's fragmentation, the display and the
#: evaluation passes).
HEADROOM = 0.90
#: A progress line every this many timed steps per variant (step, elapsed, seconds per step so far): a variant
#: of arm B at the study size takes about a minute per step, so 150 steps are hours without a line otherwise.
PROGRESS_EVERY = 10
#: Arms ``--arms`` re-times into an existing probe.json instead of writing a new one (PREREG.md Amendment 6).
RETIME_ARMS = ("D",)
#: Probe rule settings (dummy values on the registered grids, highest cost).
B_STATE_LR = 0.2
C_RULE = {"theta": 2.0, "rho": 0.5}


def check_probe_request(configs: Sequence[str], seed: int, out_dir: Path, study: bool = False,
                        steps: int = DEFAULT_STEPS, warmup: int = DEFAULT_WARMUP) -> None:
    """Refuse what Amendment 1 does not allow (``local_rules.HardRuleError``):
    ``--study``, a study seed or a seed below 900, an ``--out`` whose name
    does not start with "dev-probe-", or, when ``configs`` include ``s1``,
    any ``steps``/``warmup`` other than the registered 150/30. ValueError for
    an unknown config or ``warmup >= steps``."""
    if study:
        raise LR.HardRuleError("the timing probe refuses --study (PREREG.md Amendment 1: timing probe, not study)")
    seed = int(seed)
    if seed in LR.STUDY_SEEDS:
        raise LR.HardRuleError(f"seed {seed} is a study seed; the timing probe uses a dev seed >= "
                               f"{LR.DEV_SEED_MIN} (PREREG.md HARD RULE, Amendment 1)")
    if seed < LR.DEV_SEED_MIN:
        raise LR.HardRuleError(f"seed {seed} is below {LR.DEV_SEED_MIN}; the timing probe uses a dev seed "
                               f"(PREREG.md section 5, Amendment 1)")
    if not Path(out_dir).name.startswith(PROBE_PREFIX):
        raise LR.HardRuleError(f"the timing probe writes to a directory named {PROBE_PREFIX}* (PREREG.md "
                               f"Amendment 1), got {Path(out_dir).name!r}")
    bad = [c for c in configs if c not in X.CONFIGS]
    if bad or not configs:
        raise ValueError(f"--configs must list some of {X.CONFIGS}, got {list(configs)}")
    if not (int(steps) > int(warmup) >= 0):
        raise ValueError(f"need steps > warmup >= 0, got steps {steps}, warmup {warmup}")
    if X.STUDY_CONFIG in configs and (int(steps), int(warmup)) != (DEFAULT_STEPS, DEFAULT_WARMUP):
        raise LR.HardRuleError(f"the timing probe of the s1 model runs exactly {DEFAULT_STEPS} steps with "
                               f"{DEFAULT_WARMUP} warm-up steps (PREREG.md Amendment 1, A1.2), got {steps}/{warmup}")


def check_dev_data(data_dir: Path) -> dict[str, Any]:
    """The probe reads the dev data only (PREREG.md section 9, Amendment 1):
    ``<data>/manifest.json`` must say ``small: true``. Returns the manifest;
    raises ``HardRuleError``."""
    from .train.data import check_data_manifest

    man = check_data_manifest(data_dir)
    if man.get("small") is not True:
        raise LR.HardRuleError(f"{data_dir}: the timing probe draws its batches from the dev data only (manifest "
                               f"small: true; PREREG.md section 9, Amendment 1), got small {man.get('small')!r}")
    return man


def study_facts(study_data: Path | None) -> tuple[int, str]:
    """(number of study training facts, where it came from): the count
    ``steps.evalsets.facts_train`` of ``<study_data>/manifest.json`` (metadata
    only; ``study_data`` may also be the manifest file itself), else
    ``STUDY_FACTS_FALLBACK``."""
    if study_data is not None:
        path = Path(study_data)
        path = path if path.suffix == ".json" else path / "manifest.json"
        man = X.read_json(path)
        n = ((man.get("steps") or {}).get("evalsets") or {}).get("facts_train")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            return int(n), f"study data manifest ({path.name}: steps.evalsets.facts_train)"
    return STUDY_FACTS_FALLBACK, "registered constant STUDY_FACTS_FALLBACK"


def bank_target(dev_entries: int, dev_facts: int, n_study_facts: int) -> int:
    """Entries of the study bank: ``ceil(n_study_facts x dev entries per fact)``
    (symmetric inverses add entries), at least the dev bank's size."""
    per = (dev_entries / dev_facts) if dev_facts > 0 and dev_entries > 0 else 1.0
    return max(int(dev_entries), int(math.ceil(n_study_facts * per)))


def pad_bank(bank: Any, target: int, seed: int = PAD_SEED, chunk_rows: int = PAD_CHUNK_ROWS) -> Any:
    """``bank`` plus synthetic random bipolar (+1/-1) key and value rows up to
    ``target`` entries (ids continue after the largest one).

    Memory (PREREG.md Amendment 3): the padded bank is one preallocated
    tensor per code table on the bank's device, int8 for a compact bank (or
    an empty one), float32 otherwise. The padding is drawn on the CPU in
    blocks of ``chunk_rows`` rows straight into int8 (``random_`` on an int8
    tensor, then ``2 b - 1`` in place: no int64 or float intermediates) and
    copied block by block, so host RAM stays at one block. Deterministic in
    ``seed``. The draws differ from those of the float32 padding used before
    Amendment 3 (another generator call); the probe records timings and
    memory only, which do not depend on the values."""
    import torch

    from .model.core import MemoryBank

    n = len(bank)
    if target <= n:
        return bank
    g = torch.Generator().manual_seed(int(seed))
    extra = int(target) - n
    compact = bool(bank.compact) or n == 0
    dtype = torch.int8 if compact else torch.float32
    dev = bank.device
    K = bank.dim
    tables = []
    for codes in (bank.key_codes, bank.value_codes):
        out = torch.empty(int(target), K, dtype=dtype, device=dev)
        out[:n] = codes
        tables.append(out)
    block = torch.empty(min(int(chunk_rows), extra), K, dtype=torch.int8)
    for s0 in range(0, extra, int(chunk_rows)):
        rows = min(int(chunk_rows), extra - s0)
        for out in tables:                          # keys, then values, per block
            b = block[:rows]
            b.random_(0, 2, generator=g)
            b.mul_(2).sub_(1)
            out[n + s0:n + s0 + rows] = b.to(dev)
    start = int(bank.ids.max().item()) + 1 if n else 0
    ids = torch.cat([bank.ids, torch.arange(start, start + extra, dtype=torch.long, device=dev)])
    return MemoryBank._wrap(tables[0], tables[1], ids, compact)


def bank_device_bytes(bank: Any, device: Any) -> int:
    """Bytes the bank occupies on ``device`` for the reader: its stored codes
    and ids plus the reader's view (row norms of a compact bank; the unit
    copies of a float bank), each storage counted once."""
    if bank is None or len(bank) == 0:
        return 0
    view = bank.rows(device)
    seen: set[int] = set()
    total = 0
    for t in (bank.key_codes, bank.value_codes, bank.ids, view.ku, view.vu, view.kc, view.vc, view.kn, view.vn,
              view.ids):
        if t is None or t.device != view.ids.device:
            continue
        st = t.untyped_storage()
        if st.data_ptr() not in seen:
            seen.add(st.data_ptr())
            total += st.nbytes()
    return int(total)


def host_peak_rss_mb() -> float | None:
    """Peak resident host RAM of this process so far in MB
    (``resource.getrusage(RUSAGE_SELF).ru_maxrss``, KB on Linux), None where
    the ``resource`` module does not exist."""
    try:
        import resource
    except ImportError:  # pragma: no cover - not on Linux / WSL
        return None
    kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":  # pragma: no cover - bytes on macOS
        kb /= 1024
    return float(kb) / 1024


def variants(arms: Sequence[str]) -> list[tuple[str, str, dict[str, Any]]]:
    """(key, arm, rule_config) to time, in arm order."""
    out: list[tuple[str, str, dict[str, Any]]] = []
    for arm in arms:
        if arm == "B":
            for n in X.STUDY_GRIDS["B"]["inference_iters"]:
                out.append((f"B@inference_iters={n}", "B",
                            {"inference_iters": int(n), "state_lr": B_STATE_LR, "step_control": "backtrack"}))
        elif arm == "C":
            out.append(("C", "C", dict(C_RULE)))
        else:
            out.append((arm, arm, {}))
    return out


def overhead_a_steps(tcfg: TB.TrainConfig, patch_bytes: int) -> float:
    """Validation, logging and checkpoint allowance in A-steps per training step (module docstring)."""
    ov = 0.01
    if int(tcfg.val_every) > 0 and int(tcfg.text_batch) > 0:
        chunk = TB.VAL_ROWS * int(tcfg.text_seq_patches) * int(patch_bytes)
        chunks = math.ceil(int(tcfg.val_bytes) / max(1, chunk))
        ov += chunks / (3.0 * int(tcfg.val_every))
    return ov


def time_variant(config: str, arm: str, rule_config: Mapping[str, Any], seed: int, data_dir: Path,
                 cache_dir: Path, device: str, amp: bool, steps: int, warmup: int,
                 n_study_facts: int | None = None, micro_batches: int = 1,
                 progress: Callable[[str], None] | None = None, what: str = "",
                 progress_every: int = PROGRESS_EVERY) -> dict[str, Any]:
    """Time ``steps`` real training steps of ``arm`` (module docstring) on the
    dev data, with the memory bank padded to the study bank size when
    ``n_study_facts`` is given, over ``micro_batches`` micro-batches
    (contingency K2). Returns {"s_per_step" (median after warm-up),
    "s_per_step_mean", "peak_mem_mb", "peak_reserved_mb", "steps_measured",
    "params", "bank_entries", "micro_batches", "bank_device_mb" (the bank's
    codes, ids and reader view on the device), "bank_compact" (int8 codes,
    Amendment 3), "host_peak_rss_mb" (peak host RAM of the process so far)};
    no loss value. ``progress`` (when given) gets one line every
    ``progress_every`` steps: the step, the elapsed time and the mean seconds
    per step so far (a slow variant never looks like a hang)."""
    import torch

    from .model.model import UnifiedModel
    from .reason import make_codebooks
    from .train.data import batch_to_device

    params = {arm: {"rule_config": dict(rule_config)}} if rule_config else None
    plan = X.build_plans(config, [arm], [seed], cache_dir / "plan", params, amp=amp, study=False)[0]
    mcfg, tcfg = plan.mcfg, plan.tcfg
    dev = torch.device(device)
    if dev.type == "cuda" and not torch.cuda.is_available():
        raise ValueError("device 'cuda' requested but CUDA is not available")
    from .train.micro import check_divisible

    check_divisible(tcfg, int(micro_batches), mcfg.dropout)
    amp_on = tcfg.amp == "fp16" and dev.type == "cuda"
    TB.set_seeds(tcfg.seed, tcfg.deterministic)
    model = UnifiedModel(mcfg).to(dev)
    model.train()
    codebooks = make_codebooks(mcfg.hv_dim, seed=mcfg.hv_seed, kind=mcfg.hv_kind)
    bank = None
    if tcfg.use_memory and (tcfg.text_batch > 0 or tcfg.align_batch > 0):
        bank = TB.build_training_bank(data_dir, codebooks, device=dev)
        if n_study_facts:
            from .train.data import read_train_facts
            bank = pad_bank(bank, bank_target(len(bank), len(read_train_facts(data_dir)), n_study_facts))
    n_bank = len(bank) if bank is not None else 0
    bank_compact = bool(bank.compact) if bank is not None else None
    batcher = TB.build_batcher(mcfg, tcfg, data_dir, cache_dir, codebooks)
    opt = TB.make_optimizer(model, tcfg)
    sched = TB.make_scheduler(opt, tcfg)
    scaler = torch.amp.GradScaler("cuda") if (amp_on and plan.rule in X.SCALER_RULES) else None
    ctx = LR.StepContext(model=model, bank=bank, device=dev, amp_on=amp_on, scaler=scaler, tcfg=tcfg,
                         rule_config=dict(plan.rule_config), step=0)
    step_fn = X.step_fn_for(plan.rule, int(micro_batches))
    if dev.type == "cuda":
        torch.cuda.synchronize(dev)
        torch.cuda.reset_peak_memory_stats(dev)
    carry = None
    digest = None
    times: list[float] = []
    for step in range(int(steps)):
        t0 = time.perf_counter()
        cpu_batch = batcher.next_batch()
        digest = LR.batch_digest(digest, cpu_batch)
        batch = batch_to_device(cpu_batch, dev)
        log_now = (step + 1) % tcfg.log_every == 0
        ctx.step = step
        opt.zero_grad(set_to_none=True)
        res = step_fn(ctx, batch, carry if tcfg.carry_state else None, log_now)
        finite = bool(torch.isfinite(torch.as_tensor(res.loss).detach()))
        if finite:
            if scaler is not None:
                scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(model.parameters(), float(tcfg.grad_clip))
            if scaler is not None:
                scaler.step(opt)
                scaler.update()
            else:
                opt.step()
        sched.step()
        TB._moment_counts(batch, res.moments)
        carry = {k: v.detach() for k, v in res.state.items()} if tcfg.carry_state else None
        del res                      # loss, loss terms, diagnostics and extras are dropped unread
        if dev.type == "cuda":
            torch.cuda.synchronize(dev)
        times.append(time.perf_counter() - t0)
        if progress is not None and progress_every > 0 and ((step + 1) % progress_every == 0 or step + 1 == steps):
            done = sum(times)
            progress(f"[{PROBE_LABEL}] {what or config + ' ' + arm}"
                     + (f" ({micro_batches} micro-batches)" if micro_batches > 1 else "")
                     + f": step {step + 1}/{steps}, {done:.0f} s elapsed, {done / len(times):.2f} s/step so far"
                     + (" (warm-up)" if step + 1 <= warmup else ""))
    kept = times[int(warmup):]
    peak = float(torch.cuda.max_memory_allocated(dev)) / 2 ** 20 if dev.type == "cuda" else None
    peak_res = float(torch.cuda.max_memory_reserved(dev)) / 2 ** 20 if dev.type == "cuda" else None
    n_params = model.num_parameters()
    bank_bytes = bank_device_bytes(bank, dev)
    del model, opt, sched, batcher, bank, ctx, carry, scaler
    gc.collect()
    if dev.type == "cuda":
        torch.cuda.empty_cache()
    return {"s_per_step": float(statistics.median(kept)), "s_per_step_mean": float(statistics.fmean(kept)),
            "peak_mem_mb": peak, "peak_reserved_mb": peak_res, "steps_measured": len(kept), "params": n_params,
            "bank_entries": n_bank, "micro_batches": int(micro_batches),
            "bank_device_mb": bank_bytes / 2 ** 20, "bank_compact": bank_compact,
            "host_peak_rss_mb": host_peak_rss_mb()}


def is_out_of_memory(exc: BaseException) -> bool:
    """A CUDA out-of-memory error (``torch.cuda.OutOfMemoryError``, or a
    RuntimeError whose message says "out of memory", as older builds and
    cuBLAS allocation errors raise)."""
    import torch

    oom = getattr(torch.cuda, "OutOfMemoryError", None)
    if oom is not None and isinstance(exc, oom):
        return True
    return isinstance(exc, RuntimeError) and "out of memory" in str(exc).lower()


def fit_micro_batches(timer: Callable[[int], dict[str, Any]], total_mem_mb: float | None,
                      say: Callable[[str], None] = print, what: str = "",
                      headroom: float = HEADROOM) -> dict[str, Any]:
    """Contingency K2 (Amendment 2): ``timer(n)`` for n = 1, 2, 4, 8 until one
    runs without CUDA out-of-memory and with its peak reserved memory at most
    ``headroom`` x ``total_mem_mb``. Returns that timing plus
    "micro_batches", "out_of_memory": False, "headroom_exceeded": False and
    "tried" (every attempt: micro_batches, out_of_memory, peak memory,
    seconds per step).

    Two outcomes are kept apart when no count meets the headroom rule:

    * some count ran (no CUDA out-of-memory) but its peak stayed above the
      headroom at every count: "out_of_memory": False, "headroom_exceeded":
      True, and the timing of the **smallest count that ran** (its
      "micro_batches"). This is not an out-of-memory fact: never K3; the plan
      warns and the owner decides (A2.4);
    * every count up to 8 raised CUDA out-of-memory: {"out_of_memory": True,
      "headroom_exceeded": False, "micro_batches": None, "tried"} (K2
      exhausted: K3 for D, an owner decision for A, B and C)."""
    from .train.micro import MICRO_BATCHES

    tried: list[dict[str, Any]] = []
    first_ran: dict[str, Any] | None = None           # the timing of the smallest count that ran
    for n in MICRO_BATCHES:
        t: dict[str, Any] | None = None
        try:
            t = timer(n)
        except Exception as exc:  # noqa: BLE001 - only out-of-memory is handled; anything else propagates
            if not is_out_of_memory(exc):
                raise
        if t is None:
            # outside the except block, so the traceback no longer holds the attempt's tensors
            tried.append({"micro_batches": n, "out_of_memory": True})
            say(f"[{PROBE_LABEL}] {what}: CUDA out of memory with {n} micro-batch{'es' if n > 1 else ''} "
                f"(PREREG.md section 10, K2)")
            _free_cuda()
            continue
        peak = t.get("peak_reserved_mb")
        if peak is None:
            peak = t.get("peak_mem_mb")
        within = total_mem_mb is None or peak is None or float(peak) <= headroom * float(total_mem_mb)
        tried.append({"micro_batches": n, "out_of_memory": False, "s_per_step": t.get("s_per_step"),
                      "peak_mem_mb": t.get("peak_mem_mb"), "peak_reserved_mb": t.get("peak_reserved_mb"),
                      "within_headroom": within})
        if within:
            return {**t, "micro_batches": n, "out_of_memory": False, "headroom_exceeded": False, "tried": tried}
        if first_ran is None:
            first_ran = {**t, "micro_batches": n}
        say(f"[{PROBE_LABEL}] {what}: ran, but peak {float(peak):.0f} MB is above {100 * headroom:.0f}% of "
            f"{float(total_mem_mb):.0f} MB with {n} micro-batch{'es' if n > 1 else ''} (headroom rule, not out of "
            f"memory); trying more (K2)")
        _free_cuda()
    if first_ran is not None:
        # it ran: a headroom miss only, never out of memory and never K3 (Amendment 2, A2.4)
        return {**first_ran, "out_of_memory": False, "headroom_exceeded": True, "tried": tried}
    return {"out_of_memory": True, "headroom_exceeded": False, "micro_batches": None, "tried": tried}


def _free_cuda() -> None:
    import torch

    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def retime_base(out_dir: Path, configs: Sequence[str], seed: int, steps: int, warmup: int,
                gpu_name: str | None, conditions: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The existing probe.json that ``--arms D`` re-times arm D into (PREREG.md Amendment 6); raises
    ValueError when there is none, when it lacks the Amendment 5 record "memory_candidates" (or records
    another M than the preset's), was made on another GPU (``gpu_name``), with other steps, warm-up or seed,
    or does not hold every config in ``configs``. ``conditions`` (``retime_conditions``: device, amp, dev
    data manifest hash, study fact count and its source) must equal the base's too: D timed under other
    conditions (fp32, another bank size, other dev data) must not be merged into the other arms' timings."""
    from .model.config import candidate_read_mode

    path = Path(out_dir) / "probe.json"
    full = "run the full timing probe first (bash $L probe, or the probe phase without --arms)"
    if not path.is_file():
        raise ValueError(f"--arms D re-times arm D into an existing probe (PREREG.md Amendment 6), but there is no "
                         f"{path}; {full}")
    try:
        base = X.read_json(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"--arms D: cannot read {path} ({exc}); {full}") from exc
    if not isinstance(base, dict) or base.get("label") != PROBE_LABEL:
        raise ValueError(f"--arms D: {path} is not a timing probe file; {full}")
    cands = base.get("memory_candidates")
    for c in configs:
        want = candidate_read_mode(X.build_plans(c, ["B"], [seed], Path(out_dir) / "cache" / "plan")[0].mcfg)
        rec = cands.get(c) if isinstance(cands, dict) else None
        if not isinstance(rec, dict) or (rec.get("amendment"), rec.get("m")) != (want["amendment"], want["m"]):
            raise ValueError(f"--arms D: {path} does not record arm B's memory candidate reuse of PREREG.md "
                             f"Amendment 5 for {c} (\"memory_candidates\"); it predates Amendment 5, so every arm "
                             f"needs timing again: {full}")
    if base.get("gpu_name") != gpu_name:
        raise ValueError(f"--arms D: {path} was made on {base.get('gpu_name')!r}, this is {gpu_name!r}; re-time on "
                         f"the same GPU, or {full}")
    if (base.get("seed"), base.get("steps"), base.get("warmup")) != (int(seed), int(steps), int(warmup)):
        raise ValueError(f"--arms D: {path} was made with seed {base.get('seed')}, {base.get('steps')} steps and "
                         f"{base.get('warmup')} warm-up steps; this re-time uses {seed}, {steps} and {warmup}")
    missing = [c for c in configs if not isinstance(((base.get("configs") or {}).get(c) or {}).get("variants"), dict)]
    if missing:
        raise ValueError(f"--arms D: {path} holds no timings of {missing} (an interrupted probe?); {full}")
    have = retime_conditions_of(base)
    for k, v in dict(conditions or {}).items():
        if have.get(k) != v:
            raise ValueError(f"--arms D: {path} was timed with {k} {have.get(k)!r}, this re-time uses {v!r}; re-time "
                             f"arm D under the probe's conditions (bash $L probe --arms D passes them), or {full}")
    return base


def retime_conditions(device: str, amp: bool, cuda: bool, data_dir: Path, n_facts: int,
                      facts_src: str) -> dict[str, Any]:
    """The conditions a probe times under, as probe.json records them ("device", "amp",
    "data_manifest_sha256", "memory_bank" fact count and source); ``--arms D`` must match the base's."""
    return {"device": device, "amp": "fp16" if (amp and cuda) else "none",
            "data_manifest_sha256": X.sha256_file(Path(data_dir) / "manifest.json"),
            "study_facts_train": int(n_facts), "study_facts_source": facts_src}


def retime_conditions_of(pr: Mapping[str, Any]) -> dict[str, Any]:
    """``retime_conditions`` as recorded in the probe.json ``pr`` (None where it records none)."""
    bank = pr.get("memory_bank") if isinstance(pr.get("memory_bank"), Mapping) else {}
    return {"device": pr.get("device"), "amp": pr.get("amp"), "data_manifest_sha256": pr.get("data_manifest_sha256"),
            "study_facts_train": bank.get("study_facts_train"), "study_facts_source": bank.get("source")}


def run_probe(data_dir: Path, out_dir: Path, device: str = "cuda", amp: bool = True,
              configs: Sequence[str] = ("s1", "smoke"), arms: Sequence[str] = X.ARMS, seed: int = DEFAULT_SEED,
              steps: int = DEFAULT_STEPS, warmup: int = DEFAULT_WARMUP, study: bool = False,
              say: Callable[[str], None] = print, study_data: Path | None = None) -> dict[str, Any]:
    """Run the probe on the dev data ``data_dir`` and write ``<out>/probe.json``
    (timings only). ``study_data``: the study data directory, of which only
    ``manifest.json``'s fact count is read (module docstring). ``arms`` equal
    to ``RETIME_ARMS`` ("D"): re-time arm D into the existing probe.json
    (PREREG.md Amendment 6, module docstring). Returns the content of
    probe.json."""
    import torch

    check_probe_request(configs, seed, out_dir, study, steps, warmup)
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    check_dev_data(data_dir)
    n_facts, facts_src = study_facts(study_data)
    cuda = device == "cuda" and torch.cuda.is_available()
    if tuple(arms) == RETIME_ARMS:
        return _retime(data_dir, out_dir, device, amp, configs, seed, steps, warmup, say, n_facts, facts_src,
                       torch.cuda.get_device_name(0) if cuda else None)
    out_dir.mkdir(parents=True, exist_ok=True)
    total_mb = float(torch.cuda.get_device_properties(0).total_memory) / 2 ** 20 if cuda else None
    result: dict[str, Any] = {
        "label": PROBE_LABEL, "seed": int(seed), "steps": int(steps), "warmup": int(warmup),
        "device": device, "amp": "fp16" if (amp and cuda) else "none",
        "gpu_name": torch.cuda.get_device_name(0) if cuda else None,
        "gpu_capability": list(torch.cuda.get_device_capability(0)) if cuda else None,
        "torch": torch.__version__, "cuda": torch.version.cuda, "python": platform.python_version(),
        "data_manifest_sha256": X.sha256_file(data_dir / "manifest.json"), "data": "dev (small: true)",
        "memory_bank": {"study_facts_train": n_facts, "source": facts_src,
                        "padding": "synthetic random bipolar entries up to the study bank size",
                        "storage": "int8 +1/-1 codes (PREREG.md Amendment 3)"},
        "created_utc": X.utc_now(), "configs": {}, "total_mem_mb": total_mb, "headroom": HEADROOM,
        "measures": "median seconds per training step after warm-up and peak CUDA memory only; no loss, "
                    "no evaluation (PREREG.md Amendment 1); K2 micro-batch retries (Amendment 2)",
    }
    # the memory read mode each config times (PREREG.md Amendment 4): plan refuses (local path) or flags (RunPod) a
    # probe without it, i.e. one timed with the exact float32 scoring before the amendment
    from .model import core as C
    rdev = "cuda" if cuda else "cpu"
    mcfgs = {c: X.build_plans(c, ["A"], [seed], out_dir / "cache" / "plan")[0].mcfg for c in configs}
    result["memory_read"] = {c: C.presearch_read_mode(m, rdev) for c, m in mcfgs.items()}
    # arm B's training-time reads reuse memory candidates (PREREG.md Amendment 5): plan refuses (local path) or
    # flags (RunPod) a probe without this record, i.e. one that timed B with a full search at every read
    result["memory_candidates"] = {c: C.candidate_read_mode(m) for c, m in mcfgs.items()}
    say(f"[{PROBE_LABEL}] dev data; memory bank padded to {n_facts} study facts ({facts_src})")
    say(f"[{PROBE_LABEL}] memory read: " + ", ".join(
        f"{c} " + (f"fp16 pre-search M={v['m']} ({v['gemm_mode']})" if v["on_this_device"] else
                   f"exact fp32 scoring (pre-search {v['presearch']}, M={v['m']}, on {rdev})")
        for c, v in result["memory_read"].items()) + " (PREREG.md Amendment 4)")
    say(f"[{PROBE_LABEL}] arm B's training-time reads reuse memory candidates: " + ", ".join(
        f"{c} M={v['m']}" for c, v in result["memory_candidates"].items()) + " (PREREG.md Amendment 5)")
    # arm D's backward recomputes the plastic loop in segments (PREREG.md Amendment 6): plan refuses (local path) or
    # flags (RunPod) a probe without this record, i.e. one that timed D with the full-storage loop
    result["plastic_checkpoint"] = {c: C.plastic_checkpoint_mode() for c in configs}
    say(_checkpoint_line())
    for config in configs:
        block: dict[str, Any] = {"variants": {}}
        for key, arm, rc in variants(arms):
            t = _time_and_report(config, key, arm, rc, seed, data_dir, out_dir, device, amp, steps, warmup,
                                 n_facts, total_mb, say)
            block["variants"][key] = {"arm": arm, "rule_config": rc, **t}
            if t["out_of_memory"]:
                X.write_json(out_dir / "probe.json", {**result, "configs": {**result["configs"], config: block}})
        plan = X.build_plans(config, ["A"], [seed], out_dir / "cache" / "plan")[0]
        block["overhead_a_steps_per_step"] = overhead_a_steps(plan.tcfg, plan.mcfg.patch_bytes)
        block["train"] = {k: plan.tcfg.to_dict()[k] for k in ("text_batch", "text_seq_patches", "phys_batch",
                                                               "phys_seq_len", "align_batch", "val_every",
                                                               "val_bytes", "log_every", "amp")}
        result["configs"][config] = block
        X.write_json(out_dir / "probe.json", result)       # partial results survive an interruption
    result["host_peak_rss_mb"] = host_peak_rss_mb()
    X.write_json(out_dir / "probe.json", result)
    if result["host_peak_rss_mb"] is not None:
        say(f"[{PROBE_LABEL}] peak host RAM of the probe: {result['host_peak_rss_mb']:.0f} MB")
    say(f"[{PROBE_LABEL}] written {out_dir / 'probe.json'}")
    return result


def _checkpoint_line() -> str:
    """The printed record of the plastic loop's recompute segment (PREREG.md Amendment 6)."""
    from .model import core as C

    return (f"[{PROBE_LABEL}] arm D's backward recomputes the plastic loop in segments of "
            f"{C.plastic_checkpoint_mode()['segment']} steps (PREREG.md Amendment 6)")


def _time_and_report(config: str, key: str, arm: str, rc: dict[str, Any], seed: int, data_dir: Path, out_dir: Path,
                     device: str, amp: bool, steps: int, warmup: int, n_facts: int, total_mb: float | None,
                     say: Callable[[str], None]) -> dict[str, Any]:
    """Time one variant with the K2 retries (``fit_micro_batches``) and print its line(s); returns the timing."""
    say(f"[{PROBE_LABEL}] {config} {key}: {steps} steps ({warmup} warm-up)")

    def timer(n: int) -> dict[str, Any]:
        return time_variant(config, arm, rc, seed, data_dir, out_dir / "cache", device, amp, steps, warmup,
                            n_facts, micro_batches=n, progress=say, what=f"{config} {key}")

    t = fit_micro_batches(timer, total_mb, say, f"{config} {key}")
    if t["out_of_memory"]:
        # recorded (a memory fact, not a result): K2 exhausted, then K3 (D) or the owner's call
        say(f"[{PROBE_LABEL}] {config} {key}: does not fit even with 8 micro-batches (PREREG.md section 10, "
            f"K2 exhausted; K3 for D, otherwise an owner decision)")
        return t
    mem = "" if t["peak_mem_mb"] is None else f", peak {t['peak_mem_mb']:.0f} MB"
    if t.get("bank_device_mb") is not None:
        mem += f", bank {t['bank_device_mb']:.0f} MB on {device}"
    if t.get("host_peak_rss_mb") is not None:
        mem += f", peak host RAM {t['host_peak_rss_mb']:.0f} MB"
    mb = "" if t["micro_batches"] == 1 else f", {t['micro_batches']} micro-batches (K2)"
    say(f"[{PROBE_LABEL}] {config} {key}: {t['s_per_step']:.4f} s/step{mem}{mb}")
    if t.get("headroom_exceeded"):
        say(f"[{PROBE_LABEL}] {config} {key}: WARNING: it ran with every count tried, but its peak memory "
            f"stayed above {100 * HEADROOM:.0f}% of the GPU's memory even with 8 micro-batches (headroom "
            f"rule only; it did not run out of memory, so this is not K3). Recorded with the smallest count "
            f"that ran ({t['micro_batches']}); the owner decides (PREREG.md Amendment 2, A2.4)")
    return t


def _retime(data_dir: Path, out_dir: Path, device: str, amp: bool, configs: Sequence[str], seed: int, steps: int,
            warmup: int, say: Callable[[str], None], n_facts: int, facts_src: str,
            gpu_name: str | None) -> dict[str, Any]:
    """``--arms D`` (PREREG.md Amendment 6): time arm D's variants of every config again and merge them into the
    existing ``<out>/probe.json`` (``retime_base``); the other arms' records stay as they were. The marker
    "plastic_checkpoint" and the "retimed" note are written only once every config is done."""
    import torch

    from .model import core as C

    cuda = device == "cuda" and torch.cuda.is_available()
    cond = retime_conditions(device, amp, cuda, data_dir, n_facts, facts_src)
    base = retime_base(out_dir, configs, seed, steps, warmup, gpu_name, cond)
    total_mb = float(torch.cuda.get_device_properties(0).total_memory) / 2 ** 20 if cuda else None
    # an interrupted re-time must not look complete: the marker goes in at the end only
    old_mark = base.pop("plastic_checkpoint", None)
    kept = {c: v for c, v in old_mark.items() if c not in configs} if isinstance(old_mark, dict) else {}
    say(f"[{PROBE_LABEL}] re-timing arm D only into {out_dir / 'probe.json'}; the other arms' timings are kept "
        f"(PREREG.md Amendment 6)")
    say(f"[{PROBE_LABEL}] dev data; memory bank padded to {n_facts} study facts ({facts_src})")
    say(_checkpoint_line())
    for config in configs:
        for key, arm, rc in variants(RETIME_ARMS):
            t = _time_and_report(config, key, arm, rc, seed, data_dir, out_dir, device, amp, steps, warmup,
                                 n_facts, total_mb, say)
            base["configs"][config]["variants"][key] = {"arm": arm, "rule_config": rc, **t}
            X.write_json(out_dir / "probe.json", base)             # partial results survive an interruption
    base["plastic_checkpoint"] = {**kept, **{c: C.plastic_checkpoint_mode() for c in configs}}
    base["retimed"] = {"arms": list(RETIME_ARMS), "configs": list(configs), "amendment": 6,
                       "created_utc": X.utc_now(), "torch": torch.__version__, "cuda": torch.version.cuda,
                       "gpu_name": gpu_name, **cond, "host_peak_rss_mb": host_peak_rss_mb()}
    X.write_json(out_dir / "probe.json", base)
    say(f"[{PROBE_LABEL}] arm D merged into {out_dir / 'probe.json'} (PREREG.md Amendment 6)")
    return base


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m ucm.probe", description="S1 timing probe (PREREG.md Amendment 1); "
                                "records seconds per step and peak memory only.")
    p.add_argument("--data", required=True, help="the dev data (small: true)")
    p.add_argument("--study-data", default=None,
                   help="study data directory: only the training-fact count in its manifest.json is read")
    p.add_argument("--out", required=True, help="directory named dev-probe-*")
    p.add_argument("--device", default="cuda", choices=("cpu", "cuda"))
    p.add_argument("--amp", action="store_true")
    p.add_argument("--configs", default="s1,smoke")
    p.add_argument("--arms", default="A,B,C,D",
                   help="arms to time; D alone re-times arm D into the existing probe.json (PREREG.md Amendment 6)")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--steps", type=int, default=DEFAULT_STEPS)
    p.add_argument("--warmup", type=int, default=DEFAULT_WARMUP)
    p.add_argument("--study", action="store_true", help=argparse.SUPPRESS)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        run_probe(Path(args.data), Path(args.out), args.device, args.amp,
                  [c.strip() for c in args.configs.split(",") if c.strip()], X.parse_arms(args.arms), args.seed,
                  args.steps, args.warmup, args.study, study_data=Path(args.study_data) if args.study_data else None)
    except LR.HardRuleError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
