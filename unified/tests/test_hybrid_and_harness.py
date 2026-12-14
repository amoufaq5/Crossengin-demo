"""Tests of arm D (``ucm.train.train_hybrid``) and the S1 comparison harness (``ucm.experiments_s1``).

Synthetic data only (built in ``tmp_path``), tiny preset, dev seeds >= 900
(PREREG.md HARD RULE): every run here is dev/smoke, not study. No network.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest
import torch

from test_eval import synthetic_world
from test_train import make_data_dir

from ucm import experiments_s1 as X
from ucm.data import evalsets, wikidata
from ucm.model.config import ModelConfig
from ucm.model.model import UnifiedModel
from ucm.reason import make_codebooks
from ucm.train import local_rules as LR
from ucm.train import train_bp as TB
from ucm.train import train_hybrid as H

SEED = 900


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


def _tiny(**over):
    t = dict(steps=3, seed=SEED, text_batch=2, text_seq_patches=6, phys_batch=2, phys_seq_len=4, phys_episode_steps=8,
             phys_train_episodes=3, align_batch=3, align_max_bytes=48, log_every=1, ckpt_every=100, warmup_steps=1,
             val_every=0)
    t.update(over)
    return ModelConfig.preset("tiny"), TB.TrainConfig.preset("tiny", **t)


def _log(run: Path) -> list[dict]:
    return [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]


# =========================================================================== arm D: hybrid trainer

def test_hybrid_trains_slow_weights_by_backprop_and_learns_eta_lambda(data_dir: Path, tmp_path: Path, capsys):
    m, t = _tiny()
    run = tmp_path / "dev-hybrid"
    s = H.train(m, t, data_dir, run, argv=["test"])
    assert s["status"] == "completed" and s["step"] == 3 and s["rule"] == "hybrid"
    assert s["label"] == "dev/smoke, not study"
    printed = [x for x in capsys.readouterr().out.splitlines() if x.strip()]
    assert printed and all(x.startswith("[dev/smoke, not study]") for x in printed)
    man = json.loads((run / "manifest.json").read_text())
    cfg = json.loads((run / "config.json").read_text())
    assert man["rule"] == cfg["rule"] == "hybrid" and man["rule_config"] == H.HybridConfig().to_dict()
    assert man["label"] == "dev/smoke, not study" and man["study"] is False and man["status"] == "completed"
    mc = cfg["model"]
    assert (mc["plastic"], mc["plastic_eta"], mc["plastic_lambda"]) == (True, 0.05, 0.95)
    assert mc["plastic_learnable"] is True and mc["plastic_grad_through_F"] is True
    assert {k: v for k, v in mc.items() if k not in X.ARM_MODEL_FIELDS} == \
        {k: v for k, v in m.to_dict().items() if k not in X.ARM_MODEL_FIELDS}       # architecture unchanged
    # eta and lambda are parameters that moved away from their init (learned through F)
    rates = man["plastic_rates"]
    assert set(rates) == {"l0", "l1"}
    assert any(abs(r["eta"] - 0.05) > 1e-6 or abs(r["lambda"] - 0.95) > 1e-6 for r in rates.values())
    model, payload = UnifiedModel.load_checkpoint(str(run / "ckpt" / "last.pt"))
    names = [n for n, _ in model.named_parameters()]
    assert sum(n.endswith("eta_raw") for n in names) == sum(n.endswith("lambda_raw") for n in names) == m.n_levels
    # the batch digest equals a replay of the shared batch sequence (gate G3) and rides in the checkpoint
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / "cache2", cb)
    d = None
    for _ in range(3):
        d = LR.batch_digest(d, batcher.next_batch())
    assert man["batch_sha256"] == d == payload["loaders"][H.DIGEST_KEY]
    # the plastic layer keeps learning online at evaluation: a session's F moves while reading
    model.eval()
    sess = model.new_session(1)
    model.read_text(sess, b"Body of train document number 3. " * 4)
    assert float(sess.core.F[0].abs().sum()) > 0.0
    # same seed: step-0 shared parameters equal arm A's (gate G5)
    a_cfg = ModelConfig.from_dict({**m.to_dict(), **X.PLASTIC_OFF})
    assert X.init_sha256(a_cfg, SEED) == X.init_sha256(H.hybrid_model_config(m), SEED)


def test_arm_a_through_the_same_wrapper_keeps_the_plastic_layer_off(data_dir: Path, tmp_path: Path):
    m, t = _tiny(steps=2)
    a = ModelConfig.from_dict({**m.to_dict(), **X.PLASTIC_OFF})
    run = tmp_path / "dev-a"
    s = H.run_backprop("bp", {}, a, t, data_dir, run, verbose=False)
    man = json.loads((run / "manifest.json").read_text())
    assert s["status"] == "completed" and man["rule"] == "bp" and man["config"]["model"]["plastic_eta"] == 0.0
    assert all(r["eta"] == 0.0 for r in man["plastic_rates"].values())
    model, _ = UnifiedModel.load_checkpoint(str(run / "ckpt" / "last.pt"))
    sess = model.eval().new_session(1)
    model.read_text(sess, b"Body of train document number 3. " * 4)
    assert float(sess.core.F[0].abs().sum()) == 0.0


def test_hybrid_resume_equals_uninterrupted_run(data_dir: Path, tmp_path: Path):
    m, t = _tiny(steps=4)
    full, part = tmp_path / "full", tmp_path / "part"
    H.train(m, t, data_dir, full, verbose=False)
    first = H.train(m, t, data_dir, part, stop_after=2, verbose=False)
    assert first["status"] == "interrupted" and first["step"] == 2
    second = H.train(m, t, data_dir, part, resume="", verbose=False)
    assert second["status"] == "completed" and second["step"] == 4

    def rows(run):
        return [(r["step"], r["loss"], r["losses"], r["lr"], r["grad_norm"]) for r in _log(run) if "loss" in r]

    assert rows(full) == rows(part)
    pa = torch.load(full / "ckpt" / "last.pt", weights_only=False)
    pb = torch.load(part / "ckpt" / "last.pt", weights_only=False)
    for k in pa["model_state"]:
        assert torch.equal(pa["model_state"][k], pb["model_state"][k]), k
    assert pa["loaders"] == pb["loaders"]
    ma, mb = (json.loads((r / "manifest.json").read_text()) for r in (full, part))
    assert ma["batch_sha256"] == mb["batch_sha256"] and mb["rule"] == "hybrid"


def test_hybrid_hard_rule_and_cli(data_dir: Path, tmp_path: Path, capsys):
    m, t = _tiny()
    for seed in (0, 101, 899):
        t.seed = seed
        with pytest.raises(LR.HardRuleError):
            H.train(m, t, data_dir, tmp_path / f"r{seed}", verbose=False)
        assert not (tmp_path / f"r{seed}").exists()
    t.seed = SEED
    with pytest.raises(LR.HardRuleError):
        H.train(ModelConfig.preset("s1"), t, data_dir, tmp_path / "s1", verbose=False)
    with pytest.raises(ValueError):
        H.HybridConfig(learnable=True, grad_through_F=False).validate()
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"preset": "tiny", "rule": "hybrid", "train": {
        "text_batch": 1, "text_seq_patches": 4, "phys_batch": 2, "phys_seq_len": 4, "phys_episode_steps": 8,
        "phys_train_episodes": 2, "align_batch": 2, "align_max_bytes": 32, "warmup_steps": 1}}))
    run = tmp_path / "cli"
    base = ["--data", str(data_dir), "--out", str(run), "--device", "cpu"]
    assert H.main(["--config", str(cfg), *base, "--steps", "2", "--log-every", "1"]) == 0
    printed = capsys.readouterr().out
    assert "using 900" in printed
    assert all(line.startswith("[dev/smoke, not study]") for line in printed.splitlines() if line.strip())
    assert H.main([*base, "--resume", "--steps", "3"]) == 0
    man = json.loads((run / "manifest.json").read_text())
    assert man["final"]["step"] == 3 and man["rule"] == "hybrid" and man["resumed_from"]
    assert H.main(["--config", str(cfg), "--data", str(data_dir), "--out", str(tmp_path / "x"), "--seed", "101"]) == 2
    assert H.main(["--config", "s1", "--data", str(data_dir), "--out", str(tmp_path / "y"), "--seed", "900"]) == 2


# =========================================================================== harness: HARD RULE

def test_harness_refuses_study_seeds_with_dev_configs_and_dev_requests_with_s1(tmp_path: Path, monkeypatch):
    dev = tmp_path / "dev-x"
    for cfg in ("tiny", "smoke"):
        for seeds in ([101], [900, 102], [899], [0]):
            with pytest.raises(LR.HardRuleError):
                X.check_request(cfg, X.ARMS, seeds, False, dev)
        with pytest.raises(LR.HardRuleError):
            X.check_request(cfg, X.ARMS, [900], True, dev)           # --study with a dev config
    with pytest.raises(LR.HardRuleError):
        X.check_request("smoke", X.ARMS, [900], False, tmp_path / "results")  # dev outputs are named dev-*
    assert X.check_request("smoke", X.ARMS, [900, 901], False, dev)["label"] == "dev/smoke, not study"

    repo, freeze = _study_repo(tmp_path, monkeypatch)
    clean = {"dirty_outside_out": False, "changes": []}
    out = repo / "experiments" / "s1" / "results" / "study1"
    ok = dict(device="cuda", git=clean)
    for seeds in ([900, 901, 902], [101, 102], [101, 102, 104]):
        with pytest.raises(LR.HardRuleError):
            X.check_request("s1", X.ARMS, seeds, True, out, **ok)   # s1 only with exactly the study seeds
    with pytest.raises(LR.HardRuleError):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), False, out, **ok)    # s1 needs --study
    with pytest.raises(LR.HardRuleError):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out,
                        device="cuda", git={"dirty_outside_out": True, "changes": ["a.py"]})
    with pytest.raises(LR.HardRuleError):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out,
                        device="cuda", git={"dirty_outside_out": None})    # git unknown
    with pytest.raises(LR.HardRuleError):
        X.check_request("s1", ["A", "D"], list(X.STUDY_SEEDS), True, out, **ok)
    with pytest.raises(LR.HardRuleError):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, device="cpu", git=clean)
    g = X.check_request("s1", X.ARMS, [103, 101, 102], True, out, **ok)
    assert g["label"] == "study" and g["freeze"]["arms"] == FROZEN["arms"] and len(g["freeze_sha256"]) == 64
    monkeypatch.setattr(X, "FREEZE_PATH", tmp_path / "missing.md")
    with pytest.raises(LR.HardRuleError, match="needs"):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, **ok)


#: A complete freeze-json block on the PREREG.md section 9 grids (lr = grid value x 0.6).
FROZEN = {"arms": {"A": {"lr": 3.6e-4}, "B": {"lr": 1.8e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05}},
                   "C": {"lr": 6e-4, "rule_config": {"theta": 2.0, "rho": 0.5}}, "D": {"lr": 3.6e-4}},
          "data_manifest_sha256": "a" * 64, "shared_config_sha256": "b" * 64,
          # PREREG.md Amendment 1: steps, the probed GPU, its price and the budget projection
          "steps": 20000, "gpu": "NVIDIA GeForce RTX 5090", "usd_per_hour": 0.69,
          "projection": {"budget_usd": 60.0, "reserve": 0.15, "s_per_step": {"A": 0.01, "B": 0.02, "C": 0.01, "D": 0.01},
                         "overhead_s_per_step": 0.001, "eval_hours_per_run": 0.01, "spent_usd": 0.0}}


def _git(repo: Path, *args: str) -> str:
    import subprocess

    res = subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                         capture_output=True, text=True, check=True)
    return res.stdout


def _write_freeze(path: Path, block: dict) -> None:
    path.write_text("# FREEZE (test)\n\n```freeze-json\n" + json.dumps(block) + "\n```\n")


def _study_repo(tmp_path: Path, monkeypatch, block: dict | None = None, commit: bool = True) -> tuple[Path, Path]:
    """A scratch git repository with ``experiments/s1/FREEZE.md`` (committed unless ``commit`` is False);
    ``X.FREEZE_PATH`` points at it."""
    repo = tmp_path / "repo"
    (repo / "experiments" / "s1").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "code.py").write_text("x = 1\n")
    freeze = repo / "experiments" / "s1" / "FREEZE.md"
    _write_freeze(freeze, FROZEN if block is None else block)
    _git(repo, "add", "code.py")
    if commit:
        _git(repo, "add", "experiments/s1/FREEZE.md")
    _git(repo, "commit", "-q", "-m", "init")
    monkeypatch.setattr(X, "FREEZE_PATH", freeze)
    return repo, freeze


def test_study_out_must_be_a_new_results_subdirectory_and_freeze_committed(tmp_path: Path, monkeypatch):
    """F1: the study --out is a new subdirectory of experiments/s1/results/ (no tracked files), and FREEZE.md
    is tracked and unmodified, whatever ignore rules say."""
    repo, freeze = _study_repo(tmp_path, monkeypatch)
    ok = dict(device="cuda", git={"dirty_outside_out": False, "changes": []})
    req = lambda out, **kw: X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, **{**ok, **kw})  # noqa: E731
    results = repo / "experiments" / "s1" / "results"
    for bad in (repo, repo / "experiments" / "s1", results, tmp_path / "elsewhere", Path(".")):
        with pytest.raises(LR.HardRuleError, match="subdirectory"):
            req(bad)
    assert req(results / "study1")["study"]                                      # new: fine
    (results / "empty").mkdir(parents=True)
    assert req(results / "empty")["study"]
    (results / "busy").mkdir()
    (results / "busy" / "notes.txt").write_text("x")
    with pytest.raises(LR.HardRuleError, match="not empty"):
        req(results / "busy")
    (results / "resumed").mkdir()
    X.write_json(results / "resumed" / "manifest.json", {"study": True})
    (results / "resumed" / ".gitignore").write_text(X.GITIGNORE)
    assert req(results / "resumed")["study"]                                     # a study this harness started
    (results / "tracked").mkdir()
    (results / "tracked" / "manifest.json").write_text(json.dumps({"study": True}))
    _git(repo, "add", "experiments/s1/results/tracked/manifest.json")
    _git(repo, "commit", "-q", "-m", "tracked")
    with pytest.raises(LR.HardRuleError, match="tracked"):
        req(results / "tracked")
    # FREEZE.md modified after its commit
    freeze.write_text(freeze.read_text() + "\nedited\n")
    with pytest.raises(LR.HardRuleError, match="differs from the committed"):
        req(results / "study1")
    _git(repo, "checkout", "-q", "--", "experiments/s1/FREEZE.md")
    assert req(results / "study1")["study"]


def test_study_refuses_an_uncommitted_freeze_hidden_by_ignore_rules(tmp_path: Path, monkeypatch):
    """F1 scenario: FREEZE.md written but not committed, and hidden from ``git status`` by a ``*`` ignore
    file above it: the tracked check still refuses."""
    repo, freeze = _study_repo(tmp_path, monkeypatch, commit=False)
    (repo / "experiments" / "s1" / ".gitignore").write_text("*\n")
    assert "FREEZE" not in _git(repo, "status", "--porcelain", "--untracked-files=all")
    with pytest.raises(LR.HardRuleError, match="not tracked"):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, repo / "experiments" / "s1" / "results" / "s",
                        device="cuda", git={"dirty_outside_out": False, "changes": []})


def test_study_freeze_flag_must_be_the_registered_path(tmp_path: Path, monkeypatch):
    """F7: --freeze with --study is refused in check_request (before anything trains) unless it is FREEZE.md."""
    repo, freeze = _study_repo(tmp_path, monkeypatch)
    out = repo / "experiments" / "s1" / "results" / "s"
    ok = dict(device="cuda", git={"dirty_outside_out": False, "changes": []})
    other = tmp_path / "OTHER.md"
    _write_freeze(other, FROZEN)
    with pytest.raises(LR.HardRuleError, match="--freeze"):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, freeze_path=other, **ok)
    spelled = freeze.parent / ".." / "s1" / "FREEZE.md"
    assert X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, freeze_path=spelled, **ok)["study"]
    calls: list = []
    monkeypatch.setattr(X, "TRAINERS", {r: (lambda *a, **k: calls.append(1)) for r in X.TRAINERS})
    args = X.build_parser().parse_args(["--config", "s1", "--study", "--data", str(tmp_path), "--out", str(out),
                                        "--seeds", "101,102,103", "--device", "cuda", "--freeze", str(other)])
    args.argv = []
    with pytest.raises(LR.HardRuleError, match="--freeze"):
        X.run_experiment(args, say=lambda m: None)
    assert calls == [] and not out.exists()


def test_study_needs_both_freeze_hashes_and_matching_data_and_config(tmp_path: Path, monkeypatch):
    """F2: FREEZE.md must hold both hashes; the data manifest (sha256, small: false, leakage_ok: true) and
    the planned shared config are checked before anything is written; G1/G2 are open without FREEZE values
    in a study."""
    for drop in ("data_manifest_sha256", "shared_config_sha256"):
        block = {k: v for k, v in FROZEN.items() if k != drop}
        sub = tmp_path / drop
        sub.mkdir()
        repo, _ = _study_repo(sub, monkeypatch, block)
        with pytest.raises(LR.HardRuleError, match=drop):
            X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True,
                            repo / "experiments" / "s1" / "results" / "s", device="cuda",
                            git={"dirty_outside_out": False, "changes": []})
    plans = X.build_plans("s1", X.ARMS, list(X.STUDY_SEEDS), tmp_path / "plan", FROZEN["arms"], amp=True,
                          study=True)
    shared = X.shared_config_sha256(plans[0].config_dict())
    data = tmp_path / "data"
    data.mkdir()

    def manifest(**kw):
        (data / "manifest.json").write_text(json.dumps({"files": {}, "small": False, "steps": {"leakage_ok": True},
                                                        **kw}))
        return {**FROZEN, "data_manifest_sha256": X.sha256_file(data / "manifest.json"),
                "shared_config_sha256": shared}

    X.check_study_inputs(manifest(), data, plans)                                 # consistent: passes
    with pytest.raises(LR.HardRuleError, match="small"):
        X.check_study_inputs(manifest(small=True), data, plans)
    with pytest.raises(LR.HardRuleError, match="leakage_ok"):
        X.check_study_inputs(manifest(steps={"leakage_ok": False}), data, plans)
    f = manifest()
    with pytest.raises(LR.HardRuleError, match="G1"):
        X.check_study_inputs({**f, "data_manifest_sha256": "0" * 64}, data, plans)
    with pytest.raises(LR.HardRuleError, match="G2"):
        X.check_study_inputs({**f, "shared_config_sha256": "0" * 64}, data, plans)
    (data / "manifest.json").unlink()
    with pytest.raises(LR.HardRuleError, match="manifest"):
        X.check_study_inputs(f, data, plans)
    # check_gates: a missing FREEZE value is an open gate in a study, a vacuous pass nowhere
    tiny = X.build_plans("tiny", ["A", "D"], [900], tmp_path / "dev-g")
    recs = {p.name: {"manifest": {"data": {"manifest_sha256": "f" * 64}, "batch_sha256": "d", "final": {"step": 1}},
                     "config": p.config_dict(), "g4_sha256": "g", "items": {}} for p in tiny}
    rows = {(r["gate"], r["scope"]): r["status"] for r in X.check_gates(tiny, recs, data, {}, tmp_path / "c",
                                                                         study=True)}
    assert rows[("G1", "all")] == "open" and rows[("G2", "all")] == "open"
    rows = {(r["gate"], r["scope"]): r["status"] for r in X.check_gates(tiny, recs, data, {}, tmp_path / "c")}
    assert rows[("G1", "all")] == "closed" and rows[("G2", "all")] == "closed"      # dev: runs agree
    tshared = X.shared_config_sha256(tiny[0].config_dict())
    good = {"data_manifest_sha256": "f" * 64, "shared_config_sha256": tshared}
    rows = {(r["gate"], r["scope"]): r["status"] for r in X.check_gates(tiny, recs, data, good, tmp_path / "c",
                                                                         study=True)}
    assert rows[("G1", "all")] == "closed" and rows[("G2", "all")] == "closed"


def test_study_arm_params_must_be_explicit_and_on_the_registered_grids():
    """F4: every arm needs an explicit lr (grid x 0.6); B and C need their tuned hyperparameters on the grid;
    fixed settings (B's step control, C's negatives, D's plastic init) stay as registered."""
    X.check_frozen_arms(FROZEN["arms"])

    def bad(arm: str, value: dict, match: str) -> None:
        with pytest.raises(LR.HardRuleError, match=match):
            X.check_frozen_arms({**FROZEN["arms"], arm: value})

    bad("A", {}, "lr")
    bad("A", {"lr": 6e-4 * 0.5}, "grid")
    bad("A", {"lr": 3.6e-4, "rule_config": {"x": 1}}, "no rule")
    bad("B", {"lr": 1.8e-4, "rule_config": {"inference_iters": 8}}, "state_lr")
    bad("B", {"lr": 1.8e-4}, "rule_config needs")
    bad("B", {"lr": 1.8e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.1}}, "grid")
    bad("B", {"lr": 1.8e-4, "rule_config": {"inference_iters": 5, "state_lr": 0.05}}, "grid")
    bad("B", {"lr": 3.6e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05}}, "grid")
    bad("B", {"lr": 1.8e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05, "step_control": "fixed"}},
        "step_control")
    bad("C", {"lr": 6e-4, "rule_config": {"theta": 2.0}}, "rho")
    bad("C", {"lr": 6e-4, "rule_config": {"theta": 2.0, "rho": 0.5, "phys_neg": ["other_episode"]}}, "negatives")
    bad("D", {"lr": 3.6e-4, "rule_config": {"eta_init": 0.1}}, "plastic")
    bad("D", {"rule_config": {}}, "lr")
    X.check_frozen_arms({**FROZEN["arms"], "B": {"lr": 6e-4, "rule_config": {"inference_iters": 16, "state_lr": 0.2,
                                                                               "step_control": "backtrack"}}})


