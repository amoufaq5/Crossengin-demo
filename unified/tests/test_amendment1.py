"""PREREG.md Amendment 1: timing probe, budget plan and ledger, budget pause rule, tuning queue, RunPod script.

Everything here is synthetic or dev/smoke (tiny preset, dev seeds >= 900). The probe test runs the probe's own
loop on a stand-in "s1" preset that is monkeypatched to tiny sizes: the real s1 model never runs here.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_hybrid_and_harness import FROZEN, _fake_evaluate, _fake_trainer
from test_train import make_data_dir
from ucm import budget as BU
from ucm import experiments_s1 as X
from ucm import probe as PR
from ucm import tune as TU
from ucm.model import config as MC
from ucm.train import local_rules as LR
from ucm.train import train_bp as TB

UNIFIED = Path(__file__).resolve().parents[1]
SCRIPT = UNIFIED / "scripts" / "runpod_s1.sh"
FAKE_TOKEN = "ghp_FAKEtoken0123456789abcdefSECRET"


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


# =========================================================================== synthetic probes

def _probe(gpu: str, s1: dict, smoke: dict | None = None, ov: float = 0.05) -> dict:
    """A probe.json with s1 = {"A": s, "B": {n_inf: s}, "C": s, "D": s} (seconds per step)."""
    def block(t: dict) -> dict:
        v = {"A": {"arm": "A", "rule_config": {}, "s_per_step": t["A"], "peak_mem_mb": 1000.0},
             "C": {"arm": "C", "rule_config": dict(PR.C_RULE), "s_per_step": t["C"], "peak_mem_mb": 1100.0},
             "D": {"arm": "D", "rule_config": {}, "s_per_step": t["D"], "peak_mem_mb": 1200.0}}
        for n, s in t["B"].items():
            v[f"B@inference_iters={n}"] = {"arm": "B", "rule_config": {"inference_iters": n, "state_lr": 0.2},
                                           "s_per_step": s, "peak_mem_mb": 1500.0}
        return {"variants": v, "overhead_a_steps_per_step": ov}
    smoke = smoke or {"A": 0.01, "B": {4: 0.03, 8: 0.05, 16: 0.09}, "C": 0.02, "D": 0.012}
    read = {"presearch": "fp16", "m": 64, "on_this_device": True, "gemm_mode": "out_dtype"}   # Amendment 4
    return {"label": BU.PROBE_LABEL, "gpu_name": gpu, "torch": "x", "cuda": "12.8", "steps": 150, "warmup": 30,
            "seed": 900, "configs": {"s1": block(s1), "smoke": block(smoke)},
            "memory_read": {"s1": dict(read), "smoke": dict(read)},
            "memory_candidates": {"s1": {"amendment": 5, "m": 64}, "smoke": {"amendment": 5, "m": 64}},  # Amendment 5
            "plastic_checkpoint": {"s1": {"amendment": 6, "segment": 16},                              # Amendment 6
                                   "smoke": {"amendment": 6, "segment": 16}}}


FAST = {"A": 0.10, "B": {4: 0.3, 8: 0.5, 16: 0.9}, "C": 0.15, "D": 0.12}


def test_check_steps_validation():
    for ok in (10_000, 20_000, 37_000, 50_000, 20000.0):
        assert BU.check_steps(ok) == int(ok)
    for bad in (9_000, 20_500, 51_000, 20000.5, "20000", True, None, 0):
        with pytest.raises(ValueError):
            BU.check_steps(bad)


def test_plan_fits_at_20k_and_matches_the_formula():
    pr = _probe("NVIDIA GeForce RTX 5090", FAST)
    res = BU.plan([pr], {"RTX 5090": 0.69}, spent_usd=1.5)
    c = res["chosen"]
    assert c is not None and c["steps"] == 20_000 and not c["reduced"]
    ov = 0.05 * FAST["A"]
    sps = {"A": 0.10, "B": 0.9, "C": 0.15, "D": 0.12}                      # B at its upper bound (n_inf 16)
    train_h = sum(3 * 20_000 * (sps[a] + ov) for a in "ABCD") / 3600
    tun = c["tuning"]["usd"]
    want = 1.5 + 1.15 * (tun + 0.69 * (train_h + 12 * 1.0))
    assert math.isclose(c["at_steps"]["total_usd"], want, rel_tol=1e-9) and want <= 60
    frag = res["fragment"]
    assert frag["steps"] == 20_000 and frag["gpu"] == "NVIDIA GeForce RTX 5090" and frag["usd_per_hour"] == 0.69
    assert frag["projection"]["s_per_step"] == sps and frag["projection"]["b_inference_iters"] == 16
    assert frag["projection"]["reserve"] == 0.15 and frag["projection"]["budget_usd"] == 60
    # after tuning: B at its selected n_inf, tuning already in the spend
    res2 = BU.plan([pr], {"RTX 5090": 0.69}, spent_usd=7.0, b_inference_iters=4, tuning_done=True)
    assert res2["chosen"]["s_per_step"]["B"] == 0.3 and res2["chosen"]["tuning"]["usd"] == 0.0
    assert "RTX 5090" in BU.format_plan(res)


def test_plan_reduces_steps_equally_when_20k_does_not_fit():
    slow = {"A": 0.25, "B": {4: 1.5, 8: 3.0, 16: 6.0}, "C": 0.35, "D": 0.3}
    pr = _probe("NVIDIA A40", slow)
    res = BU.plan([pr], {"A40": 0.49}, spent_usd=2.0)
    c = res["chosen"]
    assert c is not None and c["reduced"] and 10_000 <= c["steps"] < 20_000 and c["steps"] % 1000 == 0
    args = (c["s_per_step"], c["overhead_s_per_step"], 0.49, 2.0, c["tuning"]["usd"])
    assert BU.project_total(c["steps"], *args)["total_usd"] <= 60
    assert BU.project_total(c["steps"] + 1000, *args)["total_usd"] > 60       # the largest step count that fits
    assert c["at_registered"]["total_usd"] > 60
    assert res["fragment"]["steps"] == c["steps"]


def test_plan_stops_on_an_out_of_memory_probe():
    pr = _probe("NVIDIA A40", FAST)
    pr["configs"]["s1"]["variants"]["B@inference_iters=16"] = {"arm": "B", "out_of_memory": True,
                                                              "rule_config": {"inference_iters": 16}}
    with pytest.raises(ValueError, match="K2"):
        BU.plan([pr], {"A40": 0.49})


def test_plan_refuses_when_10k_does_not_fit(tmp_path: Path, capsys):
    crawl = {"A": 1.0, "B": {4: 5.0, 8: 9.0, 16: 15.0}, "C": 1.5, "D": 1.2}
    pr = _probe("NVIDIA A40", crawl)
    res = BU.plan([pr], {"A40": 0.49})
    assert res["chosen"] is None and res["fragment"] is None and not res["candidates"][0]["fits"]
    path = tmp_path / "probe.json"
    path.write_text(json.dumps(pr))
    assert BU.main(["plan", "--probe", str(path), "--price", "A40=0.49", "--out", str(tmp_path / "plan.json")]) == 4
    assert "do not start the study" in capsys.readouterr().out
    assert json.loads((tmp_path / "plan.json").read_text())["chosen"] is None


def test_gpu_choice_takes_the_cheaper_total_not_the_cheaper_hour(tmp_path: Path, capsys):
    fast = _probe("NVIDIA GeForce RTX 5090", FAST)
    slower = {k: ({n: 2.2 * s for n, s in v.items()} if isinstance(v, dict) else 2.2 * v) for k, v in FAST.items()}
    a40 = _probe("NVIDIA A40", slower, smoke={"A": 0.022, "B": {4: 0.066, 8: 0.11, 16: 0.2}, "C": 0.044,
                                              "D": 0.026})
    res = BU.plan([fast, a40], {"RTX 5090": 0.69, "A40": 0.49})
    by = {c["gpu"]: c for c in res["candidates"]}
    assert by["NVIDIA A40"]["usd_per_hour"] < by["NVIDIA GeForce RTX 5090"]["usd_per_hour"]
    assert by["NVIDIA GeForce RTX 5090"]["at_steps"]["total_usd"] < by["NVIDIA A40"]["at_steps"]["total_usd"]
    assert res["chosen"]["gpu"] == "NVIDIA GeForce RTX 5090"
    # when the cheaper hour is also the cheaper total, it wins
    near = _probe("NVIDIA A40", {k: ({n: 1.1 * s for n, s in v.items()} if isinstance(v, dict) else 1.1 * v)
                                 for k, v in FAST.items()})
    assert BU.plan([fast, near], {"RTX 5090": 0.69, "A40": 0.49})["chosen"]["gpu"] == "NVIDIA A40"
    # a type that fits only with fewer steps loses to one that fits at 20,000
    with pytest.raises(ValueError, match="exactly one"):
        BU.plan([fast], {"RTX": 0.69, "5090": 0.7})
    with pytest.raises(ValueError, match="same GPU type"):
        BU.plan([fast, fast], {"RTX 5090": 0.69})
    for name, pr in (("a.json", fast), ("b.json", a40)):
        (tmp_path / name).write_text(json.dumps(pr))
    rc = BU.main(["plan", "--probe", str(tmp_path / "a.json"), "--probe", str(tmp_path / "b.json"),
                  "--price", "RTX 5090=0.69", "--price", "A40=0.49", "--spent-usd", "1"])
    out = capsys.readouterr().out
    assert rc == 0 and "chosen: NVIDIA GeForce RTX 5090" in out and "freeze-json fragment" in out


def test_tuning_projection_switches_to_the_reduced_grid_above_the_share():
    pr = _probe("NVIDIA A40", FAST)
    t = BU.tuning_projection(pr, 0.49)
    assert t["grid"] == "full" and t["usd"] <= 8 and t["runs"] == 32 + 8
    pricey = _probe("NVIDIA A40", FAST, smoke={"A": 0.3, "B": {4: 1.0, 8: 1.6, 16: 2.5}, "C": 0.45, "D": 0.5})
    t = BU.tuning_projection(pricey, 0.49)
    assert t["full_usd"] > 8 and t["grid"] == "reduced" and t["runs"] == 20 + 8 and t["usd"] < t["full_usd"]
    # cost of a configuration follows B's inference_iters
    ov = 0.05 * 0.3
    b_full = sum(TU.TUNE_STEPS * ({4: 1.0, 8: 1.6, 16: 2.5}[c["rule_config"]["inference_iters"]] + ov)
                 for c in TU.grid("B"))
    assert b_full / 3600 * 0.49 < t["full_usd"]


# =========================================================================== ledger and running projection

def test_ledger_spend_sessions_heartbeats_and_manual_charges(tmp_path: Path, capsys):
    led = tmp_path / "ledger.jsonl"
    BU.ledger_append(led, "start", "setup", usd_per_hour=0.6, gpu="NVIDIA A40", now=0)
    BU.ledger_append(led, "heartbeat", "setup", now=1800)
    BU.ledger_append(led, "stop", "setup", now=3600)                        # 1 h at 0.6
    BU.ledger_append(led, "start", "probe", usd_per_hour=1.2, now=10_000)
    BU.ledger_append(led, "heartbeat", "probe", now=10_600)                  # pod died: ends at the heartbeat
    BU.ledger_append(led, "add", "manual", usd=0.25, note="idle", now=11_000)
    with open(led, "a") as f:
        f.write('{"event": "start", "pha')                                    # torn last line
    sp = BU.ledger_spend(led, now=100_000)
    assert math.isclose(sp["spent_usd"], 0.6 + 1.2 * 600 / 3600 + 0.25)
    assert sp["open"] == ["probe"] and math.isclose(sp["phases"]["setup"]["hours"], 1.0)
    BU.ledger_append(led, "start", "study", usd_per_hour=0.69, now=200_000)
    BU.ledger_append(led, "heartbeat", "study", now=203_600)
    live = BU.ledger_spend(led, now=203_700)                                  # still running: counts until now
    assert math.isclose(live["phases"]["study"]["hours"], 3700 / 3600)
    stale = BU.ledger_spend(led, now=300_000)
    assert math.isclose(stale["phases"]["study"]["hours"], 1.0)
    with pytest.raises(ValueError):
        BU.ledger_append(led, "start", "x", now=1)                             # a start needs a price
    with pytest.raises(ValueError):
        BU.ledger_append(led, "start", "bad phase", usd_per_hour=1)
    assert BU.main(["ledger", "--file", str(led), "report"]) == 0
    assert "spent so far" in capsys.readouterr().out


def test_running_projection_uses_measurements_when_they_exist():
    proj = {"s_per_step": {"A": 0.1, "B": 0.5, "C": 0.2, "D": 0.1}, "overhead_s_per_step": 0.0,
            "eval_hours_per_run": 1.0, "budget_usd": 60, "reserve": 0.15}
    state = {f"{a}-s{s}": {"arm": a, "status": "pending", "evaluated": False, "step": 0}
             for s in (101, 102, 103) for a in "ABCD"}
    base = BU.running_projection(proj, 20_000, state, 1.0, 0.0)
    want = 1.15 * (3 * 20_000 * (0.1 + 0.5 + 0.2 + 0.1) + 12 * 3600) / 3600
    assert math.isclose(base["total_usd"], want) and not base["over"]
    state["A-s101"].update(status="trained", evaluated=True, step=20_000, s_per_step=0.3, eval_wall_s=1800)
    state["B-s101"].update(status="training", step=5_000, s_per_step=2.0)
    rp = BU.running_projection(proj, 20_000, state, 1.0, 10.0)
    # C and D have no measurement yet: their projection is scaled by A's measured / projected ratio (3x)
    remaining = (2 * 20_000 * 0.3 + 15_000 * 2.0 + 2 * 20_000 * 2.0 + 3 * 20_000 * 3 * (0.2 + 0.1)
                 + 11 * 1800) / 3600
    assert math.isclose(rp["total_usd"], 10.0 + 1.15 * remaining) and rp["over"] and math.isclose(rp["a_ratio"], 3)


# =========================================================================== harness: FREEZE checks and the pause rule

def test_freeze_needs_amendment_fields_and_valid_steps():
    X.check_frozen_budget(FROZEN)
    for key, bad, match in (("steps", None, "steps"), ("steps", 25_500, "multiple"), ("steps", 9_000, "steps"),
                            ("steps", 60_000, "steps"), ("gpu", "", "gpu"), ("usd_per_hour", 0, "usd_per_hour"),
                            ("projection", {"s_per_step": {"A": 1}}, "projection")):
        with pytest.raises(LR.HardRuleError, match=match):
            X.check_frozen_budget({**FROZEN, key: bad})
    # the registered budget and reserve, and an evaluation allowance: a FREEZE.md cannot switch the pause rule off
    for key, bad in (("budget_usd", 100.0), ("budget_usd", 1e9), ("budget_usd", None), ("budget_usd", True),
                     ("reserve", 0.0), ("reserve", 0.1), ("reserve", None), ("eval_hours_per_run", 0),
                     ("eval_hours_per_run", None)):
        with pytest.raises(LR.HardRuleError, match=key):
            X.check_frozen_budget({**FROZEN, "projection": {**FROZEN["projection"], key: bad}})
    X.check_frozen_budget({**FROZEN, "projection": {**FROZEN["projection"], "budget_usd": 60, "reserve": 0.15}})
    assert (BU.BUDGET_USD, BU.RESERVE) == (60.0, 0.15)
    X.check_study_gpu(FROZEN, "NVIDIA  GeForce RTX 5090", None)               # spacing and case do not matter
    with pytest.raises(LR.HardRuleError, match="FREEZE.md records"):
        X.check_study_gpu(FROZEN, "NVIDIA A40", None)
    with pytest.raises(LR.HardRuleError, match="FREEZE.md records"):
        X.check_study_gpu(FROZEN, None, None)
    with pytest.raises(LR.HardRuleError, match="started on"):
        X.check_study_gpu({}, "NVIDIA A40", "NVIDIA GeForce RTX 5090")


def _study_args(out: Path, data: Path, *extra: str):
    args = X.build_parser().parse_args(["--config", "s1", "--study", "--data", str(data), "--out", str(out),
                                        "--seeds", "101,102,103", "--device", "cuda", *extra])
    args.argv = []
    return args


def test_study_refuses_another_gpu_and_dev_budget_options(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(X, "check_request", lambda *a, **k: {"label": "study", "study": True,
                                                              "freeze_sha256": "c" * 64, "freeze": FROZEN})
    monkeypatch.setattr(X, "check_study_inputs", lambda *a, **k: None)
    monkeypatch.setattr(X, "TRAINERS", {})                                    # nothing may train
    out = tmp_path / "study"
    with pytest.raises(LR.HardRuleError, match="FREEZE.md records"):
        X.run_experiment(_study_args(out, tmp_path), say=lambda m: None)    # no GPU here (or another one)
    for extra, match in ((["--train-only"], "train-only"), (["--budget-projection", "p.json"], "budget-projection"),
                         (["--spent-usd", "3"], "spent-usd")):
        with pytest.raises(LR.HardRuleError, match=match):
            X.run_experiment(_study_args(out, tmp_path, *extra), say=lambda m: None)
    monkeypatch.setattr(X, "environment", lambda device, amp: {"gpu_name": "NVIDIA GeForce RTX 5090"})
    out.mkdir()
    X.write_json(out / "manifest.json", {"env": {"gpu_name": "NVIDIA A40"}, "config_hashes": {}})
    with pytest.raises(LR.HardRuleError, match="started on"):
        X.run_experiment(_study_args(out, tmp_path), say=lambda m: None)
    assert not (out / "runs").exists()


def _dev_argv(out: Path, data: Path, *extra: str) -> list[str]:
    return ["--config", "tiny", "--data", str(data), "--out", str(out), "--arms", "A,B", "--seeds", "900",
            "--steps", "3", "--eval-profile", "tiny", "--quiet", "--resamples", "50", "--allow-open-gates", *extra]


def _projection_file(tmp_path: Path, sps: float) -> Path:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"fragment": {"steps": 3, "usd_per_hour": 1.0, "projection": {
        "s_per_step": {a: sps for a in "ABCD"}, "overhead_s_per_step": 0.0, "eval_hours_per_run": 0.0,
        "budget_usd": 60, "reserve": 0.15}}}))
    return path


def test_budget_pause_at_a_run_boundary_and_owner_resume(data_dir: Path, tmp_path: Path, monkeypatch, capsys):
    calls: list = []
    evals: list = []
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _fake_trainer(calls, set(), {}))
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate(evals))
    out = tmp_path / "dev-budget"
    proj = _projection_file(tmp_path, sps=3600.0)                            # 2 runs x 3 steps x 1 h at 1 USD/h
    argv = _dev_argv(out, data_dir, "--budget-usd", "5", "--budget-projection", str(proj))
    assert X.main(argv) == 3 and calls == []                                  # 6.9 USD > 5: paused before A
    man = json.loads((out / "manifest.json").read_text())
    assert man["budget_pause"]["before_run"] == "A-s900" and man["budget_pause"]["over"]
    assert "PAUSED before A-s900" in capsys.readouterr().out
    assert X.main(argv) == 3 and calls == []                                  # resuming needs an owner decision
    assert X.main(argv + ["--accept-overrun"]) == 0
    assert [c[0] for c in calls] == ["A-s900", "B-s900"] and evals == ["A-s900", "B-s900"]
    assert "WARNING" in capsys.readouterr().out
    # raised budget: no pause
    calls.clear()
    out2 = tmp_path / "dev-budget2"
    assert X.main(_dev_argv(out2, data_dir, "--budget-usd", "100", "--budget-projection", str(proj))) == 0
    assert len(calls) == 2
    st = json.loads((out2 / "runs" / "A-s900" / "harness.json").read_text())
    assert st["evaluated"] and st["eval_wall_s"] >= 0


def test_budget_pause_mid_study_from_the_ledger(data_dir: Path, tmp_path: Path, monkeypatch):
    """The spend jumps while A runs (recorded in the ledger): the harness pauses before B."""
    calls: list = []
    led = tmp_path / "ledger.jsonl"
    fake = _fake_trainer(calls, set(), {})

    def trainer(plan, *a, **k):
        BU.ledger_append(led, "add", "manual", usd=59.0)
        return fake(plan, *a, **k)

    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, trainer)
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate([]))
    out = tmp_path / "dev-budget-mid"
    proj = _projection_file(tmp_path, sps=60.0)                               # 3 steps x 60 s: 0.05 USD per run
    rc = X.main(_dev_argv(out, data_dir, "--budget-usd", "59.01", "--budget-projection", str(proj), "--ledger",
                          str(led)))
    assert rc == 3 and [c[0] for c in calls] == ["A-s900"]
    man = json.loads((out / "manifest.json").read_text())
    assert man["budget_pause"]["before_run"] == "B-s900" and man["runs"]["A-s900"]["evaluated"]


def test_train_only_trains_and_writes_no_evaluation(data_dir: Path, tmp_path: Path, monkeypatch):
    calls: list = []
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _fake_trainer(calls, set(), {}))
    monkeypatch.setattr(X, "evaluate_run", lambda *a, **k: pytest.fail("evaluated with --train-only"))
    out = tmp_path / "dev-train-only"
    assert X.main(_dev_argv(out, data_dir, "--train-only")) == 0
    assert len(calls) == 2 and not (out / "results.tsv").exists() and not (out / "stats.tsv").exists()
    assert json.loads((out / "manifest.json").read_text())["statistics"]["reason"] == "--train-only"


def test_budget_history_survives_resume(data_dir: Path, tmp_path: Path, monkeypatch):
    """Every pause, every invocation's budget settings and the registered budget stay in the manifest
    (budget_events) across resumes (dev/smoke, not study: tiny preset, seed 900, stand-in trainer)."""
    calls: list = []
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _fake_trainer(calls, set(), {}))
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate([]))
    out = tmp_path / "dev-budget-hist"
    proj = _projection_file(tmp_path, sps=3600.0)
    base = _dev_argv(out, data_dir, "--budget-projection", str(proj))
    assert X.main(base + ["--budget-usd", "5"]) == 3                          # pause 1
    assert X.main(base + ["--budget-usd", "6"]) == 3                          # pause 2 (still over)
    assert X.main(base + ["--budget-usd", "100"]) == 0                        # owner raised the budget
    assert X.main(base + ["--budget-usd", "5", "--accept-overrun"]) == 0      # a later resume (nothing left)
    man = json.loads((out / "manifest.json").read_text())
    ev = man["budget_events"]
    kinds = [e["event"] for e in ev]
    assert kinds == ["registered", "invocation", "pause", "invocation", "pause", "invocation", "invocation"]
    assert ev[0]["budget_usd"] == 60 and ev[0]["reserve"] == 0.15             # the original (registered) budget
    assert [e["budget_usd"] for e in ev if e["event"] == "invocation"] == [5, 6, 100, 5]
    assert [e["accept_overrun"] for e in ev if e["event"] == "invocation"] == [False, False, False, True]
    pauses = [e for e in ev if e["event"] == "pause"]
    assert [p["before_run"] for p in pauses] == ["A-s900", "A-s900"] and [p["budget_usd"] for p in pauses] == [5, 6]
    assert all(p["over"] and p["total_usd"] > p["budget_usd"] for p in pauses)
    assert man["budget_pause"]["budget_usd"] == 6                              # the last pause is kept too
    assert man["budget_rule"]["budget_usd"] == 5 and man["budget_rule"]["accept_overrun"]
    assert len(man["invocations"]) == 4 and man["k1"] is None


# =========================================================================== contingency K1 (automatic)

def test_k1_decision_time_money_and_the_10k_floor():
    proj = {"s_per_step": {"A": 1.0, "B": 2.0, "C": 1.5, "D": 1.2}, "overhead_s_per_step": 0.0,
            "eval_hours_per_run": 1.0, "budget_usd": 60, "reserve": 0.15}
    state = {f"{a}-s{s}": {"arm": a, "seed": s, "status": "pending", "evaluated": False, "step": 0}
             for s in (101, 102, 103) for a in "ABCD"}
    state["A-s101"].update(status="training", step=1500)
    # neither fires: fast enough, cheap
    d = BU.k1_decision(20_000, 1.0, proj, state, 0.01, 1.0)
    assert not d["triggered"] and d["recommended_steps"] is None and not d["owner_decides"]
    assert "Not triggered" in BU.format_k1(d)
    # time fires (20,000 x 15 s = 83 h > 72 h): floor(48 h / 15 s / 1000) * 1000 = 11,000
    d = BU.k1_decision(20_000, 15.0, proj, state, 0.0001, 0.0, budget_usd=1e6)
    assert d["time"]["triggered"] and not d["money"]["triggered"] and d["time"]["steps"] == 11_000
    assert d["triggered"] and d["recommended_steps"] == 11_000 and not d["owner_decides"]
    assert "become 11000" in BU.format_k1(d)
    # time fires below the floor (20 s: 8,000 < 10,000): the owner decides
    d = BU.k1_decision(20_000, 20.0, proj, state, 0.0001, 0.0, budget_usd=1e6)
    assert d["time"]["steps"] is None and d["owner_decides"] and d["recommended_steps"] is None
    assert "owner" in BU.format_k1(d)
    # money fires (A 2x slower than projected, others scaled): steps by the A1.4 rule, all arms equal
    sps_a, rate, spent = 2.0, 0.3, 5.0
    d = BU.k1_decision(20_000, sps_a, proj, state, rate, spent)
    assert d["money"]["triggered"] and not d["time"]["triggered"]
    fit = BU.fit_steps({a: v * 2.0 for a, v in proj["s_per_step"].items()}, 0.0, rate, spent, 0.0)
    assert d["money"]["steps"] == fit["steps"] and 10_000 <= d["recommended_steps"] < 20_000
    assert d["recommended_steps"] == fit["steps"]
    # money fires and 10,000 do not fit: the owner decides
    d = BU.k1_decision(20_000, 6.0, proj, state, 0.3, 5.0)
    assert d["money"]["triggered"] and d["money"]["steps"] is None and d["owner_decides"]
    # both fire: the smaller step count
    d = BU.k1_decision(20_000, 14.0, {**proj, "s_per_step": {a: 7.0 for a in "ABCD"}}, state, 0.1, 0.0)
    assert d["time"]["triggered"] and d["money"]["triggered"]
    assert (d["time"]["steps"], d["money"]["steps"]) == (12_000, 10_000) and d["recommended_steps"] == 10_000
    with pytest.raises(ValueError):
        BU.k1_decision(20_000, 0.0, proj, state, 0.3, 5.0)


def test_log_progress_window(tmp_path: Path):
    log = tmp_path / "train.jsonl"
    recs, t = [], 0.0
    for step in range(50, 3001, 50):                     # 1 s/step up to 500, 2 s/step to 1,500, 9 s/step after
        t += 50 * (1.0 if step <= 500 else 2.0 if step <= 1500 else 9.0)
        recs.append({"step": step, "elapsed_s": t})
    recs.insert(3, {"step": 200, "val_bpb": 3.0})                              # a validation record has no time
    log.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    last, med = BU.log_progress(log, 500, 1500)
    assert last == 3000 and med == pytest.approx(2.0)                          # steps 500 to 1,500 only
    assert BU.log_progress(log, 101)[1] == pytest.approx(9.0)                  # without the window: the later rate


def _signal_trainer(calls: list, per_step_s: float, max_steps: int = 3000):
    """A stand-in trainer that honours SIGINT like the real ones (dev/smoke, not study): it writes one log record per
    step with a synthetic elapsed_s (per_step_s seconds per step) until interrupted, then stops with status
    "interrupted" at a step boundary."""
    import signal
    import time as _time

    def trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        calls.append(plan.name)
        d = Path(out)
        (d / "logs").mkdir(parents=True, exist_ok=True)
        (d / "ckpt").mkdir(parents=True, exist_ok=True)
        flag = {"stop": False}
        old = signal.signal(signal.SIGINT, lambda *a: flag.__setitem__("stop", True))
        step = 0
        try:
            with open(d / "logs" / "train.jsonl", "a") as f:
                while step < max_steps and not flag["stop"]:
                    step += 1
                    f.write(json.dumps({"step": step, "elapsed_s": step * per_step_s}) + "\n")
                    f.flush()
                    _time.sleep(0.005)
        finally:
            signal.signal(signal.SIGINT, old)
        status = "interrupted" if flag["stop"] else "completed"
        (d / "ckpt" / "last.pt").write_bytes(b"w")
        (d / "manifest.json").write_text(json.dumps({"status": status, "final": {"step": step}}))
        return {"status": status, "out": str(d)}
    return trainer


def test_k1_stop_hook_stops_a_on_the_first_seed_and_exits_4(data_dir: Path, tmp_path: Path, monkeypatch, capsys):
    """The automatic K1 check (dev/smoke, not study: tiny preset, seed 900, a stand-in trainer, K1 at step 30
    instead of 1,500 through the development option --k1-step)."""
    calls: list = []
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _signal_trainer(calls, per_step_s=15.0))
    monkeypatch.setattr(X, "evaluate_run", lambda *a, **k: pytest.fail("nothing is evaluated after K1"))
    monkeypatch.setattr(X, "K1_POLL_S", 0.02)
    out = tmp_path / "dev-k1"
    proj = tmp_path / "plan.json"
    proj.write_text(json.dumps({"fragment": {"usd_per_hour": 0.0001, "projection": {
        "s_per_step": {a: 15.0 for a in "ABCD"}, "overhead_s_per_step": 0.0, "eval_hours_per_run": 0.0,
        "budget_usd": 60, "reserve": 0.15}}}))
    argv = _dev_argv(out, data_dir, "--budget-usd", "1000", "--budget-projection", str(proj), "--k1-step", "30")
    argv[argv.index("--steps") + 1] = "20000"                                   # 20,000 x 15 s = 83 h > 72 h
    assert X.main(argv) == 4
    assert calls == ["A-s900"]                                                  # B never started
    man = json.loads((out / "manifest.json").read_text())
    k1 = man["k1"]
    assert k1["triggered"] and k1["time"]["triggered"] and not k1["money"]["triggered"]
    assert k1["recommended_steps"] == 11_000 and k1["run"] == "A-s900" and k1["check_step"] == 30
    assert 30 <= k1["stopped_at_step"] < 3000 and k1["s_per_step_a"] == pytest.approx(15.0)
    assert [e["event"] for e in man["budget_events"]] == ["registered", "invocation", "k1"]
    st = json.loads((out / "runs" / "A-s900" / "harness.json").read_text())
    assert st["status"] == "k1_stopped" and (out / "runs" / "A-s900" / "ckpt" / "last.pt").exists()
    printed = capsys.readouterr().out
    assert "K1 check at step 30 of A-s900" in printed and "exit code 4" in printed and "11000" in printed
    # rerunning the same command trains nothing and stops again with the same message
    assert X.main(argv) == 4 and calls == ["A-s900"]
    # the study refuses the development option
    with pytest.raises(LR.HardRuleError, match="k1-step"):
        monkeypatch.setattr(X, "check_request", lambda *a, **k: {"label": "study", "study": True,
                                                                  "freeze_sha256": "c" * 64, "freeze": FROZEN})
        X.run_experiment(_study_args(tmp_path / "study", tmp_path, "--k1-step", "30"), say=lambda m: None)


def test_k1_not_triggered_is_recorded_and_the_run_continues(data_dir: Path, tmp_path: Path, monkeypatch):
    calls: list = []
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _signal_trainer(calls, per_step_s=0.01, max_steps=60))
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate([]))
    monkeypatch.setattr(X, "K1_POLL_S", 0.02)
    out = tmp_path / "dev-k1-ok"
    proj = _projection_file(tmp_path, sps=0.01)
    argv = _dev_argv(out, data_dir, "--budget-usd", "60", "--budget-projection", str(proj), "--k1-step", "30")
    argv[argv.index("--steps") + 1] = "60"
    assert X.main(argv) == 0 and calls == ["A-s900", "B-s900"]
    man = json.loads((out / "manifest.json").read_text())
    assert man["k1"] is not None and not man["k1"]["triggered"] and man["k1"]["stopped_at_step"] is None
    assert [e["event"] for e in man["budget_events"]].count("k1") == 1


# =========================================================================== timing probe

def test_probe_refusals_write_nothing(tmp_path: Path, data_dir: Path, capsys):
    ok = tmp_path / "dev-probe-x"
    PR.check_probe_request(["s1"], 900, ok)
    for kw, match in ((dict(study=True), "--study"), (dict(seed=101), "study seed"), (dict(seed=899), "below"),
                      (dict(out_dir=tmp_path / "probe-x"), "dev-probe-"),
                      (dict(out_dir=tmp_path / "dev-x"), "dev-probe-")):
        args = {"configs": ["s1"], "seed": 900, "out_dir": ok, **kw}
        with pytest.raises(LR.HardRuleError, match=match):
            PR.check_probe_request(**args)
    with pytest.raises(ValueError):
        PR.check_probe_request(["s2"], 900, ok)
    with pytest.raises(ValueError):
        PR.check_probe_request(["s1"], 900, ok, steps=10, warmup=10)
    # the s1 probe runs exactly the registered 150 steps with 30 warm-up steps (Amendment 1, A1.2)
    for steps, warmup in ((50_000, 0), (151, 30), (150, 0), (149, 30), (300, 30)):
        with pytest.raises(LR.HardRuleError, match="exactly 150"):
            PR.check_probe_request(["s1", "smoke"], 900, ok, steps=steps, warmup=warmup)
    PR.check_probe_request(["s1", "smoke"], 900, ok, steps=150, warmup=30)
    PR.check_probe_request(["smoke"], 900, ok, steps=40, warmup=5)       # dev presets: any step count
    # the probe draws its batches from the dev data only (small: true)
    study_like = tmp_path / "study-like"
    shutil.copytree(data_dir, study_like)
    man = json.loads((study_like / "manifest.json").read_text())
    (study_like / "manifest.json").write_text(json.dumps({**man, "small": False}))
    with pytest.raises(LR.HardRuleError, match="dev data"):
        PR.run_probe(study_like, ok, device="cpu", amp=False, configs=("s1",))
    assert not ok.exists()
    base = ["--config", "s1", "--data", str(data_dir), "--device", "cpu", "--timing-probe"]
    for extra in (["--out", str(ok), "--seeds", "101"], ["--out", str(ok), "--seeds", "900", "--study"],
                  ["--out", str(tmp_path / "runs-probe"), "--seeds", "900"], ["--out", str(ok), "--seeds", "899"]):
        assert X.main(base + extra) == 2
    assert X.main(base + ["--out", str(ok), "--seeds", "900,901"]) == 2      # one dev seed
    assert X.main(base + ["--out", str(ok), "--seeds", "900", "--probe-steps", "50000", "--probe-warmup", "0"]) == 2
    assert X.main(["--config", "s1", "--data", str(study_like), "--device", "cpu", "--timing-probe", "--out", str(ok),
                   "--seeds", "900"]) == 2
    assert "refused" in capsys.readouterr().err
    assert not ok.exists() and not (tmp_path / "runs-probe").exists()
    # every other path keeps its HARD RULE refusal of s1 without --study
    assert X.main(["--config", "s1", "--data", str(data_dir), "--out", str(tmp_path / "dev-s1"), "--seeds",
                   "900"]) == 2
    assert not (tmp_path / "dev-s1").exists()


def test_timing_probe_through_the_harness_cli_times_s1_and_smoke(tmp_path: Path, data_dir: Path, monkeypatch):
    seen = {}

    def fake(data, out, device, amp, configs, arms, seed, steps, warmup, study=False, say=print, study_data=None):
        seen.update(data=Path(data), configs=tuple(configs), arms=list(arms), seed=seed, steps=steps, warmup=warmup,
                    study=study, study_data=study_data)
        return {}

    monkeypatch.setattr(PR, "run_probe", fake)
    rc = X.main(["--timing-probe", "--config", "s1", "--data", str(data_dir), "--out",
                 str(tmp_path / "dev-probe-g"), "--seeds", "900", "--device", "cpu",
                 "--probe-study-data", str(tmp_path / "s1-data")])
    assert rc == 0 and seen == {"data": data_dir, "configs": ("s1", "smoke"), "arms": list(X.ARMS), "seed": 900,
                                "steps": 150, "warmup": 30, "study": False, "study_data": tmp_path / "s1-data"}


def _stand_in_s1(monkeypatch) -> None:
    """Make the "s1" presets tiny for this test only (the real s1 model never runs here)."""
    monkeypatch.setitem(MC.PRESETS, "s1", {**MC.PRESETS["tiny"], "name": "s1"})
    monkeypatch.setitem(TB.TRAIN_PRESETS, "s1", dict(
        TB.TRAIN_PRESETS["tiny"], text_batch=2, text_seq_patches=6, phys_batch=2, phys_seq_len=4,
        phys_episode_steps=8, phys_train_episodes=3, align_batch=3, align_max_bytes=48, log_every=2,
        val_every=1000, val_bytes=1_000_000))


def test_probe_times_the_real_step_of_each_arm_and_writes_no_loss(tmp_path: Path, data_dir: Path, monkeypatch,
                                                                    capsys):
    _stand_in_s1(monkeypatch)
    # the registered 150 / 30 steps shrink with the tiny stand-in preset (test only)
    monkeypatch.setattr(PR, "DEFAULT_STEPS", 4)
    monkeypatch.setattr(PR, "DEFAULT_WARMUP", 1)
    real = X._step_fn
    calls: list[tuple] = []

    def spy(rule):
        fn = real(rule)

        def step(ctx, batch, carry, with_diag):
            res = fn(ctx, batch, carry, with_diag)
            cfg = ctx.model.cfg
            calls.append((rule, dict(ctx.rule_config), cfg.plastic_eta, cfg.plastic_learnable,
                          cfg.plastic_grad_through_F, ctx.tcfg.name, len(ctx.bank) if ctx.bank is not None else 0))
            return res
        return step

    monkeypatch.setattr(X, "_step_fn", spy)
    # the study data: only the training-fact count in its manifest (metadata) is read
    study = tmp_path / "s1-data"
    study.mkdir()
    (study / "manifest.json").write_text(json.dumps({"small": False, "steps": {"evalsets": {"facts_train": 40}}}))
    out = tmp_path / "dev-probe-cpu"
    res = PR.run_probe(data_dir, out, device="cpu", amp=False, configs=("s1",), steps=4, warmup=1, study_data=study)
    v = res["configs"]["s1"]["variants"]
    assert set(v) == {"A", "B@inference_iters=4", "B@inference_iters=8", "B@inference_iters=16", "C", "D"}
    from ucm.reason import make_codebooks
    from ucm.train.data import read_train_facts
    mc = MC.ModelConfig.preset("s1")                                          # the tiny stand-in
    dev_bank = len(TB.build_training_bank(data_dir, make_codebooks(mc.hv_dim, seed=mc.hv_seed, kind=mc.hv_kind)))
    want_bank = PR.bank_target(dev_bank, len(read_train_facts(data_dir)), 40)
    assert want_bank > dev_bank
    for key, rec in v.items():
        assert rec["steps_measured"] == 3 and rec["s_per_step"] > 0 and rec["peak_mem_mb"] is None
        assert set(rec) == {"arm", "rule_config", "s_per_step", "s_per_step_mean", "peak_mem_mb", "steps_measured",
                            "params", "bank_entries",
                            # contingency K2 (Amendment 2): the micro-batch count that fit and every attempt
                            "micro_batches", "out_of_memory", "headroom_exceeded", "tried", "peak_reserved_mb",
                            # Amendment 3: the bank's device bytes, int8 storage, peak host RAM
                            "bank_device_mb", "bank_compact", "host_peak_rss_mb"}
        assert rec["bank_compact"] is True and rec["bank_device_mb"] > 0 and rec["host_peak_rss_mb"] > 0
        assert rec["micro_batches"] == 1 and rec["out_of_memory"] is False and rec["headroom_exceeded"] is False
        assert all(set(t) <= {"micro_batches", "out_of_memory", "s_per_step", "peak_mem_mb", "peak_reserved_mb",
                              "within_headroom"} for t in rec["tried"])
        assert rec["bank_entries"] == want_bank                              # padded to the study bank size
    assert res["label"] == PR.PROBE_LABEL and res["seed"] == 900 and res["gpu_name"] is None
    assert res["memory_bank"]["study_facts_train"] == 40 and "manifest" in res["memory_bank"]["source"]
    assert res["data"].startswith("dev") and res["configs"]["s1"]["overhead_a_steps_per_step"] > 0.01
    # the measured step is each arm's real training step, 4 times per variant, on the (stand-in) s1 config, with
    # the padded bank
    by = {}
    for c in calls:
        by.setdefault((c[0], c[1].get("inference_iters")), []).append(c)
    assert {k: len(x) for k, x in by.items()} == {("bp", None): 4, ("pc", 4): 4, ("pc", 8): 4, ("pc", 16): 4,
                                                  ("ff", None): 4, ("hybrid", None): 4}
    assert all(c[5] == "s1" and c[6] == want_bank for c in calls)
    assert X.STEP_FNS["hybrid"] == X.STEP_FNS["bp"]                          # D runs A's backprop step
    d_calls = [c for c in calls if c[0] == "hybrid"]
    a_calls = [c for c in calls if c[0] == "bp"]
    assert len(d_calls) == 4 and all(c[2] == 0.05 and c[4] for c in d_calls)  # D: plastic update, grad through F
    assert len(a_calls) == 4 and all(c[2] == 0.0 and not c[3] for c in a_calls)
    assert all(c[1]["step_control"] == "backtrack" for c in calls if c[0] == "pc")

    # No loss by construction (deterministic structure checks, no value matching): the probe directory holds only
    # probe.json (and the physics episode cache); probe.json has exactly the timing/memory/version fields; every
    # printed line is one of the probe's fixed lines, whose only numbers are step counts, fact counts, seconds
    # per step and megabytes.
    printed = capsys.readouterr().out
    files = [p for p in out.rglob("*") if p.is_file()]
    assert {p.name for p in files if p.suffix != ".npz"} == {"probe.json"}
    assert not any(p.name in ("train.jsonl", "manifest.json", "last.pt") for p in files)
    pj = json.loads((out / "probe.json").read_text())
    assert set(pj) == {"label", "seed", "steps", "warmup", "device", "amp", "gpu_name", "gpu_capability", "torch",
                       "cuda", "python", "data_manifest_sha256", "data", "memory_bank", "created_utc", "configs",
                       "measures", "total_mem_mb", "headroom", "host_peak_rss_mb", "memory_read",
                       "memory_candidates", "plastic_checkpoint"}
    assert set(pj["memory_read"]) == {"s1"}                                 # Amendment 4: the read mode it timed
    assert set(pj["memory_read"]["s1"]) == {"presearch", "m", "on_this_device", "gemm_mode"}
    assert pj["memory_read"]["s1"]["on_this_device"] is False and pj["memory_read"]["s1"]["gemm_mode"] is None  # CPU
    assert pj["memory_candidates"] == {"s1": {"amendment": 5, "m": 64}}     # Amendment 5: B reuses candidates
    assert pj["plastic_checkpoint"] == {"s1": {"amendment": 6, "segment": 16}}  # Amendment 6: D recomputes F
    assert set(pj["memory_bank"]) == {"study_facts_train", "source", "padding", "storage"}
    assert set(pj["configs"]) == {"s1"} and set(pj["configs"]["s1"]) == {"variants", "overhead_a_steps_per_step",
                                                                          "train"}
    assert set(pj["configs"]["s1"]["train"]) == {"text_batch", "text_seq_patches", "phys_batch", "phys_seq_len",
                                                 "align_batch", "val_every", "val_bytes", "log_every", "amp"}
    for rec in pj["configs"]["s1"]["variants"].values():
        assert set(rec) == {"arm", "rule_config", "s_per_step", "s_per_step_mean", "peak_mem_mb", "steps_measured",
                            "params", "bank_entries", "micro_batches", "out_of_memory", "headroom_exceeded", "tried",
                            "peak_reserved_mb", "bank_device_mb", "bank_compact", "host_peak_rss_mb"}
        assert set(rec["rule_config"]) <= {"inference_iters", "state_lr", "step_control", "theta", "rho"}
    lab = re.escape("[" + PR.PROBE_LABEL + "]")
    var = r"s1 (A|B@inference_iters=(4|8|16)|C|D)"
    allowed = [rf"{lab} dev data; memory bank padded to \d+ study facts \((study data manifest \(manifest\.json: "
               rf"steps\.evalsets\.facts_train\)|registered constant STUDY_FACTS_FALLBACK)\)",
               rf"{lab} {var}: \d+ steps \(\d+ warm-up\)",
               rf"{lab} {var}: \d+\.\d{{4}} s/step(, peak \d+ MB)?(, bank \d+ MB on (cpu|cuda))?"
               rf"(, peak host RAM \d+ MB)?",
               rf"{lab} {var}: step \d+/\d+, \d+ s elapsed, \d+\.\d{{2}} s/step so far( \(warm-up\))?",  # A4 progress
               rf"{lab} memory read: s1 exact fp32 scoring \(pre-search (off|fp16), M=\d+, on cpu\) \(PREREG\.md "
               rf"Amendment 4\)",
               rf"{lab} arm B's training-time reads reuse memory candidates: s1 M=64 \(PREREG\.md Amendment 5\)",
               rf"{lab} arm D's backward recomputes the plastic loop in segments of 16 steps \(PREREG\.md "
               rf"Amendment 6\)",
               rf"{lab} peak host RAM of the probe: \d+ MB",
               rf"{lab} written {re.escape(str(out / 'probe.json'))}"]
    lines = [ln for ln in printed.splitlines() if ln.strip()]
    assert lines and all(any(re.fullmatch(a, ln) for a in allowed) for ln in lines), lines


# =========================================================================== tuning queue

def test_tuning_grids_and_the_fixed_reduction_rule():
    full = {a: TU.grid(a) for a in X.ARMS}
    red = {a: TU.grid(a, reduced=True) for a in X.ARMS}
    assert {a: len(g) for a, g in full.items()} == {"A": 4, "B": 12, "C": 12, "D": 4}
    assert {a: len(g) for a, g in red.items()} == {"A": 4, "B": 6, "C": 6, "D": 4}
    for a in X.ARMS:
        assert all(c in full[a] for c in red[a])                              # a subset, same indices
        for k, values in X.STUDY_GRIDS[a].items():                            # every value of every key is kept
            got = {c["lr"] if k == "lr" else c["rule_config"][k] for c in red[a]}
            assert got == set(values), (a, k)
    pairs = sorted((c["lr"], c["rule_config"]["inference_iters"]) for c in red["B"])
    assert pairs == sorted((lr, n) for lr in (3e-4, 1e-3) for n in (4, 8, 16))  # each lr with each n_inf once
    assert [c["index"] for c in red["B"]] == [1, 4, 5, 8, 9, 12]
    assert TU.fallback_config("B")["lr"] == 3e-4 and TU.fallback_config("B")["rule_config"] == {
        "inference_iters": 8, "state_lr": 0.05}
    assert TU.fallback_config("C")["rule_config"] == {"theta": 1.0, "rho": 0.25}
    assert TU.fallback_config("A") == full["A"][0]


def test_selection_rule():
    def row(i, bpb, phys=1.0, finite=True):
        return {"index": i, "lr": 1e-3, "rule_config": {}, "val_bpb": bpb, "phys": phys, "finite": finite}
    assert TU.select([row(1, 4.0), row(2, 3.5), row(3, 3.0, finite=False)], "A")["index"] == 2
    assert TU.select([row(1, 3.505, phys=0.5), row(2, 3.5, phys=0.9), row(3, 3.6, phys=0.1)], "A")["index"] == 1
    fb = TU.select([row(1, None, finite=False)], "B")
    assert fb["index"] == TU.fallback_config("B")["index"] and "no finite" in fb["reason"]


def _tune_trainer(calls: list):
    """A stand-in trainer that writes a smoke-like train.jsonl (dev/smoke, not study): val_bpb depends on lr."""
    def trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        calls.append((plan.name, plan.tcfg.lr, dict(plan.rule_config), plan.seed))
        d = Path(out)
        (d / "ckpt").mkdir(parents=True, exist_ok=True)
        (d / "logs").mkdir(parents=True, exist_ok=True)
        steps = plan.tcfg.steps
        bpb = 3.0 + abs(math.log10(plan.tcfg.lr) + 3.0) + 0.001 * plan.rule_config.get("inference_iters", 0)
        loss = float("nan") if plan.tcfg.lr == 2e-3 else 2.0
        recs = [{"header": True, "label": X.DEV_LABEL},
                {"step": steps, "loss": loss, "losses": {"phys": 0.5, "byte_ce": 2.0}, "elapsed_s": 1.0},
                {"step": steps, "val_bpb": bpb, "val_bytes": 100}]
        (d / "logs" / "train.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")
        (d / "ckpt" / "last.pt").write_bytes(b"x")
        for n in range(1, steps + 1):                                         # every checkpoint, as dev runs keep
            (d / "ckpt" / f"step-{n:07d}.pt").write_bytes(b"x")
        (d / "config.json").write_text(json.dumps(plan.config_dict()))
        (d / "manifest.json").write_text(json.dumps({"status": "completed", "final": {"step": steps},
                                                     "data": {"manifest_sha256": "f" * 64}}))
        return {"status": "completed", "out": str(d)}
    return trainer


def test_tune_queue_runs_selects_and_reruns(tmp_path: Path, data_dir: Path, monkeypatch, capsys):
    calls: list = []
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _tune_trainer(calls))
    monkeypatch.setattr(X, "evaluate_run", lambda *a, **k: pytest.fail("tuning evaluates nothing"))
    root = tmp_path / "tune"
    s = TU.run_queue(data_dir, root, config="tiny", steps=5, arms=["A", "B"], reduced=True, say=lambda m: None)
    grid_calls = [c for c in calls if c[3] == 900]
    assert len(grid_calls) == 4 + 6 and s["complete"] and s["grid"] == "reduced"
    assert s["selected"]["A"]["lr"] == 1e-3                                  # 2e-3 is non-finite, 1e-3 best
    assert s["selected"]["B"]["lr"] == 1e-3 and s["selected"]["B"]["rule_config"]["inference_iters"] == 4
    assert s["freeze_arms"]["A"] == {"lr": 6e-4}
    assert s["freeze_arms"]["B"]["lr"] == pytest.approx(6e-4)
    X.check_frozen_arms({**FROZEN["arms"], "A": s["freeze_arms"]["A"], "B": s["freeze_arms"]["B"]})
    reruns = [c for c in calls if c[3] in (901, 902)]
    assert sorted((c[0], c[1]) for c in reruns) == [("A-s901", 1e-3), ("A-s902", 1e-3), ("B-s901", 1e-3),
                                                    ("B-s902", 1e-3)]
    assert all(v["val_bpb"] is not None for v in s["reruns"]["A"].values())
    summary = json.loads((root / "tune_summary.json").read_text())
    assert summary["label"] == X.DEV_LABEL
    # disk: a finished tuning run keeps only last.pt (Amendment 1; selection reads the logs only)
    assert not list(root.rglob("step-*.pt"))
    lasts = list(root.rglob("last.pt"))
    assert len(lasts) == 4 + 6 + 2 * 2 and all(p.parent.name == "ckpt" for p in lasts)
    assert all(line.startswith(X.DEV_LABEL) for line in (root / "tune_table.tsv").read_text().splitlines()[1:])
    # resumable: a second call trains nothing new
    n = len(calls)
    TU.run_queue(data_dir, root, config="tiny", steps=5, arms=["A", "B"], reduced=True, say=lambda m: None)
    assert len(calls) == n
    assert TU.main(["summarize", "--root", str(root), "--reduced", "--steps", "5", "--arms", "A,B"]) == 0
    assert "freeze-json arms" in capsys.readouterr().out
    # the HARD RULE holds for tuning too
    with pytest.raises(ValueError):
        TU.run_queue(data_dir, root, config="s1")


# =========================================================================== RunPod script

def _bash(args: list[str], env: dict, cwd: Path | None = None, inp: str | None = None):
    full = {**os.environ, **env}
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_ASKPASS"):
        full.pop(k, None)
    return subprocess.run(["bash", *args], capture_output=True, text=True, env=full, cwd=cwd, input=inp,
                          timeout=300)


needs_tools = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None,
                                 reason="bash and git are needed")


@needs_tools
def test_scripts_parse_and_dry_run_prints_every_phase(tmp_path: Path):
    for s in (SCRIPT, UNIFIED / "scripts" / "run_s1_gpu.sh"):
        assert _bash(["-n", str(s)], {}).returncode == 0
    ws = tmp_path / "ws"
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_CUDA_TAG": ""}
    common = ["--dry-run", "--ref", "main", "--usd-per-hour", "0.69", "--price", "RTX 5090=0.69", "--price",
              "A40=0.49"]
    for phase in ("setup", "probe", "push-probe", "plan", "tune", "push-tune", "study", "push-results", "status"):
        r = _bash([str(SCRIPT), phase, *common], env)
        assert r.returncode == 0, (phase, r.stderr)
        assert FAKE_TOKEN not in r.stdout + r.stderr
        if phase in ("setup", "probe", "tune", "study"):
            assert "ledger" in r.stdout and "start --phase" in r.stdout and "stop --phase" in r.stdout, phase
    # setup: no credential for the clone (public repository), one cu128 venv, the disk check, both data sets
    r = _bash([str(SCRIPT), "setup", *common], env)
    assert "git clone --quiet https://github.com/" in r.stdout and "credential" not in r.stdout
    assert "venv-cu128" in r.stdout and "UCM_CUDA_TAG=cu128" in r.stdout and "cu126" not in r.stdout
    assert "40 GB" in r.stdout and "data_cache/dev" in r.stdout
    # study: the owner options, the ledger, and the push after each run when a token is set
    r = _bash([str(SCRIPT), "study", "--dry-run", "--usd-per-hour", "0.69", "--budget-usd", "70",
               "--accept-overrun"], env)
    assert "--study" in r.stdout and "--budget-usd 70" in r.stdout and "--accept-overrun" in r.stdout
    assert "--ledger" in r.stdout and "venv-cu128" in r.stdout and "--after-run-cmd" in r.stdout
    assert "push-results" in r.stdout
    r = _bash([str(SCRIPT), "study", "--dry-run", "--usd-per-hour", "0.69"], {**env, "GITHUB_TOKEN": ""})
    assert r.returncode == 0 and "--after-run-cmd" not in r.stdout and "not pushed" in r.stdout
    # probe: the dev data, only the manifest of the study data, a plan of this pod's probe only
    r = _bash([str(SCRIPT), "probe", "--dry-run", "--usd-per-hour", "0.69"], env)
    assert "--timing-probe --config s1" in r.stdout and "--seeds 900" in r.stdout
    assert "--data " + str(ws / "s1" / "data_cache" / "dev") in r.stdout
    assert "--probe-study-data " + str(ws / "s1" / "data_cache" / "s1") in r.stdout
    plan_lines = [ln for ln in r.stdout.splitlines() if "ucm.budget plan" in ln]
    assert len(plan_lines) == 1 and plan_lines[0].count("--probe ") == 1 and "plan-dry-run-gpu.json" in plan_lines[0]
    assert "s1-probes-study1" in r.stdout                                      # pushed when a token is set
    # plan combines the types and needs one price per type
    r = _bash([str(SCRIPT), "plan", "--dry-run"], env)
    assert r.returncode == 2 and "--price" in r.stderr
    # status forwards a raised budget to the report
    r = _bash([str(SCRIPT), "status", "--dry-run", "--budget-usd", "70"], env)
    assert r.returncode == 0 and "report" in r.stdout and "--budget 70" in r.stdout
    assert not ws.exists()                                                    # a dry run creates nothing
    r = _bash([str(SCRIPT), "study", "--dry-run"], {**env, "UCM_USD_PER_HOUR": ""})
    assert r.returncode == 2 and "--usd-per-hour" in r.stderr
    assert _bash([str(SCRIPT), "nonsense"], env).returncode == 2
    assert "push-probe" in _bash([str(SCRIPT), "--help"], env).stdout


def _home_with_store(tmp_path: Path, bare: Path | None = None) -> Path:
    """A temp HOME whose git configuration has inherited credential helpers that store credentials in plain text
    (as some images do), and, with ``bare``, maps the test's https://github.com URL to a local bare repository."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg = "[credential]\n\thelper = store\n[credential \"https://github.com\"]\n\thelper = store\n"
    if bare is not None:
        cfg += f"[url \"file://{bare}\"]\n\tinsteadOf = {GH_URL}\n"
    (home / ".gitconfig").write_text(cfg)
    return home


