"""Timing probe of the S1 study (PREREG.md Amendment 1 item b). Timing probe, not study.

Usage::

    python -m ucm.probe --data DEV_DATA --out runs/dev-probe-<gpu> --device cuda --amp \\
        [--study-data data_cache/s1] [--configs s1,smoke] [--arms A,B,C,D] [--seed 900]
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


def pad_bank(bank: Any, target: int, seed: int = PAD_SEED) -> Any:
    """``bank`` plus synthetic random bipolar (+1/-1) key and value rows up to
    ``target`` entries (ids continue after the largest one)."""
    import torch

    from .model.core import MemoryBank

    n = len(bank)
    if target <= n:
        return bank
    g = torch.Generator().manual_seed(int(seed))
    extra = int(target) - n
    keys = torch.randint(0, 2, (extra, bank.dim), generator=g).float().mul_(2).sub_(1)
    vals = torch.randint(0, 2, (extra, bank.dim), generator=g).float().mul_(2).sub_(1)
    start = int(bank.ids.max().item()) + 1 if n else 0
    ids = torch.arange(start, start + extra, dtype=torch.long)
    dev = bank.keys.device
    return MemoryBank(torch.cat([bank.keys, keys.to(dev)]), torch.cat([bank.values, vals.to(dev)]),
                      torch.cat([bank.ids, ids.to(dev)]))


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
                 n_study_facts: int | None = None) -> dict[str, Any]:
    """Time ``steps`` real training steps of ``arm`` (module docstring) on the
    dev data, with the memory bank padded to the study bank size when
    ``n_study_facts`` is given. Returns {"s_per_step" (median after warm-up),
    "s_per_step_mean", "peak_mem_mb", "steps_measured", "params",
    "bank_entries"}; no loss value."""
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
    batcher = TB.build_batcher(mcfg, tcfg, data_dir, cache_dir, codebooks)
    opt = TB.make_optimizer(model, tcfg)
    sched = TB.make_scheduler(opt, tcfg)
    scaler = torch.amp.GradScaler("cuda") if (amp_on and plan.rule in X.SCALER_RULES) else None
    ctx = LR.StepContext(model=model, bank=bank, device=dev, amp_on=amp_on, scaler=scaler, tcfg=tcfg,
                         rule_config=dict(plan.rule_config), step=0)
    step_fn = X._step_fn(plan.rule)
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
    kept = times[int(warmup):]
    peak = float(torch.cuda.max_memory_allocated(dev)) / 2 ** 20 if dev.type == "cuda" else None
    n_params = model.num_parameters()
    del model, opt, sched, batcher, bank, ctx, carry, scaler
    gc.collect()
    if dev.type == "cuda":
        torch.cuda.empty_cache()
    return {"s_per_step": float(statistics.median(kept)), "s_per_step_mean": float(statistics.fmean(kept)),
            "peak_mem_mb": peak, "steps_measured": len(kept), "params": n_params, "bank_entries": n_bank}


def run_probe(data_dir: Path, out_dir: Path, device: str = "cuda", amp: bool = True,
              configs: Sequence[str] = ("s1", "smoke"), arms: Sequence[str] = X.ARMS, seed: int = DEFAULT_SEED,
              steps: int = DEFAULT_STEPS, warmup: int = DEFAULT_WARMUP, study: bool = False,
              say: Callable[[str], None] = print, study_data: Path | None = None) -> dict[str, Any]:
    """Run the probe on the dev data ``data_dir`` and write ``<out>/probe.json``
    (timings only). ``study_data``: the study data directory, of which only
    ``manifest.json``'s fact count is read (module docstring). Returns the
    content of probe.json."""
    import torch

    check_probe_request(configs, seed, out_dir, study, steps, warmup)
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    check_dev_data(data_dir)
    n_facts, facts_src = study_facts(study_data)
    out_dir.mkdir(parents=True, exist_ok=True)
    cuda = device == "cuda" and torch.cuda.is_available()
    result: dict[str, Any] = {
        "label": PROBE_LABEL, "seed": int(seed), "steps": int(steps), "warmup": int(warmup),
        "device": device, "amp": "fp16" if (amp and cuda) else "none",
        "gpu_name": torch.cuda.get_device_name(0) if cuda else None,
        "gpu_capability": list(torch.cuda.get_device_capability(0)) if cuda else None,
        "torch": torch.__version__, "cuda": torch.version.cuda, "python": platform.python_version(),
        "data_manifest_sha256": X.sha256_file(data_dir / "manifest.json"), "data": "dev (small: true)",
        "memory_bank": {"study_facts_train": n_facts, "source": facts_src,
                        "padding": "synthetic random bipolar entries up to the study bank size"},
        "created_utc": X.utc_now(), "configs": {},
        "measures": "median seconds per training step after warm-up and peak CUDA memory only; no loss, "
                    "no evaluation (PREREG.md Amendment 1)",
    }
    say(f"[{PROBE_LABEL}] dev data; memory bank padded to {n_facts} study facts ({facts_src})")
    for config in configs:
        block: dict[str, Any] = {"variants": {}}
        for key, arm, rc in variants(arms):
            say(f"[{PROBE_LABEL}] {config} {key}: {steps} steps ({warmup} warm-up)")
            try:
                t = time_variant(config, arm, rc, seed, data_dir, out_dir / "cache", device, amp, steps, warmup,
                                 n_facts)
            except torch.cuda.OutOfMemoryError:
                # recorded (it is a memory fact, not a result); contingency K2 is then the owner's call
                block["variants"][key] = {"arm": arm, "rule_config": rc, "out_of_memory": True}
                say(f"[{PROBE_LABEL}] {config} {key}: CUDA out of memory (PREREG.md section 10, K2)")
                gc.collect()
                torch.cuda.empty_cache()
                continue
            block["variants"][key] = {"arm": arm, "rule_config": rc, **t}
            mem = "" if t["peak_mem_mb"] is None else f", peak {t['peak_mem_mb']:.0f} MB"
            say(f"[{PROBE_LABEL}] {config} {key}: {t['s_per_step']:.4f} s/step{mem}")
        plan = X.build_plans(config, ["A"], [seed], out_dir / "cache" / "plan")[0]
        block["overhead_a_steps_per_step"] = overhead_a_steps(plan.tcfg, plan.mcfg.patch_bytes)
        block["train"] = {k: plan.tcfg.to_dict()[k] for k in ("text_batch", "text_seq_patches", "phys_batch",
                                                               "phys_seq_len", "align_batch", "val_every",
                                                               "val_bytes", "log_every", "amp")}
        result["configs"][config] = block
        X.write_json(out_dir / "probe.json", result)       # partial results survive an interruption
    X.write_json(out_dir / "probe.json", result)
    say(f"[{PROBE_LABEL}] written {out_dir / 'probe.json'}")
    return result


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
    p.add_argument("--arms", default="A,B,C,D")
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