def test_study_cap_uses_a_on_the_first_seed_whatever_its_status(tmp_path: Path, monkeypatch):
    """F5: cap = min(72 h, 3 x W_A) with W_A from A on the first seed: capped -> 72 h, diverged -> its
    wall-clock; never updated from a later seed."""

    class Stop(Exception):
        pass

    def run(a101: dict) -> dict[str, float]:
        caps: dict[str, float] = {}

        def fake(plan, data_dir, device, guard, cap_s, freeze_path, say, verbose=True, watch=None):
            caps[plan.name] = cap_s
            if plan.name == "D-s103":
                raise Stop
            st = {"status": "trained", "wall_s": 3600.0, "capped": False}
            if plan.name == "A-s101":
                st = dict(a101)
            return {**st, "evaluated": True, "train_dir": "."}

        monkeypatch.setattr(X, "ensure_trained", fake)
        monkeypatch.setattr(X, "check_request", lambda *a, **k: {"label": "study", "study": True,
                                                                  "freeze_sha256": "c" * 64, "freeze": FROZEN})
        monkeypatch.setattr(X, "check_study_inputs", lambda *a, **k: None)
        monkeypatch.setattr(X, "check_study_gpu", lambda *a, **k: None)          # no GPU here
        out = tmp_path / f"study-{a101['status']}"
        args = X.build_parser().parse_args(["--config", "s1", "--study", "--data", str(tmp_path), "--out", str(out),
                                            "--seeds", "101,102,103", "--device", "cuda"])
        args.argv = []
        with pytest.raises(Stop):
            X.run_experiment(args, say=lambda m: None)
        return caps

    h72 = 72 * 3600.0
    caps = run({"status": "capped", "wall_s": h72, "capped": True})
    assert caps["A-s101"] == h72 and all(v == h72 for v in caps.values()), caps    # A-s102 (1 h) changes nothing
    caps = run({"status": "diverged", "wall_s": 2 * 3600.0})
    assert caps["A-s101"] == h72 and all(v == 6 * 3600.0 for k, v in caps.items() if k != "A-s101"), caps
    caps = run({"status": "trained", "wall_s": 30 * 3600.0})
    assert all(v == h72 for v in caps.values()), caps                               # min(72 h, 90 h)
    assert X.reference_wall_s({"status": "trained", "wall_s": 0}) is None and X.study_cap_s(None) == h72