GH_URL = "https://github.com/test-owner/test-repo.git"


@needs_tools
def test_credential_helper_answers_only_https_github_and_never_stores_the_token(tmp_path: Path):
    home = _home_with_store(tmp_path)
    env = {"GITHUB_TOKEN": FAKE_TOKEN, "HOME": str(home)}
    # control: the inherited "store" helper is active in this HOME
    r = _bash(["-c", "printf 'protocol=https\\nhost=example.org\\nusername=u\\npassword=dummypw\\n\\n' | "
                     "git credential approve"], env)
    assert r.returncode == 0 and "dummypw" in (home / ".git-credentials").read_text()
    (home / ".git-credentials").unlink()
    # the token for https://github.com, and git's approve step after it, with the inherited helpers reset
    cmd = (f"source {SCRIPT}; out=$(printf 'protocol=https\\nhost=github.com\\n\\n' | gitauth credential fill); "
           f"printf '%s\\n' \"$out\"; printf '%s\\n\\n' \"$out\" | gitauth credential approve; "
           f"printf 'HELPER %s\\n' \"$CRED_HELPER\"")
    r = _bash(["-c", cmd], env)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert "username=x-access-token" in lines and f"password={FAKE_TOKEN}" in lines
    helper = [ln for ln in lines if ln.startswith("HELPER ")][0]
    assert FAKE_TOKEN not in helper and "$GITHUB_TOKEN" in helper             # the helper text names the variable
    assert not (home / ".git-credentials").exists()
    assert not any(FAKE_TOKEN in p.read_text(errors="ignore") for p in tmp_path.rglob("*") if p.is_file())
    # any other host or protocol: no token (git asks nobody: prompts are off)
    for req in ("protocol=https\\nhost=example.com", "protocol=http\\nhost=github.com",
                "protocol=https\\nhost=github.com.evil.example", "protocol=http\\nhost=127.0.0.1:9"):
        r = _bash(["-c", f"source {SCRIPT}; printf '{req}\\n\\n' | gitauth credential fill || true"], env)
        assert FAKE_TOKEN not in r.stdout + r.stderr, req
    # the helper itself checks protocol and host on its stdin, whatever URL scoping git applies
    body = (f"source {SCRIPT}; h=\"${{CRED_HELPER#!}}\"; for req in 'protocol=https\\nhost=github.com' "
            f"'protocol=http\\nhost=github.com' 'protocol=https\\nhost=example.com'; do "
            f"printf 'REQ %s\\n' \"$req\"; printf \"$req\\n\\n\" | sh -c \"$h get\"; done")
    r = _bash(["-c", body], env)
    out = r.stdout.split("REQ ")
    assert f"password={FAKE_TOKEN}" in out[1] and FAKE_TOKEN not in out[2] + out[3] and out[2].count("=") == 2
    assert not (home / ".git-credentials").exists()


