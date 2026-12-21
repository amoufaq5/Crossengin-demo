#!/usr/bin/env python3
"""Arm B's memory-candidate drift (PREREG.md Amendment 5). Development measurement: dev/smoke, not study.

Usage::

    python scripts/pc_candidate_drift.py --config smoke --data /path/to/ucm_data --out runs/dev-a5-smoke \\
        --seed 900 [--steps 10] [--inference-iters 8] [--state-lr 0.1] [--step-control backtrack] \\
        [--presearch-cpu] [--presearch-m 64] [--extra-entries 0]

What it does (every printed line, the log headers and ``drift_summary.json`` carry "dev/smoke, not study"):

* Trains arm B for ``--steps`` steps with ``local_rules.run_rule_training`` (the ``ucm.train.train_pc`` loop,
  dev seeds >= 900, ``tiny`` or ``smoke`` only, output under ``runs/dev-*``). Every step is computed three
  times from the same state, batch and RNG state:
  1. **full**: ``pc_train_step(memory_candidates=False)``: every read searches the whole bank (before
     Amendment 5); its loss and gradient are kept for the comparison only;
  2. **candidates**: ``pc_train_step(memory_candidates=True)``: the reads after the first reuse the step's
     candidates (Amendment 5); this is the step the run trains on;
  3. **monitored**: the same as 2 with the drift monitor on every candidate read of every memory stream
     (``CandidateDriftMonitor``, with the largest |r| difference per read); its gradient must equal 2's
     bit for bit (checked every step: the monitor never changes training).
* Per step (``drift.jsonl``): the counts of the monitor per stream and per read (in call order: per inference
  iteration the gradient read and, with backtracking, the check read; then the weight-gradient read), the
  largest |r| difference, the loss and final-energy differences between 1 and 2, the relative L2 difference
  and the cosine of the gradients (also after the global-norm clip), and the seconds of 1 and 2.
* ``--presearch-cpu`` forces the Amendment 4 fp16 pre-search on CPU (emulated: fp16 operands summed in
  float32), the study's read; then the full read and the fresh search of the monitor share the tie rule of
  the candidate read, and steps without drift are bit-identical. Without it on CPU the reads use the exact
  float32 scoring: the full path then keeps ``torch.topk``'s unspecified order among equal keys while the
  candidate path keeps the lower entry ids, so their gradients also differ by the tie rule (the monitor's
  fresh search uses the candidate path's tie rule and counts drift only).
* ``--presearch-m M`` sets ``memory_presearch`` "fp16" with M (the ``tiny`` preset has it off).
* ``--init-ckpt PATH`` starts from the weights of a development checkpoint (``model_state`` only; the
  optimizer starts fresh), so the drift is measured on a trained network and not only at initialisation.
* ``--extra-entries N`` (at most 200,000; development stress test, never the study data) appends N synthetic
  random +1/-1 entries (fixed seed) to the training bank, so the candidates compete with more entries.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LABEL = "dev/smoke, not study"
MAX_EXTRA_ENTRIES = 200_000


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts/pc_candidate_drift.py", description=__doc__.split("\n")[0])
    p.add_argument("--config", required=True, choices=("tiny", "smoke"))
    p.add_argument("--data", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--seed", type=int, default=900)
    p.add_argument("--steps", type=int, default=10)
    p.add_argument("--inference-iters", type=int, default=8)
    p.add_argument("--state-lr", type=float, default=0.1)
    p.add_argument("--step-control", default="backtrack", choices=("backtrack", "fixed"))
    p.add_argument("--presearch-cpu", action="store_true")
    p.add_argument("--presearch-m", type=int, default=None)
    p.add_argument("--extra-entries", type=int, default=0)
    p.add_argument("--init-ckpt", default=None)
    p.add_argument("--device", default="cpu")
    p.add_argument("--study", action="store_true", help=argparse.SUPPRESS)
    return p


def _check(args: argparse.Namespace) -> None:
    from ucm.train import local_rules as LR

    if args.study:
        raise SystemExit("error: --study is refused: this is a development measurement (dev/smoke, not study)")
    if args.seed in LR.STUDY_SEEDS or args.seed < LR.DEV_SEED_MIN:
        raise SystemExit(f"error: seed {args.seed} refused: development seeds are >= {LR.DEV_SEED_MIN}")
    out = Path(args.out).resolve()
    runs = (ROOT / "runs").resolve()
    if out.parent != runs or not out.name.startswith("dev-"):
        raise SystemExit(f"error: --out must be runs/dev-* under {runs} (got {out})")
    if not (0 <= args.extra_entries <= MAX_EXTRA_ENTRIES):
        raise SystemExit(f"error: --extra-entries must be 0..{MAX_EXTRA_ENTRIES}")


def _extend_bank(n: int, seed: int):
    """Wrap ``train_bp.build_training_bank`` so the bank gets ``n`` synthetic +1/-1 entries after its own."""
    import torch

    from ucm.model.core import MemoryBank
    from ucm.train import train_bp as TB

    real_build = TB.build_training_bank

    def build(data_dir, codebooks, device="cpu"):
        bank = real_build(data_dir, codebooks, device="cpu")
        K = bank.dim
        g = torch.Generator().manual_seed(seed)
        keys = (torch.randint(0, 2, (n, K), generator=g, dtype=torch.int8) * 2 - 1)
        vals = (torch.randint(0, 2, (n, K), generator=g, dtype=torch.int8) * 2 - 1)
        start = int(bank.ids.max()) + 1 if len(bank) else 0
        out = MemoryBank(torch.cat([bank.key_codes.to(torch.int8), keys]),
                         torch.cat([bank.value_codes.to(torch.int8), vals]),
                         torch.cat([bank.ids, torch.arange(start, start + n)]))
        return out.to(device)

    TB.build_training_bank = build


def _grads(model) -> dict[str, Any]:
    return {n: p.grad.detach().clone() for n, p in model.named_parameters() if p.grad is not None}


def _compare(a: dict[str, Any], b: dict[str, Any], clip: float) -> dict[str, float]:
    import torch

    names = sorted(set(a) | set(b))
    va = torch.cat([a[n].flatten().double() if n in a else torch.zeros_like(b[n]).flatten().double() for n in names])
    vb = torch.cat([b[n].flatten().double() if n in b else torch.zeros_like(a[n]).flatten().double() for n in names])
    na, nb = float(va.norm()), float(vb.norm())
    ca, cb = min(1.0, clip / max(na, 1e-12)), min(1.0, clip / max(nb, 1e-12))
    rel = float((va - vb).norm()) / max(na, 1e-30)
    rel_clip = float((ca * va - cb * vb).norm()) / max(ca * na, 1e-30)
    cos = float(va @ vb) / max(na * nb, 1e-30)
    return {"grad_norm_full": na, "grad_norm_cand": nb, "grad_rel_l2": rel, "grad_rel_l2_clipped": rel_clip,
            "grad_cosine": cos, "max_abs": float((va - vb).abs().max()) if va.numel() else 0.0}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _check(args)
    import torch

    from ucm.model.config import ModelConfig
    from ucm.train import local_rules as LR
    from ucm.train import train_bp as TB
    from ucm.train import train_pc as TP

    over: dict[str, Any] = {"plastic_eta": 0.0}
    if args.presearch_m is not None:
        over.update(memory_presearch="fp16" if args.presearch_m > 0 else "off", memory_presearch_m=args.presearch_m)
    mcfg = ModelConfig.preset(args.config, **over)
    tcfg = TB.TrainConfig.preset(args.config, steps=args.steps, seed=args.seed, log_every=1,
                                 ckpt_every=max(1, args.steps), val_every=0)
    LR.check_hard_rule(mcfg, tcfg)
    pcfg = TP.PCConfig(inference_iters=args.inference_iters, state_lr=args.state_lr,
                       step_control=args.step_control).validate()
    if args.extra_entries:
        _extend_bank(args.extra_entries, seed=args.seed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    drift_f = open(out / "drift.jsonl", "a", encoding="utf-8")
    drift_f.write(json.dumps({"header": True, "label": LABEL}) + "\n")
    setting = {"config": args.config, "seed": args.seed, "pc": pcfg.to_dict(), "presearch_cpu": args.presearch_cpu,
               "memory_presearch": mcfg.memory_presearch, "memory_presearch_m": mcfg.memory_presearch_m,
               "extra_entries": args.extra_entries, "device": args.device, "init_ckpt": args.init_ckpt}
    records: list[dict[str, Any]] = []
    init = {"done": args.init_ckpt is None}

    def step_fn(ctx, batch, carry, log_now):
        model = ctx.model
        reader = model.core.reader
        reader.presearch_cpu = bool(args.presearch_cpu)
        if not init["done"]:
            payload = TB._load_payload(Path(args.init_ckpt))
            model.load_state_dict(payload["model_state"])
            init["done"] = True
            print(f"[{LABEL}] weights from {args.init_ckpt} (step {payload.get('step')}, "
                  f"rule {payload.get('rule', 'bp')})")
        rng = TB._get_rng()
        model.zero_grad(set_to_none=True)
        t0 = time.perf_counter()
        full = TP.pc_train_step(ctx, batch, carry, False, memory_candidates=False, monitor=False)
        t_full = time.perf_counter() - t0
        g_full = _grads(model)
        TB._set_rng(rng)
        model.zero_grad(set_to_none=True)
        t0 = time.perf_counter()
        cand = TP.pc_train_step(ctx, batch, carry, False, memory_candidates=True, monitor=False)
        t_cand = time.perf_counter() - t0
        g_cand = _grads(model)
        TB._set_rng(rng)
        model.zero_grad(set_to_none=True)
        mon = TP.pc_train_step(ctx, batch, carry, log_now, memory_candidates=True, monitor=True, r_diff=True)
        g_mon = _grads(model)
        same = set(g_mon) == set(g_cand) and all(torch.equal(g_mon[n], g_cand[n]) for n in g_cand)
        same = same and torch.equal(mon.loss, cand.loss)
        if not same:
            raise RuntimeError("the drift monitor changed the step (it must not)")
        rec = {"step": ctx.step + 1, "label": LABEL, **setting,
               "drift": mon.extra["memory_candidates"], "loss_full": float(full.loss), "loss_cand": float(cand.loss),
               "loss_abs_diff": abs(float(full.loss) - float(cand.loss)),
               "energy_final_full": full.extra["energy_final"], "energy_final_cand": cand.extra["energy_final"],
               "weight_energy_abs_diff": abs(full.extra["weight_energy"] - cand.extra["weight_energy"]),
               "bit_identical": bool(torch.equal(full.loss, cand.loss) and set(g_full) == set(g_cand)
                                     and all(torch.equal(g_full[n], g_cand[n]) for n in g_full)),
               **_compare(g_full, g_cand, float(ctx.tcfg.grad_clip)), "s_full": t_full, "s_cand": t_cand,
               "monitor_unchanged": True}
        records.append(rec)
        drift_f.write(json.dumps(rec, sort_keys=True) + "\n")
        drift_f.flush()
        d = rec["drift"]
        print(f"[{LABEL}] step {rec['step']}: outside {d['outside']}/{d['positions']} position-reads "
              f"({d['fraction_outside']:.4%}), ids differ {d['ids_differ']}, max |dr| "
              f"{max(s.get('max_r_diff', 0.0) for s in d['streams'].values()):.2e}, grad rel L2 "
              f"{rec['grad_rel_l2']:.2e}, bit-identical {rec['bit_identical']}, s full {t_full:.2f} cand {t_cand:.2f}")
        model.zero_grad(set_to_none=True)
        for n, p in model.named_parameters():
            if n in g_cand:
                p.grad = g_cand[n]
        return cand

    try:
        cmd = ["scripts/pc_candidate_drift.py", *(argv or sys.argv[1:])]
        summary = LR.run_rule_training(TP.RULE, pcfg.to_dict(), step_fn, mcfg, tcfg, args.data, out,
                                       device=args.device, argv=cmd, verbose=False)
    finally:
        drift_f.close()
    pos = sum(r["drift"]["positions"] for r in records)
    outside = sum(r["drift"]["outside"] for r in records)
    differ = sum(r["drift"]["ids_differ"] for r in records)
    by_stream: dict[str, list[int]] = {}
    per_read: dict[str, list[list[int]]] = {}
    for r in records:
        for s, v in r["drift"]["streams"].items():
            acc = by_stream.setdefault(s, [0, 0, 0])
            acc[0] += v["positions"]
            acc[1] += v["outside"]
            acc[2] += v["ids_differ"]
            pr = per_read.setdefault(s, [[0, 0, 0] for _ in v["per_read"]])
            for i, (a, b, c) in enumerate(v["per_read"]):
                if i < len(pr):
                    pr[i][0] += a
                    pr[i][1] += b
                    pr[i][2] += c
    final_reads = {s: v[-1] for s, v in per_read.items() if v}
    fin_pos = sum(v[0] for v in final_reads.values())
    fin_out = sum(v[1] for v in final_reads.values())
    res = {"label": LABEL, **setting, "steps": len(records), "status": summary["status"],
           "position_reads": pos, "outside": outside, "ids_differ": differ,
           "fraction_outside": outside / pos if pos else 0.0, "fraction_ids_differ": differ / pos if pos else 0.0,
           "weight_read_positions": fin_pos, "weight_read_outside": fin_out,
           "weight_read_fraction_outside": fin_out / fin_pos if fin_pos else 0.0,
           "by_stream": {s: {"positions": v[0], "outside": v[1], "ids_differ": v[2],
                             "fraction_outside": v[1] / v[0] if v[0] else 0.0} for s, v in sorted(by_stream.items())},
           "per_read_by_stream": per_read,
           "max_r_diff": max((s.get("max_r_diff", 0.0) for r in records for s in r["drift"]["streams"].values()),
                             default=0.0),
           "steps_bit_identical": sum(int(r["bit_identical"]) for r in records),
           "steps_with_drift": sum(int(r["drift"]["outside"] > 0 or r["drift"]["ids_differ"] > 0) for r in records),
           "grad_rel_l2_max": max((r["grad_rel_l2"] for r in records), default=0.0),
           "grad_rel_l2_max_no_drift": max((r["grad_rel_l2"] for r in records
                                            if not (r["drift"]["outside"] or r["drift"]["ids_differ"])), default=0.0),
           "grad_cosine_min": min((r["grad_cosine"] for r in records), default=1.0),
           "loss_abs_diff_max": max((r["loss_abs_diff"] for r in records), default=0.0),
           "s_full_mean": sum(r["s_full"] for r in records) / max(1, len(records)),
           "s_cand_mean": sum(r["s_cand"] for r in records) / max(1, len(records)),
           "monitor_unchanged_steps": sum(int(r["monitor_unchanged"]) for r in records)}
    if res["s_cand_mean"] > 0:
        res["speedup_cpu"] = res["s_full_mean"] / res["s_cand_mean"]
    (out / "drift_summary.json").write_text(json.dumps(res, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    brief = {k: v for k, v in res.items() if k != "per_read_by_stream"}
    print(f"[{LABEL}] summary: {json.dumps(brief, sort_keys=True)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