def test_diverged_run_is_evaluated_at_its_newest_finite_checkpoint(data_dir: Path, tmp_path: Path, monkeypatch):
    """PREREG.md 7.3: a diverged run is evaluated at its newest checkpoint whose evaluation is finite; the
    candidates follow the branch back to the checkpoint it resumed from."""
    run = tmp_path / "run"
    (run / "ckpt").mkdir(parents=True)
    for n in (5, 10, 15):
        (run / "ckpt" / f"step-{n:07d}.pt").write_bytes(b"x")
    (run / "ckpt" / "last.pt").write_bytes(b"x")
    br = run / "branches" / "retry1"
    (br / "ckpt").mkdir(parents=True)
    for n in (12, 16):
        (br / "ckpt" / f"step-{n:07d}.pt").write_bytes(b"x")
    (br / "ckpt" / "last.pt").write_bytes(b"x")
    X.write_json(br / "manifest.json", {"final": {"step": 16}, "resumed_from": str(run / "ckpt" / "step-0000010.pt")})
    got = [p.relative_to(run).as_posix() for p in X.diverged_candidates(br)]
    assert got == ["branches/retry1/ckpt/last.pt", "branches/retry1/ckpt/step-0000012.pt", "ckpt/step-0000010.pt",
                   "ckpt/step-0000005.pt"]
    # in the harness: last.pt evaluates to NaN, the older checkpoint is finite
    calls: list = []
    crash = {"A-s900": [15, 16]}
    monkeypatch.setitem(X.TRAINERS, "bp", _fake_trainer(calls, set(), crash))
    monkeypatch.setitem(X.TRAINERS, "hybrid", _fake_trainer(calls, set(), {}))
    inner = _fake_evaluate([])
    seen: list = []

    def evaluate(plan, ckpt, *a):
        seen.append((plan.name, Path(ckpt).relative_to(plan.run_dir).as_posix()))
        res = inner(plan, ckpt, *a)
        if plan.arm == "A" and Path(ckpt).name == "last.pt":
            res["values"] = {**res["values"], "P1": float("nan")}
        return res

    monkeypatch.setattr(X, "evaluate_run", evaluate)
    out = tmp_path / "dev-div"
    argv = ["--config", "tiny", "--data", str(data_dir), "--out", str(out), "--arms", "A,D", "--seeds", "900",
            "--steps", "20", "--resamples", "100", "--quiet"]
    assert X.main(argv) == 0
    st = json.loads((out / "runs" / "A-s900" / "harness.json").read_text())
    assert st["status"] == "diverged"
    assert [s for s in seen if s[0] == "A-s900"] == [("A-s900", "branches/retry1/ckpt/last.pt"),
                                                      ("A-s900", "branches/retry1/ckpt/step-0000010.pt")]
    assert st["eval_ckpt"]["path"] == "branches/retry1/ckpt/step-0000010.pt"
    assert st["nonfinite_evals"][0]["path"] == "branches/retry1/ckpt/last.pt"