def stand_in_venv_python(venv: Path) -> Path:
    """``venv``/bin/python that runs the test's own Python *as a venv*, like the venv setup builds.

    A plain symlink to sys.executable is not enough: Python finds its venv through the pyvenv.cfg next to the
    path it was started from, so through a symlink elsewhere it falls back to the base installation (whose
    site-packages may lack numpy, as on Ubuntu). A small wrapper script starts it by its own path instead. The
    guard makes a broken stand-in fail here, with this message, on any machine."""
    py = venv / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    r = subprocess.run([str(py), "-c", "import sys, numpy; print(sys.prefix)"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == sys.prefix, (
        f"the stand-in venv python does not run as the test's venv ({sys.prefix}): {r.stdout} {r.stderr}")
    return py


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout


def _bare_remote(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    _git("init", "--quiet", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    _git("init", "--quiet", "-b", "main", str(seed))
    (seed / "README.md").write_text("x\n")
    _git("add", "README.md", cwd=seed)
    _git("commit", "--quiet", "-m", "init", cwd=seed)
    _git("push", "--quiet", str(bare), "main", cwd=seed)
    return bare


@needs_tools
def test_push_results_and_tune_never_leak_the_token(tmp_path: Path):
    bare = _bare_remote(tmp_path)
    home = _home_with_store(tmp_path, bare)                                    # inherited store helpers
    ws = tmp_path / "ws"
    root = ws / "s1"
    unified = root / "Crossengin-demo" / "unified"
    res = unified / "experiments" / "s1" / "results" / "study1"
    (res / "runs" / "A-s101" / "ckpt").mkdir(parents=True)
    (res / "runs" / "A-s101" / "logs").mkdir(parents=True)
    (res / "runs" / "A-s101" / "eval" / "cache").mkdir(parents=True)
    (res / "cache").mkdir()
    (res / "manifest.json").write_text('{"study": true}\n')
    (res / ".gitignore").write_text("*\n")
    (res / "runs" / "A-s101" / "ckpt" / "last.pt").write_bytes(b"weights")
    (res / "runs" / "A-s101" / "logs" / "train.jsonl").write_text('{"step": 50}\n')
    (res / "runs" / "A-s101" / "eval" / "cache" / "x.npz").write_bytes(b"c")
    (res / "runs" / "A-s101" / "eval" / "items.tsv").write_text("metric\titem\n")
    (res / "cache" / "replay.bin").write_bytes(b"c")
    (root / "state").mkdir(parents=True)
    (root / "state" / "ref").write_text("main\n")
    (root / "ledger.jsonl").write_text('{"event": "add", "phase": "manual", "t": 1, "usd": 1.0}\n')
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_PUSH_REMOTE": GH_URL,
           "UCM_PUSH_KEEP": "1", "HOME": str(home), "GIT_TRACE": "0"}
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], env)
    assert r.returncode == 0, r.stderr
    out = r.stdout + r.stderr
    assert FAKE_TOKEN not in out and "pushed to s1-results-study1" in out
    files = _git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "s1-results-study1").split()
    pre = "unified/experiments/s1/results/study1/"
    assert pre + "manifest.json" in files and pre + "runs/A-s101/logs/train.jsonl" in files
    assert pre + "runs/A-s101/eval/items.tsv" in files and pre + "ledger.jsonl" in files
    assert pre + ".gitignore" in files and "README.md" in files                 # built on the base ref
    assert not any("ckpt" in f or "cache" in f or f.endswith((".pt", ".npz")) for f in files)
    gi = _git("--git-dir", str(bare), "show", f"s1-results-study1:{pre}.gitignore")
    assert "*\n" not in gi.splitlines(True)[:1] and "ckpt/" in gi
    history = _git("--git-dir", str(bare), "log", "-p", "--all")
    assert FAKE_TOKEN not in history and FAKE_TOKEN not in (bare / "config").read_text()
    kept = [ln.split("kept the push clone at ", 1)[1].strip() for ln in out.splitlines() if "kept the push" in ln]
    assert kept and FAKE_TOKEN not in (Path(kept[0]) / ".git" / "config").read_text()
    for p in Path(kept[0]).rglob("*"):
        if p.is_file():
            assert FAKE_TOKEN.encode() not in p.read_bytes(), p
    assert not (home / ".git-credentials").exists()                           # the store helper never saw it
    # the study tree itself is untouched
    assert (res / ".gitignore").read_text() == "*\n" and (res / "runs" / "A-s101" / "ckpt" / "last.pt").exists()
    # a second push with nothing new
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], env)
    assert r.returncode == 0 and "nothing new" in r.stdout and FAKE_TOKEN not in r.stdout + r.stderr

    # push-tune: tuning summary, probes, plans and ledger on s1-tune-<tag>
    tune = root / "tune" / "dev-tune-A-01" / "runs" / "A-s900"
    (tune / "ckpt").mkdir(parents=True)
    (tune / "ckpt" / "last.pt").write_bytes(b"w")
    (tune / "harness.json").write_text("{}")
    (root / "tune" / "tune_summary.json").write_text('{"label": "dev/smoke, not study"}')
    (root / "probes" / "dev-probe-a40").mkdir(parents=True)
    (root / "probes" / "dev-probe-a40" / "probe.json").write_text('{"label": "timing probe, not study"}')
    (root / "plan.json").write_text("{}")
    for d in ("s1", "dev"):
        (root / "data_cache" / d).mkdir(parents=True)
        (root / "data_cache" / d / "manifest.json").write_text('{"small": %s}' % ("false" if d == "s1" else "true"))
    r = _bash([str(SCRIPT), "push-tune", "--tag", "study1"], env)
    assert r.returncode == 0, r.stderr
    assert FAKE_TOKEN not in r.stdout + r.stderr
    files = _git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "s1-tune-study1").split()
    pre = "unified/experiments/s1/tuning/study1/"
    for f in ("tune/tune_summary.json", "tune/dev-tune-A-01/runs/A-s900/harness.json",
              "probes/dev-probe-a40/probe.json", "plan.json", "ledger.jsonl", "pod_facts.json", "README.txt"):
        assert pre + f in files, f
    assert not any(f.endswith(".pt") for f in files)
    assert not (home / ".git-credentials").exists()
    # no token, no push
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], {**env, "GITHUB_TOKEN": ""})
    assert r.returncode == 2 and "GITHUB_TOKEN" in r.stderr


