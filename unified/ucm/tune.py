"""Tuning queue of the S1 study (PREREG.md section 9 and Amendment 1 item f). Dev/smoke, not study.

Usage::

    python -m ucm.tune queue [--reduced]                          # print the configurations, nothing runs
    python -m ucm.tune run --data DIR --root DIR [--device cuda --amp] [--reduced] [--stage grid|rerun|all]
    python -m ucm.tune summarize --root DIR [--reduced]           # selection table + freeze "arms" block

Every configuration is one ``smoke`` run of ``TUNE_STEPS`` (3,000) optimizer
steps on dev seed 900 with the dev data, run through the S1 harness
(``ucm.experiments_s1 --train-only``: training only, no evaluation), in a
directory ``<root>/dev-tune-<arm>-<nn>`` (``nn`` = the 1-based index of the
configuration in the full registered grid, so names never change). The
queue is resumable: a finished configuration is skipped and an interrupted
one resumes from its checkpoint. After the grid, the selected configuration
of each arm is rerun on dev seeds 901 and 902 (``<root>/dev-tune-<arm>-selected``),
for the record only. **Disk:** once a tuning harness call has finished,
every ``step-*.pt`` below its directory is deleted (``prune_checkpoints``);
only ``last.pt`` stays (resuming needs only it, and selection reads only the
logs). A tuning run therefore keeps one checkpoint (about 20 MB for the
smoke preset) instead of 31.

Grids (PREREG.md section 9, smoke ``lr``; the study ``lr`` is 0.6 x the
selected one)::

    A  lr {3e-4, 6e-4, 1e-3, 2e-3}
    B  lr {3e-4, 1e-3} x inference_iters {4, 8, 16} x state_lr {0.05, 0.2}   (step_control "backtrack")
    C  lr {3e-4, 1e-3, 3e-3} x theta {1, 2} x rho {0.25, 0.5}
    D  lr {3e-4, 6e-4, 1e-3, 2e-3}

**Reduced grid (Amendment 1 item f, fixed before any tuning run).** When the
projected tuning cost of the full grids exceeds the 8 USD share
(``ucm.budget.tuning_projection``), every arm whose grid has more than 6
configurations keeps exactly those whose level indices (position of each
value in its registered list, 0-based) sum to an even number: a half
fraction that keeps every value of every hyperparameter, and for B every
``lr`` with every ``inference_iters``. B and C go from 12 to 6
configurations; A and D (4 each) are unchanged. The same rule applies to
every arm.

**Selection (PREREG.md section 9).** Lowest final smoke ``val_bpb`` among
the configurations whose run finished and whose last logged loss terms are
all finite; among those within 0.01 bpb of the lowest, the lowest final
``phys`` loss. When no configuration of an arm is finite: its smallest
``lr`` with the median value of every other hyperparameter (of a two-value
list, the smaller one; Amendment 1). An arm is never dropped.

Every file written here is labelled "dev/smoke, not study".
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import experiments_s1 as X

DEV_LABEL = X.DEV_LABEL
ARMS = X.ARMS
TUNE_STEPS = 3000
TUNE_SEED = 900
RERUN_SEEDS = (901, 902)
MAX_REDUCED = 6
TIE_BPB = 0.01


def _keys(arm: str) -> list[str]:
    return list(X.STUDY_GRIDS[arm])


def full_grid(arm: str) -> list[dict[str, Any]]:
    """Every configuration of ``arm``'s registered grid, in registered order
    (lexicographic in the order of the PREREG.md section 9 table): each
    {"index" (1-based), "levels" (0-based index per key), "lr", "rule_config"}."""
    keys = _keys(arm)
    lists = [X.STUDY_GRIDS[arm][k] for k in keys]
    out = []
    for n, levels in enumerate(itertools.product(*[range(len(v)) for v in lists]), start=1):
        vals = {k: lists[i][levels[i]] for i, k in enumerate(keys)}
        rc = {k: v for k, v in vals.items() if k != "lr"}
        out.append({"index": n, "levels": list(levels), "lr": float(vals["lr"]), "rule_config": rc})
    return out


def reduce_grid(configs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Amendment 1 item f: a grid of more than ``MAX_REDUCED`` configurations
    keeps those whose level indices sum to an even number; smaller grids are
    unchanged."""
    configs = [dict(c) for c in configs]
    if len(configs) <= MAX_REDUCED:
        return configs
    kept = [c for c in configs if sum(c["levels"]) % 2 == 0]
    if len(kept) > MAX_REDUCED:
        raise ValueError(f"the reduced grid has {len(kept)} > {MAX_REDUCED} configurations")
    return kept