def test_harness_cli_refusals_write_nothing(data_dir: Path, tmp_path: Path, capsys):
    base = ["--data", str(data_dir), "--arms", "A,D", "--steps", "1"]
    cases = [["--config", "s1", "--seeds", "900", "--out", str(tmp_path / "dev-a")],
             ["--config", "s1", "--seeds", "101,102,103", "--out", str(tmp_path / "dev-b")],     # no --study
             ["--config", "smoke", "--seeds", "101", "--out", str(tmp_path / "dev-c")],
             ["--config", "tiny", "--seeds", "900,103", "--out", str(tmp_path / "dev-d")],
             ["--config", "tiny", "--seeds", "900", "--study", "--out", str(tmp_path / "dev-e")],
             ["--config", "tiny", "--seeds", "900", "--out", str(tmp_path / "plain")]]
    for argv in cases:
        assert X.main([*argv, *base]) == 2, argv
        assert not Path(argv[argv.index("--out") + 1]).exists()
    assert capsys.readouterr().err.count("refused:") == len(cases)


# =========================================================================== harness: budgets

def test_identical_budgets_across_arms(tmp_path: Path):
    params = {"B": {"lr": 3e-4, "rule_config": {"inference_iters": 4, "state_lr": 0.05}},
              "C": {"lr": 3e-3, "rule_config": {"theta": 1.0, "rho": 0.25}}, "D": {"lr": 2e-3}}
    plans = X.build_plans("smoke", X.ARMS, [900, 901], tmp_path / "dev-p", params)
    assert [p.name for p in plans] == ["A-s900", "B-s900", "C-s900", "D-s900", "A-s901", "B-s901", "C-s901", "D-s901"]
    b = X.check_budgets(plans)
    assert b["steps"] == TB.TrainConfig.preset("smoke").steps
    assert {X.canonical_sha256(X.budget_of(p)) for p in plans} == {b["budget_sha256"]}
    for p in plans:
        assert p.tcfg.text_batch == plans[0].tcfg.text_batch and p.tcfg.steps == plans[0].tcfg.steps
        assert p.tcfg.phys_batch == plans[0].tcfg.phys_batch and p.tcfg.align_batch == plans[0].tcfg.align_batch
        plastic = {k: getattr(p.mcfg, k) for k in X.PLASTIC_OFF}
        assert plastic == ({"plastic_eta": 0.05, "plastic_lambda": 0.95, "plastic_learnable": True,
                            "plastic_grad_through_F": True} if p.arm == "D" else X.PLASTIC_OFF)
    lr = {p.arm: p.tcfg.lr for p in plans}
    assert lr == {"A": TB.TrainConfig.preset("smoke").lr, "B": 3e-4, "C": 3e-3, "D": 2e-3}
    assert plans[1].rule_config["inference_iters"] == 4 and plans[2].rule_config["rho"] == 0.25
    # the registered s1 plans: same budget in every arm, every checkpoint kept (PREREG.md section 6)
    s1 = X.build_plans("s1", X.ARMS, list(X.STUDY_SEEDS), tmp_path / "study", {}, amp=True, study=True)
    bs = X.check_budgets(s1)
    assert bs["steps"] == 50_000 and bs["examples_per_step"] == {"text_rows": 32, "text_patches": 256,
                                                                  "phys_rows": 32, "phys_steps": 64, "align_rows": 32}
    assert all(p.tcfg.ckpt_every == 2500 and p.tcfg.keep_ckpts >= 21 and p.tcfg.amp == "fp16" for p in s1)
    # any other difference is refused
    plans[5].tcfg.text_batch += 1
    with pytest.raises(ValueError, match="budgets differ"):
        X.check_budgets(plans)
    plans[5].tcfg.text_batch -= 1
    plans[6].tcfg.steps += 1
    with pytest.raises(ValueError, match="train.steps"):
        X.check_budgets(plans)
    with pytest.raises(ValueError):
        X.build_plans("smoke", X.ARMS, [900], tmp_path / "dev-q", {"B": {"lr": 1e-3, "steps": 10}})
    with pytest.raises(ValueError):
        X.build_plans("smoke", X.ARMS, [900], tmp_path / "dev-q", {"A": {"rule_config": {"theta": 1.0}}})
    # --plan-only prints the FREEZE.md hashes and writes nothing (the one s1 call without --study)
    seen = []
    args = X.build_parser().parse_args(["--config", "s1", "--data", "x", "--out", str(tmp_path / "po"),
                                        "--seeds", "101,102,103", "--plan-only"])
    assert X.run_experiment(args, say=seen.append) == 0 and not (tmp_path / "po").exists()
    summary = json.loads(seen[0])
    assert summary["budget"]["steps"] == 50_000 and len(summary["shared_config_sha256"]) == 1
    assert set(summary["runs"]) == {f"{a}-s{s}" for a in X.ARMS for s in X.STUDY_SEEDS}