@needs_tools
def test_push_to_a_remote_that_is_not_github_is_refused_and_sends_no_token(tmp_path: Path):
    import http.server
    import threading

    seen: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _any(self):
            seen.append({"path": self.path, "auth": self.headers.get("Authorization")})
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="x"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _any

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        ws = tmp_path / "ws"
        res = ws / "s1" / "Crossengin-demo" / "unified" / "experiments" / "s1" / "results" / "study1"
        res.mkdir(parents=True)
        (res / "manifest.json").write_text("{}\n")
        (ws / "s1" / "state").mkdir()
        (ws / "s1" / "state" / "ref").write_text("main\n")
        home = _home_with_store(tmp_path)
        base = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "HOME": str(home)}
        url = f"http://127.0.0.1:{srv.server_port}/repo.git"
        for env in ({**base, "UCM_PUSH_REMOTE": url}, {**base, "UCM_REPO_URL": url},
                    {**base, "UCM_PUSH_REMOTE": "https://github.com.evil.example/x/y.git"},
                    {**base, "UCM_PUSH_REMOTE": "file:///tmp/x.git"}):
            for phase in ("push-results", "push-tune", "push-probe"):
                r = _bash([str(SCRIPT), phase, "--tag", "study1"], env)
                assert r.returncode == 2 and FAKE_TOKEN not in r.stdout + r.stderr, (phase, env)
            r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], env)
            assert "refusing" in r.stderr and "https://github.com/" in r.stderr
        # the helper, even reached directly with git against this server, never sends the token
        r = _bash(["-c", f"source {SCRIPT}; gitauth ls-remote {url} || true"], base)
        assert FAKE_TOKEN not in r.stdout + r.stderr
        assert seen and all(not s["auth"] for s in seen)                      # no Authorization header at all
        assert not (home / ".git-credentials").exists()
    finally:
        srv.shutdown()