def grid(arm: str, reduced: bool = False) -> list[dict[str, Any]]:
    """The tuning configurations of ``arm`` (full, or reduced by ``reduce_grid``)."""
    g = full_grid(arm)
    return reduce_grid(g) if reduced else g


def run_name(arm: str, index: int) -> str:
    return f"dev-tune-{arm}-{int(index):02d}"


def queue(reduced: bool = False, arms: Sequence[str] = ARMS) -> list[dict[str, Any]]:
    """The grid queue in run order (arms A, B, C, D; registered order inside an arm)."""
    return [{"arm": a, "name": run_name(a, c["index"]), **c} for a in arms for c in grid(a, reduced)]


def fallback_config(arm: str) -> dict[str, Any]:
    """No finite configuration: the smallest ``lr`` with the median of every
    other hyperparameter (the smaller middle value of an even-length list)."""
    keys = _keys(arm)
    rc = {}
    for k in keys:
        if k == "lr":
            continue
        vals = sorted(X.STUDY_GRIDS[arm][k])
        rc[k] = vals[(len(vals) - 1) // 2]
    lr = min(X.STUDY_GRIDS[arm]["lr"])
    for c in full_grid(arm):
        if math.isclose(c["lr"], lr) and all(math.isclose(float(c["rule_config"][k]), float(v))
                                             for k, v in rc.items()):
            return c
    raise AssertionError("fallback configuration is not on the grid")  # pragma: no cover


# --------------------------------------------------------------------------- reading a finished run

def _jsonl(path: Path) -> list[dict]:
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


def _finite(x: Any) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def read_run(run_dir: Path, arm: str, seed: int, steps: int) -> dict[str, Any]:
    """Final ``val_bpb`` (the val record at the last step), final ``phys``
    loss, finiteness and status of one tuning run (dev/smoke, not study)."""
    rd = Path(run_dir) / "runs" / f"{arm}-s{seed}"
    st = X.read_json(rd / "harness.json")
    tdir = rd / str(st.get("train_dir") or ".")
    recs = _jsonl(tdir / "logs" / "train.jsonl")
    vals = [r for r in recs if "val_bpb" in r and "step" in r]
    losses = [r for r in recs if "losses" in r and "step" in r]
    last_step = max((int(r["step"]) for r in recs if "step" in r), default=0)
    val = vals[-1] if vals else None
    last = losses[-1] if losses else None
    finite = bool(last) and _finite(last.get("loss")) and all(_finite(v) for v in (last.get("losses") or {}).values())
    status = st.get("status", "pending")
    done = status == "trained" and last_step >= steps
    val_ok = val is not None and int(val["step"]) == last_step and _finite(val.get("val_bpb"))
    return {"status": status, "step": last_step, "val_bpb": float(val["val_bpb"]) if val_ok else None,
            "phys": float(last["losses"]["phys"]) if last and _finite((last.get("losses") or {}).get("phys")) else None,
            "finite": bool(done and finite and val_ok)}


def select(rows: Sequence[Mapping[str, Any]], arm: str) -> dict[str, Any]:
    """PREREG.md section 9 selection over ``rows`` of one arm (each with
    "index", "lr", "rule_config", "val_bpb", "phys", "finite")."""
    ok = [r for r in rows if r["finite"]]
    if not ok:
        fb = fallback_config(arm)
        return {"index": fb["index"], "lr": fb["lr"], "rule_config": fb["rule_config"],
                "reason": "no finite configuration: smallest lr, median of the others (PREREG.md section 9)"}
    best = min(r["val_bpb"] for r in ok)
    near = [r for r in ok if r["val_bpb"] - best <= TIE_BPB + 1e-12]
    if len(near) > 1:
        pick = min(near, key=lambda r: (r["phys"] if r["phys"] is not None else math.inf, r["val_bpb"], r["index"]))
        reason = f"{len(near)} configurations within {TIE_BPB} bpb of the lowest: lowest final phys loss"
    else:
        pick = near[0]
        reason = "lowest final val_bpb"
    return {"index": pick["index"], "lr": pick["lr"], "rule_config": pick["rule_config"], "reason": reason}


def summarize(root: Path, reduced: bool = False, steps: int = TUNE_STEPS, arms: Sequence[str] = ARMS,
              max_configs: int | None = None) -> dict[str, Any]:
    """Selection table of the tuning runs under ``root`` (writes
    ``tune_summary.json`` and ``tune_table.tsv`` there). Labelled dev/smoke."""
    root = Path(root)
    rows_out, selected, freeze_arms, reruns = [], {}, {}, {}
    complete = True
    for arm in arms:
        cfgs = grid(arm, reduced)[:max_configs] if max_configs else grid(arm, reduced)
        rows = []
        for c in cfgs:
            r = read_run(root / run_name(arm, c["index"]), arm, TUNE_SEED, steps)
            complete &= r["status"] in ("trained", "diverged")
            rows.append({"arm": arm, "index": c["index"], "name": run_name(arm, c["index"]), "lr": c["lr"],
                         "rule_config": c["rule_config"], **r})
        rows_out += rows
        sel = select(rows, arm)
        selected[arm] = sel
        freeze_arms[arm] = {"lr": round(sel["lr"] * X.LR_TRANSFER, 12)}
        if sel["rule_config"]:
            freeze_arms[arm]["rule_config"] = dict(sel["rule_config"])
        sel_dir = root / f"dev-tune-{arm}-selected"
        reruns[arm] = {str(s): read_run(sel_dir, arm, s, steps) for s in RERUN_SEEDS}
    out = {"label": DEV_LABEL, "grid": "reduced" if reduced else "full", "steps": steps, "seed": TUNE_SEED,
           "complete": complete, "partial": bool(max_configs), "rows": rows_out, "selected": selected,
           "reruns": reruns, "freeze_arms": freeze_arms,
           "note": "dev/smoke, not study: smoke preset, dev data, dev seeds; the study lr is 0.6 x the smoke lr"}
    X.write_json(root / "tune_summary.json", out)
    cols = ("label", "arm", "index", "lr", "rule_config", "status", "step", "val_bpb", "phys", "finite", "selected")
    lines = ["\t".join(cols)]
    for r in rows_out:
        lines.append("\t".join([DEV_LABEL, r["arm"], str(r["index"]), f"{r['lr']:g}",
                                json.dumps(r["rule_config"], sort_keys=True), str(r["status"]), str(r["step"]),
                                "" if r["val_bpb"] is None else f"{r['val_bpb']:.4f}",
                                "" if r["phys"] is None else f"{r['phys']:.4f}", str(r["finite"]),
                                str(selected[r["arm"]]["index"] == r["index"])]))
    (root / "tune_table.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


# --------------------------------------------------------------------------- running the queue

def _harness(argv: list[str], say) -> int:
    args = X.build_parser().parse_args(argv)
    args.argv = list(argv)
    rc = X.run_experiment(args, say=say)
    if rc == 0:
        prune_checkpoints(Path(args.out))
    return rc


def prune_checkpoints(run_root: Path) -> int:
    """Delete every ``step-*.pt`` below ``run_root`` (a finished tuning
    harness call, train-only, dev); ``last.pt`` stays. Returns the number of
    files deleted."""
    n = 0
    for p in sorted(Path(run_root).rglob("step-*.pt")):
        if p.is_file() and p.parent.name == "ckpt":
            p.unlink()
            n += 1
    return n


def run_queue(data: Path, root: Path, device: str = "cpu", amp: bool = False, reduced: bool = False,
              stage: str = "all", steps: int = TUNE_STEPS, config: str = "smoke", arms: Sequence[str] = ARMS,
              max_configs: int | None = None, verbose: bool = False, say=print) -> dict[str, Any]:
    """Run the tuning queue (resumable). ``stage``: "grid" (seed 900), "rerun"
    (the selected configuration on 901 and 902; needs the grid), or "all"."""
    if config not in ("smoke", "tiny"):
        raise ValueError("tuning runs the smoke preset (tiny only for tests)")
    root = Path(root)
    (root / "configs").mkdir(parents=True, exist_ok=True)
    common = ["--config", config, "--data", str(data), "--device", device, "--steps", str(int(steps)), "--train-only"]
    if amp:
        common.append("--amp")
    if not verbose:
        common.append("--quiet")
    say(f"[{DEV_LABEL}] tuning: {'reduced' if reduced else 'full'} grid, {steps} steps, config {config}, "
        f"device {device}, root {root}")
    if stage in ("grid", "all"):
        for arm in arms:
            cfgs = grid(arm, reduced)[:max_configs] if max_configs else grid(arm, reduced)
            for c in cfgs:
                name = run_name(arm, c["index"])
                cfile = root / "configs" / f"{name}.json"
                arm_cfg = {"lr": c["lr"]}
                if c["rule_config"]:
                    arm_cfg["rule_config"] = c["rule_config"]
                X.write_json(cfile, {"label": DEV_LABEL, "arms": {arm: arm_cfg}})
                say(f"[{DEV_LABEL}] {name}: lr {c['lr']:g} {c['rule_config'] or ''}")
                _harness(common + ["--out", str(root / name), "--arms", arm, "--seeds", str(TUNE_SEED),
                                   "--arm-config", str(cfile)], say)
    summary = summarize(root, reduced, steps, arms, max_configs)
    if stage in ("rerun", "all"):
        if not summary["complete"]:
            raise ValueError("the grid is not complete; run --stage grid first")
        for arm in arms:
            sel = summary["selected"][arm]
            name = f"dev-tune-{arm}-selected"
            cfile = root / "configs" / f"{name}.json"
            arm_cfg = {"lr": sel["lr"]}
            if sel["rule_config"]:
                arm_cfg["rule_config"] = sel["rule_config"]
            X.write_json(cfile, {"label": DEV_LABEL, "arms": {arm: arm_cfg}, "selected_index": sel["index"]})
            say(f"[{DEV_LABEL}] {name}: rerun of configuration {sel['index']} on seeds {list(RERUN_SEEDS)}")
            _harness(common + ["--out", str(root / name), "--arms", arm, "--seeds",
                               ",".join(str(s) for s in RERUN_SEEDS), "--arm-config", str(cfile)], say)
        summary = summarize(root, reduced, steps, arms, max_configs)
    return summary


def format_summary(s: Mapping[str, Any]) -> str:
    lines = [f"[{DEV_LABEL}] tuning summary ({s['grid']} grid, {s['steps']} steps, seed {s['seed']}"
             + (", PARTIAL dev check" if s.get("partial") else "") + ")"]
    for arm, sel in s["selected"].items():
        rr = s["reruns"].get(arm) or {}
        rv = ", ".join(f"s{k} {v['val_bpb']:.4f}" if v.get("val_bpb") is not None else f"s{k} -"
                       for k, v in rr.items())
        lines.append(f"  {arm}: configuration {sel['index']} lr {sel['lr']:g} {sel['rule_config'] or ''} "
                     f"({sel['reason']}); reruns: {rv}")
    lines.append("freeze-json arms (lr x 0.6): " + json.dumps(s["freeze_arms"], sort_keys=True))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m ucm.tune", description="S1 tuning queue (dev/smoke, not study).")
    sub = p.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("queue")
    q.add_argument("--reduced", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--data", required=True)
    r.add_argument("--root", required=True)
    r.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    r.add_argument("--amp", action="store_true")
    r.add_argument("--reduced", action="store_true")
    r.add_argument("--stage", default="all", choices=("grid", "rerun", "all"))
    r.add_argument("--steps", type=int, default=TUNE_STEPS, help="dev check only; tuning uses 3000")
    r.add_argument("--config", default="smoke", choices=("smoke", "tiny"))
    r.add_argument("--arms", default="A,B,C,D")
    r.add_argument("--max-configs", type=int, default=None, help="dev check only: first N configurations per arm")
    r.add_argument("--verbose", action="store_true")
    s = sub.add_parser("summarize")
    s.add_argument("--root", required=True)
    s.add_argument("--reduced", action="store_true")
    s.add_argument("--steps", type=int, default=TUNE_STEPS)
    s.add_argument("--arms", default="A,B,C,D")
    s.add_argument("--max-configs", type=int, default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "queue":
            for q in queue(args.reduced):
                print(f"{q['name']}\tlr {q['lr']:g}\t{json.dumps(q['rule_config'], sort_keys=True)}")
            n = {a: len(grid(a, args.reduced)) for a in ARMS}
            print(f"[{DEV_LABEL}] {sum(n.values())} grid runs {n} + {len(RERUN_SEEDS)} reruns per arm")
            return 0
        arms = X.parse_arms(args.arms)
        if args.cmd == "run":
            s = run_queue(Path(args.data), Path(args.root), args.device, args.amp, args.reduced, args.stage,
                          args.steps, args.config, arms, args.max_configs, args.verbose)
        else:
            s = summarize(Path(args.root), args.reduced, args.steps, arms, args.max_configs)
        print(format_summary(s))
        return 0
    except X.LR.HardRuleError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted; rerun the same command to resume", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