def test_shared_config_keeps_the_plastic_switch(tmp_path: Path):
    """``model.plastic`` (the layer exists) is not an arm-specific field of PREREG.md section 2: it stays in
    the shared config of gate G2 and in the budget check (S1.2 integration fix)."""
    plans = X.build_plans("tiny", X.ARMS, [900], tmp_path / "dev-p")
    shared = [X.shared_config(p.config_dict()) for p in plans]
    assert all(s["model"]["plastic"] is True for s in shared)
    assert "plastic_eta" not in shared[0]["model"] and "lr" not in shared[0]["train"]
    assert len({X.shared_config_sha256(p.config_dict()) for p in plans}) == 1
    plans[1].mcfg.plastic = False
    with pytest.raises(ValueError, match="model.plastic"):
        X.check_budgets(plans)


def test_study_resume_refuses_a_changed_freeze(data_dir: Path, tmp_path: Path, monkeypatch):
    """A later study invocation on the same --out is refused when FREEZE.md changed (PREREG.md section 9).
    Only the guard runs here: the check fires before any training or model construction."""
    out = tmp_path / "study"
    out.mkdir()
    X.write_json(out / "manifest.json", {"freeze": {"sha256": "a" * 64}, "config_hashes": {}})
    freeze = {"arms": {a: {"lr": 6e-4} for a in X.ARMS}}
    monkeypatch.setattr(X, "check_request", lambda *a, **k: {"label": "study", "study": True,
                                                              "freeze_sha256": "b" * 64, "freeze": freeze})
    monkeypatch.setattr(X, "check_study_inputs", lambda *a, **k: None)
    monkeypatch.setattr(X, "TRAINERS", {})          # nothing may train
    args = X.build_parser().parse_args(["--config", "s1", "--study", "--data", str(data_dir), "--out", str(out),
                                        "--seeds", "101,102,103", "--device", "cuda"])
    args.argv = []
    with pytest.raises(LR.HardRuleError, match="was started with FREEZE.md"):
        X.run_experiment(args, say=lambda m: None)
    assert json.loads((out / "manifest.json").read_text())["freeze"]["sha256"] == "a" * 64


# =========================================================================== harness: resumability

def _fake_trainer(calls: list, interrupt: set, crash: dict):
    def trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        calls.append((plan.name, resume, branch))
        d = Path(out) / "branches" / branch if branch else Path(out)
        (d / "ckpt").mkdir(parents=True, exist_ok=True)
        status, step = "completed", plan.tcfg.steps
        if plan.name in interrupt:
            interrupt.discard(plan.name)
            status, step = "interrupted", 1
        if crash.get(plan.name):
            step = crash[plan.name].pop(0)
            status = "crashed"
            (d / "ckpt" / "step-0000010.pt").write_bytes(b"x")
        (d / "ckpt" / "last.pt").write_bytes(b"x")
        (d / "config.json").write_text(json.dumps(plan.config_dict()))
        (d / "manifest.json").write_text(json.dumps({
            "status": status, "final": {"step": step}, "data": {"manifest_sha256": "f" * 64},
            "batch_sha256": f"digest-{plan.seed}"}))
        if status == "crashed":
            raise FloatingPointError(f"non-finite loss at step {step}")
        return {"status": status, "out": str(d)}
    return trainer


def _fake_evaluate(evals: list):
    def evaluate(plan, ckpt, data_dir, profile, device, amp, say):
        evals.append(plan.name)
        rng = np.random.default_rng(plan.seed)
        shift = {"A": 0.0, "B": 0.1, "C": -0.1, "D": 0.05}[plan.arm]
        items = {}
        for spec in X.PRIMARY:
            n = 12
            if spec.kind == "bpb":
                vals = [(float(4.0 + shift + rng.random()) * 100, 100.0) for _ in range(n)]
            elif spec.kind == "rmse_ratio":
                vals = [(float(1 + rng.random()), float(2 + rng.random())) for _ in range(n)]
            elif spec.kind == "bpb_diff":
                vals = [(float(rng.random() * 10), 10.0, float(rng.random() * 10), 10.0) for _ in range(n)]
            elif spec.kind == "rate_diff":
                vals = [(float(rng.random() < 0.5), float(rng.random() < 0.5), 1.0) for _ in range(n)]
            else:
                vals = [(float(rng.random() < 0.5 + shift), 1.0) for _ in range(n)]
            items[spec.id] = [(f"i{j:03d}", v) for j, v in enumerate(vals)]
        out = plan.run_dir / "eval"
        out.mkdir(parents=True, exist_ok=True)
        X.write_items_tsv(out / "items.tsv", [(plan.arm, plan.seed, items)], X.DEV_LABEL)
        X.write_json(out / "harness_eval.json", {"g4_sha256": "g4", "plastic_rates": {}, "stats": {}})
        return {"items": items, "g4_sha256": "g4", "values": {k: X.metric_from_items(X.METRICS[k], v)
                                                             for k, v in items.items()}}
    return evaluate