@needs_tools
def test_probe_pushed_on_one_pod_is_planned_on_another_with_its_spend(tmp_path: Path):
    """Pod volumes (Community Cloud): each pod has its own disk. The RTX 5090 pod pushes its probe and ledger; the
    A40 pod's plan fetches them (no credential), imports that ledger once and plans both types. Synthetic probes."""
    bare = _bare_remote(tmp_path)
    home = _home_with_store(tmp_path, bare)

    def pod(name: str, gpu: str, s1: dict, t0: float) -> Path:
        ws = tmp_path / name
        root = ws / "s1"
        repo = root / "Crossengin-demo"
        (repo / "unified").mkdir(parents=True)
        _git("init", "--quiet", str(repo))
        (repo / "unified" / "ucm").symlink_to(UNIFIED / "ucm")
        stand_in_venv_python(root / "venv-cu128")        # the venv setup builds: plan needs its numpy
        (root / "state").mkdir()
        (root / "state" / "ref").write_text("main\n")
        d = root / "probes" / f"dev-probe-{'-'.join(gpu.lower().split())}"
        d.mkdir(parents=True)
        (d / "probe.json").write_text(json.dumps(_probe(gpu, s1)))
        BU.ledger_append(root / "ledger.jsonl", "start", f"probe-{name}", usd_per_hour=0.5, gpu=gpu, now=t0)
        BU.ledger_append(root / "ledger.jsonl", "stop", f"probe-{name}", now=t0 + 3600)   # 0.5 USD
        return ws

    ws1 = pod("pod1", "NVIDIA GeForce RTX 5090", FAST, 1000.0)
    ws2 = pod("pod2", "NVIDIA A40", {k: ({n: 1.1 * s for n, s in v.items()} if isinstance(v, dict) else 1.1 * v)
                                    for k, v in FAST.items()}, 9000.0)
    env = {"GITHUB_TOKEN": FAKE_TOKEN, "UCM_PUSH_REMOTE": GH_URL, "HOME": str(home)}
    r = _bash([str(SCRIPT), "push-probe", "--tag", "study1"], {**env, "UCM_WORKSPACE": str(ws1)})
    assert r.returncode == 0, r.stderr
    files = _git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "s1-probes-study1").split()
    pre = "unified/experiments/s1/probes/study1/dev-probe-nvidia-geforce-rtx-5090/"
    assert {pre + "probe.json", pre + "ledger.jsonl", pre + "README.txt"} <= set(files)
    # plan on the A40 pod: needs a price per type, then sees both probes and pod 1's spend
    plan_env = {**env, "UCM_WORKSPACE": str(ws2), "GITHUB_TOKEN": ""}
    r = _bash([str(SCRIPT), "plan", "--tag", "study1"], plan_env)
    assert r.returncode == 2 and "--price" in r.stderr
    args = [str(SCRIPT), "plan", "--tag", "study1", "--price", "RTX 5090=0.69", "--price", "A40=0.49"]
    r = _bash(args, plan_env)
    assert r.returncode == 0, r.stderr + r.stdout
    plan = json.loads((ws2 / "s1" / "plan.json").read_text())
    assert {c["gpu"] for c in plan["candidates"]} == {"NVIDIA GeForce RTX 5090", "NVIDIA A40"}
    assert "A101 (arm A, first study seed)" in r.stdout and "pod-hours" in r.stdout
    led = BU.read_ledger(ws2 / "s1" / "ledger.jsonl")
    imported = [x for x in led if x["phase"].startswith("pod-nvidia-geforce-rtx-5090:")]
    assert len(imported) == 2
    assert BU.ledger_spend(ws2 / "s1" / "ledger.jsonl")["spent_usd"] == pytest.approx(1.0)
    r = _bash(args, plan_env)                                                  # again: nothing imported twice
    assert r.returncode == 0 and len(BU.read_ledger(ws2 / "s1" / "ledger.jsonl")) == len(led)
    assert not (home / ".git-credentials").exists()
    # an extra --probe given as a directory
    extra = tmp_path / "extra"
    (extra / "x").mkdir(parents=True)
    (extra / "x" / "probe.json").write_text(json.dumps(_probe("NVIDIA L40S", FAST)))
    r = _bash(args + ["--price", "L40S=0.8", "--probe", str(extra)], plan_env)
    assert r.returncode == 0, r.stderr
    assert len(json.loads((ws2 / "s1" / "plan.json").read_text())["candidates"]) == 3


def test_ledger_import_skips_imports_and_duplicates(tmp_path: Path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    BU.ledger_append(b, "start", "probe", usd_per_hour=1.0, now=0)
    BU.ledger_append(b, "stop", "probe", now=1800)
    BU.ledger_append(b, "add", "pod-other:manual", usd=5.0, now=10)          # b's own import: never re-imported
    assert BU.ledger_import(a, b, "pod-b") == 2 and BU.ledger_import(a, b, "pod-b") == 0
    assert BU.ledger_spend(a)["spent_usd"] == pytest.approx(0.5)
    with pytest.raises(ValueError):
        BU.ledger_import(a, b, "b")
    assert BU.main(["ledger", "--file", str(a), "import", "--from", str(b), "--prefix", "pod-b"]) == 0