def test_harness_is_resumable_and_skips_finished_pairs(data_dir: Path, tmp_path: Path, monkeypatch):
    calls: list = []
    evals: list = []
    interrupt = {"D-s900"}
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _fake_trainer(calls, interrupt, {}))
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate(evals))
    out = tmp_path / "dev-resume"
    argv = ["--config", "tiny", "--data", str(data_dir), "--out", str(out), "--arms", "A,B,C,D", "--seeds", "900,901",
            "--steps", "3", "--resamples", "200", "--quiet"]
    assert X.main(argv) == 130                                          # D-s900 interrupted: harness stops
    assert [c[0] for c in calls] == ["A-s900", "B-s900", "C-s900", "D-s900"] and evals == ["A-s900", "B-s900",
                                                                                          "C-s900"]
    assert not (out / "results.tsv").exists()                           # no results before every run is done
    calls.clear()
    evals.clear()
    assert X.main(argv) == 0
    assert calls[0] == ("D-s900", "", None)                             # resumed from last.pt, A/B/C skipped
    assert [c[0] for c in calls] == ["D-s900", "A-s901", "B-s901", "C-s901", "D-s901"]
    assert all(c[1] is None for c in calls[1:])
    assert evals == ["D-s900", "A-s901", "B-s901", "C-s901", "D-s901"]
    calls.clear()
    evals.clear()
    assert X.main(argv) == 0 and calls == [] and evals == []            # everything finished: nothing reruns
    st = json.loads((out / "runs" / "D-s900" / "harness.json").read_text())
    assert st["status"] == "trained" and st["evaluated"] and [s["status"] for s in st["segments"]] == \
        ["interrupted", "completed"]
    gates = (out / "gates.tsv").read_text().splitlines()
    assert all(line.split("\t")[3] == "closed" for line in gates[1:]), gates
    man = json.loads((out / "manifest.json").read_text())
    assert man["label"] == "dev/smoke, not study" and man["statistics"]["written"] and len(man["invocations"]) == 3
    assert set(man["runs"]) == {f"{a}-s{s}" for a in X.ARMS for s in (900, 901)}
    assert (out / "stats.tsv").exists() and (out / "decision.json").exists()
    # a changed config in the same --out is refused
    assert X.main([*argv[:-5], "--steps", "4", "--resamples", "200", "--quiet"]) == 2


def test_crash_is_resumed_once_from_a_regular_checkpoint_then_diverged(data_dir: Path, tmp_path: Path, monkeypatch):
    calls: list = []
    crash = {"A-s900": [15, 16]}
    monkeypatch.setitem(X.TRAINERS, "bp", _fake_trainer(calls, set(), crash))
    monkeypatch.setitem(X.TRAINERS, "hybrid", _fake_trainer(calls, set(), {}))
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate([]))
    out = tmp_path / "dev-crash"
    argv = ["--config", "tiny", "--data", str(data_dir), "--out", str(out), "--arms", "A,D", "--seeds", "900",
            "--steps", "20", "--resamples", "100", "--quiet"]
    assert X.main(argv) == 0
    run = out / "runs" / "A-s900"
    assert calls[0] == ("A-s900", None, None)
    assert calls[1] == ("A-s900", str(run / "ckpt" / "step-0000010.pt"), "retry1")
    st = json.loads((run / "harness.json").read_text())
    assert st["status"] == "diverged" and st["crashes"] == [15, 16] and st["train_dir"] == "branches/retry1"
    rows = [r.split("\t") for r in (out / "results.tsv").read_text().splitlines()[1:]]
    assert {r[9] for r in rows if r[1] == "A"} == {"diverged"}


# =========================================================================== harness: end to end, results schema

def make_full_data_dir(root: Path) -> Path:
    """Synthetic data a model can be trained on and evaluated with (eval sets from ``evalsets``)."""
    facts, ents = synthetic_world(n_people=30)
    (root / "wikidata").mkdir(parents=True)
    wikidata.write_facts_tsv(root / "wikidata" / "facts.tsv", facts)
    wikidata.write_entities_tsv(root / "wikidata" / "entities.tsv", ents)
    evalsets.build_evalsets(facts, ents, root / "eval", log=lambda s: None)
    adapt = sorted((root / "eval" / "adaptation_exclude_titles.txt").read_text().splitlines())
    docs = [(f"Train {i}", "train", f"Train text number {i} about places. " * 12) for i in range(4)]
    docs += [(adapt[0], "train", "Adaptation article text. " * 30), ("Val A", "val", "Alpha text. " * 40),
             ("Val B", "val", "Beta words here. " * 30), ("Test A", "test", "Test words. " * 30)]
    (root / "wiki" / "shards").mkdir(parents=True)
    index, shards = [], {}
    for title, split, text in docs:
        name = f"{split}-00000.bin"
        buf = shards.setdefault(name, bytearray())
        body = f"{title}\n\n{text}".encode()
        index.append({"title": title, "split": split, "shard": name, "offset": len(buf), "length": len(body)})
        buf += body + b"\x1e"
    for name, buf in shards.items():
        (root / "wiki" / "shards" / name).write_bytes(bytes(buf))
    (root / "wiki" / "index.jsonl").write_text("".join(json.dumps(e) + "\n" for e in index))
    (root / "align").mkdir()
    (root / "align" / "alignments.jsonl").write_text("")
    (root / "manifest.json").write_text(json.dumps({"files": {}, "small": True, "steps": {"leakage_ok": True}}))
    return root


def test_end_to_end_tiny_results_schema(tmp_path: Path):
    data = make_full_data_dir(tmp_path / "data")
    out = tmp_path / "dev-e2e"
    argv = ["--config", "tiny", "--data", str(data), "--out", str(out), "--arms", "A,D", "--seeds", "900",
            "--steps", "2", "--resamples", "100", "--quiet"]
    assert X.main(argv) == 0
    for name in ("manifest.json", "results.tsv", "items.tsv", "gates.tsv", "stats.tsv", "secondary.tsv",
                 "compute.tsv", "decision.json", ".gitignore"):
        assert (out / name).exists(), name
    rows = [dict(zip(X.RESULT_COLUMNS, r.split("\t"))) for r in (out / "results.tsv").read_text().splitlines()[1:]]
    head = (out / "results.tsv").read_text().splitlines()[0].split("\t")
    assert tuple(head) == X.RESULT_COLUMNS
    assert {r["label"] for r in rows} == {"dev/smoke, not study"}
    prim = [r for r in rows if r["family"] == "primary"]
    assert sorted((r["arm"], r["metric"]) for r in prim) == sorted((a, m.id) for a in "AD" for m in X.PRIMARY)
    assert all(r["seed"] == "900" and r["run_status"] == "trained" and r["step"] == "2" for r in prim)
    assert {r["rule"] for r in rows} == {"bp", "hybrid"}
    for r in prim:
        assert math.isfinite(float(r["value"])) and int(r["n_items"]) > 0, r
    assert {r["metric"] for r in rows if r["arm"] == "D"} >= {"S_eta_l0", "S_lambda_l1"}
    # item-level values reproduce eval.json (ratio of sums, same pass)
    ev = json.loads((out / "runs" / "A-s900" / "eval" / "eval.json").read_text())
    val = {r["metric"]: float(r["value"]) for r in prim if r["arm"] == "A"}
    assert val["P1"] == pytest.approx(ev["suites"]["bpb"]["bpb"], rel=1e-12)
    assert val["P5"] == pytest.approx(ev["suites"]["physics"]["model_over_cv"]["1"], rel=1e-9)
    assert val["P7"] == pytest.approx(ev["suites"]["physics"]["model_over_cv"]["20"], rel=1e-9)
    qa = ev["suites"]["qa"]["train"]["learned"]["all"]
    assert val["P2"] == pytest.approx(qa["accuracy"]) and val["P4"] == pytest.approx(qa["effective_abstain_recall"])
    gates = [r.split("\t") for r in (out / "gates.tsv").read_text().splitlines()[1:]]
    assert {g[1] for g in gates} >= {"G1", "G2", "G3", "G4", "G5"} and all(g[3] == "closed" for g in gates), gates
    stats = [dict(zip(X.STAT_COLUMNS, r.split("\t"))) for r in (out / "stats.tsv").read_text().splitlines()[1:]]
    assert [s["metric"] for s in stats] == [m.id for m in X.PRIMARY] and {s["comparison"] for s in stats} == {"D_vs_A"}
    adapt = json.loads((out / "runs" / "D-s900" / "eval" / "adapt_steps.json").read_text())
    assert adapt["rule"] == "hybrid" and adapt["steps"]["steps"] == X.PROFILES["tiny"].adapt_n[2]
    man = json.loads((out / "manifest.json").read_text())
    for key in ("git", "config_hashes", "data", "env", "started_utc", "finished_utc", "budget", "freeze"):
        assert key in man, key
    assert {"torch", "cuda_available", "gpu_name"} <= set(man["env"]) and man["finished_utc"]
    assert len({v["shared_config_sha256"] for v in man["config_hashes"].values()}) == 1
    # F8: every dev output that holds dev numbers carries the label
    for arm in "AD":
        r = out / "runs" / f"{arm}-s900"
        for name in ("eval/eval.json", "eval/metrics.json", "config.json"):
            assert json.loads((r / name).read_text())["label"] == X.DEV_LABEL, (arm, name)
        for name in ("eval/qa_predictions.jsonl", "logs/train.jsonl", "logs/moments.jsonl"):
            first = json.loads((r / name).read_text().splitlines()[0])
            assert first == {"header": True, "label": X.DEV_LABEL}, (arm, name)
        assert X.DEV_LABEL in (r / "eval" / "items.tsv").read_text()


# =========================================================================== statistics on synthetic data

def _rate_data(rng, arms_p: dict, seeds, n):
    data = {}
    for s in seeds:
        for arm, p in arms_p.items():
            data[(arm, s, "P2")] = ([f"q{j}" for j in range(n)],
                                    np.stack([(rng.random(n) < p).astype(float), np.ones(n)], axis=1))
    return data


def test_bootstrap_ci_covers_the_true_difference():
    spec = X.METRICS["P2"]
    seeds = [900, 901, 902]
    covered, n_rep = 0, 40
    for rep in range(n_rep):
        rng = np.random.default_rng(1000 + rep)
        row = X.bootstrap_tests(_rate_data(rng, {"A": 0.5, "D": 0.6}, seeds, 300), [("D", "A")], [spec], seeds,
                                n_resamples=400, rng_seed=7 + rep)[0]
        covered += row["ci_low"] <= 0.1 <= row["ci_high"]
    assert covered / n_rep >= 0.85
    # a large, consistent effect: delta is the mean of the per-seed deltas, p small, CI excludes 0
    rng = np.random.default_rng(5)
    row = X.bootstrap_tests(_rate_data(rng, {"A": 0.4, "D": 0.7}, seeds, 400), [("D", "A")], [spec], seeds,
                            n_resamples=1000)[0]
    assert row["delta"] == pytest.approx(np.mean(list(row["delta_s"].values())))
    assert 0.2 < row["delta"] < 0.4 and row["ci_low"] > 0 and row["p"] < 0.01
    # identical arms: delta 0, degenerate CI at 0, p = 1, outcome equivalent
    d = _rate_data(np.random.default_rng(6), {"A": 0.5}, seeds, 50)
    d.update({("D", s, "P2"): d[("A", s, "P2")] for s in seeds})
    row = X.bootstrap_tests(d, [("D", "A")], [spec], seeds, n_resamples=300)[0]
    assert row["delta"] == 0 and row["ci_low"] == row["ci_high"] == 0 and row["p"] == 1.0
    assert X.classify(row, X.holm([row["p"]])[0])["outcome"] == "equivalent"


def test_bootstrap_ratio_of_sums_orientation_and_determinism():
    # "lower is better" bpb: X has 0.5 bits less on every item of every seed -> Delta = +0.5 exactly
    spec = X.METRICS["P1"]
    seeds = [900, 901, 902]
    data = {}
    for s in seeds:
        nb = np.full(20, 100.0)
        nll_a = np.linspace(300, 500, 20)
        data[("A", s, "P1")] = ([f"b{j}" for j in range(20)], np.stack([nll_a, nb], 1))
        data[("B", s, "P1")] = ([f"b{j}" for j in range(20)][::-1], np.stack([nll_a - 50 * math.log(2), nb], 1)[::-1])
    rows = X.bootstrap_tests(data, [("B", "A")], [spec], seeds, n_resamples=200)
    r = rows[0]
    assert r["delta"] == pytest.approx(0.5) and all(v == pytest.approx(0.5) for v in r["delta_s"].values())
    assert r["ci_low"] == pytest.approx(0.5) and r["ci_high"] == pytest.approx(0.5) and r["p"] == 0.0
    again = X.bootstrap_tests(data, [("B", "A")], [spec], seeds, n_resamples=200)
    assert again == rows                                        # default_rng(20261213): deterministic
    c = X.classify({**r, "sesoi": 0.02}, 0.001)
    assert c["win"] and c["outcome"] == "win"
    # metric kinds
    assert X.metric_value("rmse_ratio", np.array([4.0, 1.0])) == pytest.approx(2.0)
    assert X.metric_value("bpb_diff", np.array([2 * math.log(2), 1, math.log(2), 1])) == pytest.approx(1.0)
    assert X.metric_value("rate_diff", np.array([8.0, 6.0, 10.0])) == pytest.approx(0.2)
    assert math.isnan(float(X.metric_value("rate", np.array([1.0, 0.0]))))


def test_holm_known_values_and_ordering():
    p = [0.01, 0.04, 0.03, 0.005]
    adj = X.holm(p)
    assert adj.tolist() == pytest.approx([0.03, 0.06, 0.06, 0.02])
    order = np.argsort(p)
    assert np.all(np.diff(adj[order]) >= 0)                    # monotone in the raw order
    assert np.all(adj >= np.asarray(p)) and np.all(adj <= 1)
    assert X.holm([0.5, 0.9, float("nan")]).tolist() == pytest.approx([1.0, 1.0, 1.0])
    rng = np.random.default_rng(0)
    q = rng.random(36) * 0.2
    a = X.holm(q)
    assert np.all(np.diff(a[np.argsort(q, kind="stable")]) >= 0) and a.min() == pytest.approx(min(1, 36 * q.min()))


def test_classify_and_decision_rule():
    base = {"sesoi": 0.02, "ci_low": 0.03, "ci_high": 0.08, "delta": 0.05, "delta_s": {1: 0.04, 2: 0.06, 3: 0.05}}
    assert X.classify(base, 0.01)["outcome"] == "win"
    assert X.classify(base, 0.2)["outcome"] == "non_inferior"            # not significant after Holm
    assert X.classify({**base, "delta_s": {1: -0.01, 2: 0.08, 3: 0.08}}, 0.01)["outcome"] == "non_inferior"
    loss = {**base, "ci_low": -0.08, "ci_high": -0.03, "delta": -0.05, "delta_s": {1: -0.04, 2: -0.06, 3: -0.05}}
    assert X.classify(loss, 0.01)["outcome"] == "loss"
    assert X.classify({**base, "ci_low": -0.01, "ci_high": 0.01, "delta": 0.0}, 0.5)["outcome"] == "equivalent"
    assert X.classify({**base, "ci_low": -0.05, "ci_high": 0.05, "delta": 0.0}, 0.5)["outcome"] == "inconclusive"

    def rows(x, outcomes):
        out = []
        for m in X.PRIMARY:
            o = outcomes.get(m.id, "equivalent")
            out.append({"x": x, "metric": m.id, "win": o == "win", "loss": o == "loss",
                        "non_inferior": o in ("win", "equivalent", "non_inferior")})
        return out

    d = X.decide(rows("B", {"P5": "win"}) + rows("C", {"P1": "loss"}) + rows("D", {"P8": "win"}))
    assert d["layer_S"]["choice"] == "B" and d["layer_F"]["plastic_on"] is True
    d = X.decide(rows("B", {"P5": "inconclusive"}) + rows("C", {}) + rows("D", {"P8": "win", "P1": "inconclusive"}))
    assert d["layer_S"]["choice"] == "A" and d["layer_F"]["plastic_on"] is False


def test_item_builders():
    calls = [(np.array([1.0, 2.0]), np.array([4.0, 4.0])) for _ in range(5)]
    items = X.bpb_items(calls, 2)
    assert [i for i, _ in items] == ["r0b00000", "r0b00001", "r0b00002", "r1b00000", "r1b00001", "r1b00002"]
    assert items[0][1] == (2.0, 8.0) and items[2][1] == (1.0, 4.0) and items[3][1] == (4.0, 8.0)
    from ucm.eval import metrics as M
    rng = np.random.default_rng(0)
    true = rng.normal(size=(5, 4, 3, 4))
    mask = rng.random((5, 3)) < 0.8
    mask[:, 0] = True
    roll = {"true": true, "mask": mask, "model": true + rng.normal(size=true.shape) * 0.1,
            "cv": true + rng.normal(size=true.shape) * 0.3}
    ref = M.compare_rollouts(true, mask, {"model": roll["model"], "constant_velocity": roll["cv"]}, (1, 3))
    for h in (1, 3):
        its = X.physics_items([roll], h)
        assert len(its) == 5
        assert X.metric_from_items(X.METRICS["P5"], its) == pytest.approx(ref["model_over_cv"][str(h)])
    s = X.AdaptStream(bytes(range(10)), rows=2, seq_patches=2, patch_bytes=2)
    b0, b1 = s.next_batch(), s.next_batch()
    assert b0["bytes"].tolist() == [[0, 1, 2, 3, 4, 5], [5, 6, 7, 8, 9, 0]] and b0["reset"].all()
    assert b1["bytes"][0].tolist() == [4, 5, 6, 7, 8, 9] and not b1["reset"].any()   # one-patch overlap, wrap
    assert X.parse_seeds("900-902,905") == [900, 901, 902, 905] and X.parse_arms("d,a") == ["A", "D"]
    with pytest.raises(ValueError):
        X.parse_seeds("900,900")


def test_wall_clock_cap_stops_a_run_at_a_step_boundary_and_flags_it(data_dir: Path, tmp_path: Path, monkeypatch):
    import signal
    import time

    def slow_trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        stop = {"n": 0}
        old = signal.signal(signal.SIGINT, lambda *a: stop.__setitem__("n", stop["n"] + 1))
        try:
            t0 = time.monotonic()
            while not stop["n"] and time.monotonic() - t0 < 10:
                time.sleep(0.01)
        finally:
            signal.signal(signal.SIGINT, old)
        status = "interrupted" if stop["n"] else "completed"
        (Path(out) / "ckpt").mkdir(parents=True, exist_ok=True)
        (Path(out) / "ckpt" / "last.pt").write_bytes(b"x")
        (Path(out) / "config.json").write_text(json.dumps(plan.config_dict()))
        (Path(out) / "manifest.json").write_text(json.dumps({"status": status, "final": {"step": 7},
                                                             "data": {"manifest_sha256": "f" * 64},
                                                             "batch_sha256": "d"}))
        return {"status": status, "out": str(out)}

    monkeypatch.setitem(X.TRAINERS, "bp", slow_trainer)
    monkeypatch.setattr(X, "evaluate_run", _fake_evaluate([]))
    out = tmp_path / "dev-cap"
    argv = ["--config", "tiny", "--data", str(data_dir), "--out", str(out), "--arms", "A", "--seeds", "900",
            "--steps", "20", "--max-hours", str(0.3 / 3600), "--quiet"]
    t0 = time.monotonic()
    assert X.main(argv) == 0 and time.monotonic() - t0 < 8
    st = json.loads((out / "runs" / "A-s900" / "harness.json").read_text())
    assert st["status"] == "capped" and st["capped"] and st["evaluated"]
    man = json.loads((out / "manifest.json").read_text())
    assert man["runs"]["A-s900"]["capped"] and not man["statistics"]["written"]    # stats need A and another arm


def test_study_outputs_carry_no_dev_label(data_dir: Path, tmp_path: Path, monkeypatch):
    """F8: the dev label goes only into dev outputs. With a study guard (stand-in: the real one needs
    FREEZE.md and a clean tree) the trainers write no label into config.json and no header into the logs,
    and ``label_eval_outputs`` leaves study eval files as they are."""
    from ucm.train import train_pc as TP

    monkeypatch.setattr(LR, "check_hard_rule", lambda *a, **k: {"label": "study", "study": True,
                                                                "freeze_sha256": None})
    m, t = _tiny(steps=1)
    for name, fn in (("pc", lambda out: TP.train(m, t, data_dir, out, pc={"inference_iters": 1}, verbose=False,
                                                 study=True)),
                     ("bp", lambda out: H.run_backprop("bp", {}, ModelConfig.preset("tiny", plastic_eta=0.0), t,
                                                       data_dir, out, verbose=False, study=True))):
        out = tmp_path / f"study-{name}"
        fn(out)
        assert "label" not in json.loads((out / "config.json").read_text()), name
        for log in ("train.jsonl", "moments.jsonl"):
            text = (out / "logs" / log).read_text()
            assert X.DEV_LABEL not in text and '"header"' not in text, (name, log)
        assert json.loads((out / "manifest.json").read_text())["label"] == "study"
    ev = tmp_path / "ev"
    ev.mkdir()
    X.write_json(ev / "eval.json", {"suites": {}})
    (ev / "qa_predictions.jsonl").write_text('{"id": 1}\n')
    X.label_eval_outputs(ev, X.STUDY_LABEL)
    assert "label" not in json.loads((ev / "eval.json").read_text())
    assert (ev / "qa_predictions.jsonl").read_text() == '{"id": 1}\n'
    X.label_eval_outputs(ev, X.DEV_LABEL)
    X.label_eval_outputs(ev, X.DEV_LABEL)                                      # idempotent
    assert json.loads((ev / "eval.json").read_text())["label"] == X.DEV_LABEL
    assert (ev / "qa_predictions.jsonl").read_text().splitlines()[1:] == ['{"id": 1}']
