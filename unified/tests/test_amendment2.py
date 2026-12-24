"""PREREG.md Amendment 2: contingency K2 (micro-batching), the probe's out-of-memory retries, the FREEZE.md
micro-batch counts, and the local (WSL2) mode of the study script.

Everything here is dev/smoke, not study: tiny presets on CPU, synthetic data (``make_data_dir``), dev seeds
>= 900. The real s1 model never runs here; the probe test stands in a tiny "s1" preset.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import torch

from test_amendment1 import FAKE_TOKEN, FAST, _probe, _stand_in_s1
from test_hybrid_and_harness import FROZEN, _study_repo
from test_train import make_data_dir
from ucm import budget as BU
from ucm import experiments_s1 as X
from ucm import probe as PR
from ucm.model import losses as Lo
from ucm.model.config import ModelConfig
from ucm.model.model import UnifiedModel
from ucm.reason import make_codebooks
from ucm.train import local_rules as LR
from ucm.train import micro as MI
from ucm.train import train_bp as TB
from ucm.train import train_ff as FF
from ucm.train import train_hybrid as TH
from ucm.train import train_pc as TP

UNIFIED = Path(__file__).resolve().parents[1]
LOCAL = UNIFIED / "scripts" / "local_s1.sh"
RUNPOD = UNIFIED / "scripts" / "runpod_s1.sh"
SEED = 905                                        # dev seed (>= 900)


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory) -> Path:
    return make_data_dir(tmp_path_factory.mktemp("k2") / "data")


def _cfgs(arm: str, plastic_eta: float = 0.0):
    """Tiny model and a train config whose batches split into 1, 2 and 4 micro-batches."""
    t = TB.TrainConfig.preset("tiny", steps=4, text_batch=4, text_seq_patches=6, phys_batch=4, phys_seq_len=4,
                              phys_episode_steps=8, phys_train_episodes=5, align_batch=8, align_max_bytes=48,
                              warmup_steps=1, log_every=1, ckpt_every=100, val_every=0, seed=SEED)
    m = ModelConfig.preset("tiny", plastic_eta=plastic_eta)
    if arm == "D":
        m = TH.hybrid_model_config(m)
    return m, t


def _setup(arm: str, data_dir: Path, tmp_path: Path):
    m, t = _cfgs(arm)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    bank = TB.build_training_bank(data_dir, cb)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / f"cache-{arm}", cb)
    return model, bank, batcher, t


RULE = {"A": "bp", "B": "pc", "C": "ff", "D": "hybrid"}
PLAIN = {"A": TH.bp_step, "B": TP.pc_train_step, "C": FF.ff_step, "D": TH.bp_step}


def _run_step(arm: str, model, bank, tcfg, batch, carry, n: int, rule_config: dict, step: int = 1):
    """One step of ``arm`` over ``n`` micro-batches on a copy of ``model``: the result, the gradients and the
    parameters after the trainers' clip and AdamW step."""
    mdl = copy.deepcopy(model)
    ctx = LR.StepContext(model=mdl, bank=bank, device=torch.device("cpu"), amp_on=False, scaler=None, tcfg=tcfg,
                         rule_config=dict(rule_config), step=step)
    opt = TB.make_optimizer(mdl, tcfg)
    opt.zero_grad(set_to_none=True)
    res = MI.micro_step_fn(RULE[arm], n, PLAIN[arm])(ctx, batch, carry, True)
    grads = {k: p.grad.detach().clone() for k, p in mdl.named_parameters() if p.grad is not None}
    torch.nn.utils.clip_grad_norm_(mdl.parameters(), float(tcfg.grad_clip))
    opt.step()
    params = {k: p.detach().clone() for k, p in mdl.named_parameters()}
    return res, grads, params


def _rel(a: dict, b: dict) -> float:
    """Largest absolute difference relative to the largest absolute value of ``b`` (over all tensors)."""
    assert set(a) == set(b)
    scale = max(float(v.abs().max()) for v in b.values())
    return max(float((a[k] - b[k]).abs().max()) for k in b) / max(scale, 1e-30)


def _two_batches(batcher, model, bank, tcfg, arm, rule_config):
    """Batch 2 with the carried state of a plain step on batch 1 (so the state split is exercised too)."""
    b1, b2 = batcher.next_batch(), batcher.next_batch()
    res, _, _ = _run_step(arm, model, bank, tcfg, b1, None, 1, rule_config, step=0)
    return b2, {k: v.detach() for k, v in res.state.items()}


# =========================================================================== exactness per rule

@pytest.mark.parametrize("arm", ["A", "D"])
def test_backprop_micro_batches_equal_the_full_batch(arm: str, data_dir: Path, tmp_path: Path):
    """A and D: the summed micro-batch gradients and the updated parameters equal the full batch's (rounding)."""
    model, bank, batcher, t = _setup(arm, data_dir, tmp_path)
    rc = {} if arm == "A" else TH.HybridConfig().to_dict()
    batch, carry = _two_batches(batcher, model, bank, t, arm, rc)
    r1, g1, p1 = _run_step(arm, model, bank, t, batch, carry, 1, rc)
    for n in (2, 4):
        rn, gn, pn = _run_step(arm, model, bank, t, batch, carry, n, rc)
        assert _rel(gn, g1) < 1e-5, (arm, n)
        assert _rel(pn, p1) < 1e-6, (arm, n)
        assert abs(float(rn.loss) - float(r1.loss)) <= 1e-5 * abs(float(r1.loss))
        assert set(rn.losses) == set(r1.losses)
        assert all(abs(rn.losses[k] - r1.losses[k]) <= 1e-5 * (1 + abs(r1.losses[k])) for k in r1.losses)
        for s in r1.state:                                                  # carried state, rows put back in order
            for a, b in zip(rn.state[s].h + rn.state[s].F, r1.state[s].h + r1.state[s].F):
                assert torch.allclose(a, b, rtol=1e-5, atol=1e-6)
            assert torch.equal(rn.state[s].steps, r1.state[s].steps)
        for s in r1.moments:
            assert rn.moments[s].shape == r1.moments[s].shape
    if arm == "D":                                                          # eta and lambda learn through F
        plastic = [k for k in g1 if k.endswith(("eta_raw", "lam_raw")) or "plastic" in k]
        assert plastic and any(float(g1[k].abs().max()) > 0 for k in plastic)


def test_ff_micro_batches_equal_the_full_batch_and_negatives_come_from_the_full_batch(data_dir: Path,
                                                                                     tmp_path: Path, monkeypatch):
    model, bank, batcher, t = _setup("C", data_dir, tmp_path)
    rc = FF.FFConfig().to_dict()
    batch, carry = _two_batches(batcher, model, bank, t, "C", rc)
    seen: dict[int, list] = {}
    real_make, real_fwd = FF.make_negatives, FF.ff_forward

    def make(b, fcfg, seed, step, patch_bytes=4):
        neg = real_make(b, fcfg, seed, step, patch_bytes)
        seen.setdefault(-1, []).append((MI._leading_rows(b["text"]), neg))
        return neg

    def fwd(model, b, negatives, *a, **k):
        if torch.is_grad_enabled():                                        # the pass with gradient
            seen.setdefault(cur["n"], []).append(negatives)
        return real_fwd(model, b, negatives, *a, **k)

    monkeypatch.setattr(FF, "make_negatives", make)
    monkeypatch.setattr(FF, "ff_forward", fwd)
    cur = {"n": 1}
    r1, g1, p1 = _run_step("C", model, bank, t, batch, carry, 1, rc)
    full_neg = seen[-1][-1][1]
    for n in (2, 4):
        cur["n"] = n
        rn, gn, pn = _run_step("C", model, bank, t, batch, carry, n, rc)
        assert seen[-1][-1][0] == 4                          # drawn once, from the full batch (4 text rows)
        parts = seen[n]
        assert len(parts) == n
        for s, d in full_neg.items():                       # each micro-batch trains on its rows of those negatives
            for key, full in d.items():
                got = torch.cat([p[s][key] for p in parts])
                assert torch.equal(got, full), (n, s, key)
        assert _rel(gn, g1) < 1e-5 and _rel(pn, p1) < 1e-6, n
        assert abs(float(rn.loss) - float(r1.loss)) <= 1e-5 * abs(float(r1.loss))
    assert set(r1.extra) == set(rn.extra) == {"terms", "blocks", "stats"}


@pytest.mark.parametrize("pc", [{"inference_iters": 2, "state_lr": 0.05, "step_control": "fixed"},
                                {"inference_iters": 1, "state_lr": 0.2, "step_control": "backtrack"}])
def test_pc_micro_batches_follow_the_full_batch_within_the_stated_bound(pc: dict, data_dir: Path, tmp_path: Path):
    """B: lock-step inference with whole-batch statistics, at 1 or 2 inference iterations, where rounding is
    small: the largest gradient difference stays below 5e-4 of the largest gradient and the energy trace agrees
    to 3e-5 (relative). At the registered settings (8 iterations, backtracking) rounding is amplified; see
    ``test_pc_micro_batches_at_the_registered_settings_stay_within_the_rounding_spread``.

    The limits leave room for other CPUs and PyTorch builds (summation order) and still catch a wrong split.
    Measured on the tiny preset: this development CPU 1.4e-5 (energy 1.1e-7); the owner's PC up to 2.1e-4.
    A deliberately broken split gives at least 1.3e-3 (per-micro-batch n_s and head denominators; energy
    1.6e-4), 2.5e-2 (per-micro-batch vc) and 3.5e-2 (per-micro-batch router balance)."""
    model, bank, batcher, t = _setup("B", data_dir, tmp_path)
    batch, carry = _two_batches(batcher, model, bank, t, "B", pc)
    r1, g1, p1 = _run_step("B", model, bank, t, batch, carry, 1, pc)
    for n in (2, 4):
        rn, gn, pn = _run_step("B", model, bank, t, batch, carry, n, pc)
        assert _rel(gn, g1) < 5e-4, (n, _rel(gn, g1))
        # parameters: AdamW's first step normalises every element, so an element whose gradient is at rounding
        # level may move by up to lr either way; every other element moves the same
        lr = float(t.lr)
        assert max(float((pn[k] - p1[k]).abs().max()) for k in p1) <= 2.0 * lr
        mean = sum(float((pn[k] - p1[k]).abs().sum()) for k in p1) / sum(v.numel() for v in p1.values())
        assert mean <= 1e-2 * lr, mean
        for a, b in zip(rn.extra["energy"], r1.extra["energy"]):
            assert abs(a - b) <= 3e-5 * abs(b)
        assert rn.extra["rejected_steps"] == r1.extra["rejected_steps"]
        assert abs(float(rn.loss) - float(r1.loss)) <= 1e-4 * abs(float(r1.loss))


def test_pc_micro_batches_at_the_registered_settings_stay_within_the_rounding_spread(data_dir: Path,
                                                                                    tmp_path: Path, monkeypatch):
    """B at the registered PCConfig (8 inference iterations, backtracking, state_lr 0.1). Here the weight gradient
    is sensitive to any rounding change at the 1e-3 to 1e-2 level (A2.4). The bound is measured, not fixed: the
    spread of the one-micro-batch gradient when the initial nodes get noise of about one rounding unit (relative
    1.2e-7). The micro-batched gradients must stay within that spread (the A2.4 criterion), below a regression
    guard of 2e-2, and keep every backtracking decision (the same number of rejected steps). Measured: 1.5e-3 on
    this development CPU, 8.6e-3 on the owner's PC (spread 6.0e-2 there); a deliberately broken split gives at
    least 5.9e-2 or changes the number of rejected steps."""
    pc = TP.PCConfig().to_dict()
    assert (pc["inference_iters"], pc["state_lr"], pc["step_control"]) == (8, 0.1, "backtrack")      # registered
    model, bank, batcher, t = _setup("B", data_dir, tmp_path)
    batch, carry = _two_batches(batcher, model, bank, t, "B", pc)
    r1, g1, _ = _run_step("B", model, bank, t, batch, carry, 1, pc)
    real = TP.chained_nodes
    gen = torch.Generator().manual_seed(SEED)

    def noisy(model, st):
        return {k: v * (1 + 1.2e-7 * torch.randn(v.shape, generator=gen)) for k, v in real(model, st).items()}

    monkeypatch.setattr(TP, "chained_nodes", noisy)
    spread = max(_rel(_run_step("B", model, bank, t, batch, carry, 1, pc)[1], g1) for _ in range(3))
    monkeypatch.setattr(TP, "chained_nodes", real)
    assert spread > 1e-3, spread                       # rounding is amplified at these settings
    for n in (2, 4):
        rn, gn, _ = _run_step("B", model, bank, t, batch, carry, n, pc)
        d = _rel(gn, g1)
        assert d <= spread and d <= 2e-2, (n, d, spread)
        assert rn.extra["rejected_steps"] == r1.extra["rejected_steps"], n


def test_pc_lock_step_inference_matches_the_full_batch_nodes(data_dir: Path, tmp_path: Path):
    model, bank, batcher, t = _setup("B", data_dir, tmp_path)
    batch = batcher.next_batch()
    full = TP.pc_forward(model, batch, None, bank)
    nodes, trace, _, info = TP.infer_nodes(model, full, 3, 0.05, "fixed")
    parts = [TP.pc_forward(model, ch, None, bank) for ch in MI.chunk_rows(batch, 2)]
    MI.set_global_pc_norms(parts)
    assert [p["text"].norm for p in parts] == [full["text"].norm] * 2       # whole-batch n_s
    mn, mtrace, _, minfo = MI.pc_infer_micro(model, parts, 3, 0.05, "fixed")
    for a, b in zip(mtrace, trace):
        assert abs(a - b) <= 1e-5 * abs(b)
    for s in nodes:
        for k, v in nodes[s].items():
            T = v.shape[1]
            got = torch.cat([m[s][k][:, :T] if m[s][k].shape[1] >= T else
                             torch.cat([m[s][k], m[s][k].new_zeros(m[s][k].shape[0], T - m[s][k].shape[1],
                                                                   *m[s][k].shape[2:])], 1) for m in mn])
            assert float((got - v).abs().max()) <= 1e-4 * max(1.0, float(v.abs().max())), (s, k)


@pytest.mark.parametrize("arm", ["A", "B", "C", "D"])
def test_micro_batched_diagnostics_are_the_full_batch_values(arm: str, data_dir: Path, tmp_path: Path):
    """PREREG 3.5 lists the per-level diagnostics as secondary metrics; several are non-linear in the batch
    (y_std_min, column_usage_max), so they come from one gradient-free forward pass of the whole batch (A2.4):
    the values at N=2 and N=4 equal those at N=1 (for C also the FF terms and statistics)."""
    rc = {"A": {}, "D": {}, "C": dict(PR.C_RULE),
          "B": {"inference_iters": 2, "state_lr": 0.05, "step_control": "fixed"}}[arm]
    model, bank, batcher, t = _setup(arm, data_dir, tmp_path)
    batch, carry = _two_batches(batcher, model, bank, t, arm, rc)
    r1 = _run_step(arm, model, bank, t, batch, carry, 1, rc)[0]
    keys = [k for k in r1.diagnostics if "y_std_min" in k or "column_usage_max" in k]
    assert keys and r1.diagnostics
    for n in (2, 4):
        rn = _run_step(arm, model, bank, t, batch, carry, n, rc)[0]
        assert set(rn.diagnostics) == set(r1.diagnostics) and MI.DIAG_MICRO_MEAN not in rn.diagnostics
        for k, v in r1.diagnostics.items():
            assert abs(rn.diagnostics[k] - v) <= 1e-6 * max(1.0, abs(v)), (n, k, rn.diagnostics[k], v)
        if arm == "C":
            for sect in ("terms", "stats"):
                assert set(rn.extra[sect]) == set(r1.extra[sect])
                for k, v in r1.extra[sect].items():
                    assert abs(rn.extra[sect][k] - v) <= 1e-6 * max(1.0, abs(v)), (n, sect, k)


def test_diagnostics_fall_back_to_the_micro_batch_mean_only_on_out_of_memory(data_dir: Path, tmp_path: Path,
                                                                             monkeypatch):
    def oom():
        raise torch.cuda.OutOfMemoryError("CUDA out of memory (test)")

    assert MI.full_batch_diagnostics(lambda: {"x": 1.0}, lambda: [], MI.mean_floats) == ({"x": 1.0}, False)
    got = MI.full_batch_diagnostics(oom, lambda: [{"x": 1.0}, {"x": 3.0}], MI.mean_floats)
    assert got == ({"x": 2.0}, True)
    with pytest.raises(ValueError, match="other"):
        MI.full_batch_diagnostics(lambda: (_ for _ in ()).throw(ValueError("other")), lambda: [], MI.mean_floats)
    # in a step: the fallback is marked in the logged diagnostics (not comparable with a full-batch value)
    real = MI.full_batch_diagnostics
    monkeypatch.setattr(MI, "full_batch_diagnostics", lambda full, per_chunk, combine: real(oom, per_chunk, combine))
    model, bank, batcher, t = _setup("A", data_dir, tmp_path)
    res = _run_step("A", model, bank, t, batcher.next_batch(), None, 2, {})[0]
    assert res.diagnostics[MI.DIAG_MICRO_MEAN] == 1.0 and len(res.diagnostics) > 1


def test_batch_split_whole_batch_reductions_and_guards():
    """The reductions: counts over the whole batch, vc on the whole-batch covariance (gradient exact)."""
    torch.manual_seed(SEED)
    z = torch.randn(12, 5, dtype=torch.float32, requires_grad=True)
    full = Lo.vc_loss(z, 1.0, 0.04)
    (gz,) = torch.autograd.grad(full, z)
    split = MI.BatchSplit(3)
    zs = [z[i * 4:(i + 1) * 4] for i in range(3)]
    with torch.no_grad():
        for c in zs:
            with split.chunk("collect"):
                Lo.vc_loss(c, 1.0, 0.04)
    total = 0.0
    for c in zs:
        with split.chunk("apply"):
            v = Lo.vc_loss(c, 1.0, 0.04)
        v.backward()
        total += float(v.detach())
    assert abs(total - float(full.detach())) <= 1e-5 * abs(float(full.detach()))
    assert torch.allclose(z.grad, gz, rtol=1e-4, atol=1e-6)
    # a different call sequence in a micro-batch is refused; nesting is refused
    s2 = MI.BatchSplit(2)
    with torch.no_grad():
        with s2.chunk("collect"):
            Lo.vc_loss(zs[0], 1.0, 0.04)
        with pytest.raises(MI.SplitMismatch):
            with s2.chunk("collect"):
                Lo._masked_mean(zs[1], None)
    with pytest.raises(RuntimeError):
        with MI.BatchSplit(2).chunk("collect"):
            with MI.BatchSplit(2).chunk("collect"):
                pass
    assert Lo._SPLIT is None


def test_chunk_rows_and_state_round_trip(data_dir: Path, tmp_path: Path):
    model, bank, batcher, t = _setup("A", data_dir, tmp_path)
    batch = batcher.next_batch()
    parts = MI.chunk_rows(batch, 4)
    assert [p["text"]["bytes"].shape[0] for p in parts] == [1, 1, 1, 1]
    assert [len(p["align"]["kind"]) for p in parts] == [2, 2, 2, 2]
    assert torch.equal(torch.cat([p["phys"]["params"]["radius"] for p in parts]), batch["phys"]["params"]["radius"])
    with pytest.raises(ValueError, match="equal micro-batches"):
        MI.chunk_rows(batch, 8)                                             # 4 text rows do not split into 8
    st = model.init_state(4)
    st.h[0] = torch.arange(4.0)[:, None].expand_as(st.h[0]).clone()
    back = MI.cat_states(MI.split_state({"text": st}, 2))
    assert torch.equal(back["text"].h[0], st.h[0])
    with pytest.raises(ValueError):
        MI.check_micro_batches(3)
    with pytest.raises(ValueError):
        MI.check_divisible(t, 8)
    with pytest.raises(ValueError, match="dropout"):
        MI.check_divisible(t, 2, dropout=0.1)


# =========================================================================== trainers and harness

def test_trainers_take_micro_batches_and_record_them(data_dir: Path, tmp_path: Path):
    m, t = _cfgs("A")
    t.steps = 2
    m = ModelConfig.from_dict({**m.to_dict(), **X.PLASTIC_OFF})
    runs = {}
    for n in (1, 2):
        out = tmp_path / f"dev-a-{n}"
        s = TH.run_backprop("bp", {}, m, t, data_dir, out, verbose=False, micro_batches=n)
        assert s["status"] == "completed"
        assert json.loads((out / "manifest.json").read_text())["micro_batches"] == n
        runs[n] = UnifiedModel.load_checkpoint(str(out / "ckpt" / "last.pt"))[0].state_dict()
    assert _rel(runs[2], runs[1]) < 1e-5                                     # the same update after two steps
    out = tmp_path / "dev-pc-2"
    s = TP.train(m, t, data_dir, out, pc={"inference_iters": 1}, verbose=False, micro_batches=2)
    assert s["status"] == "completed" and json.loads((out / "manifest.json").read_text())["micro_batches"] == 2
    with pytest.raises(ValueError, match="equal micro-batches"):
        TH.run_backprop("bp", {}, m, t, data_dir, tmp_path / "dev-a-8", verbose=False, micro_batches=8)


def test_harness_dev_flag_records_micro_batches(data_dir: Path, tmp_path: Path, capsys):
    out = tmp_path / "dev-k2"
    rc = X.main(["--config", "tiny", "--data", str(data_dir), "--out", str(out), "--arms", "A,C", "--seeds", "900",
                 "--steps", "2", "--train-only", "--quiet", "--micro-batches", "A=2"])
    assert rc == 0, capsys.readouterr()
    man = json.loads((out / "manifest.json").read_text())
    assert man["micro_batches"] == {"A": 2, "C": 1}
    assert json.loads((out / "runs" / "A-s900" / "harness.json").read_text())["micro_batches"] == 2
    assert json.loads((out / "runs" / "A-s900" / "manifest.json").read_text())["micro_batches"] == 2
    assert json.loads((out / "runs" / "C-s900" / "harness.json").read_text())["micro_batches"] == 1
    # the tiny preset's 2 text rows do not split into 4; a bad value is a usage error
    assert X.main(["--config", "tiny", "--data", str(data_dir), "--out", str(tmp_path / "dev-k2b"), "--arms", "A",
                   "--seeds", "900", "--steps", "2", "--train-only", "--micro-batches", "A=4"]) == 2
    assert X.main(["--config", "tiny", "--data", str(data_dir), "--out", str(tmp_path / "dev-k2c"), "--arms", "A",
                   "--seeds", "900", "--micro-batches", "E=2"]) == 2
    assert X.parse_micro_batches(["A=2,D=4", "b=1"]) == {"A": 2, "D": 4, "B": 1}


def test_freeze_micro_batches_validation_and_dev_flag_refused_in_study(tmp_path: Path, monkeypatch, capsys):
    assert X.check_frozen_micro_batches(FROZEN) == {"A": 1, "B": 1, "C": 1, "D": 1}       # missing: all 1
    good = {**FROZEN, "micro_batches": {"A": 1, "B": 2, "C": 1, "D": 8}}
    assert X.check_frozen_micro_batches(good) == {"A": 1, "B": 2, "C": 1, "D": 8}
    for bad in ({"A": 1, "B": 2, "C": 1}, {"A": 1, "B": 3, "C": 1, "D": 1}, {"A": 1, "B": True, "C": 1, "D": 1},
                {"A": 1, "B": "2", "C": 1, "D": 1}, [1, 1, 1, 1], {"A": 1, "B": 1, "C": 1, "D": 16}):
        with pytest.raises(LR.HardRuleError, match="micro_batches"):
            X.check_frozen_micro_batches({**FROZEN, "micro_batches": bad})
    ok = dict(device="cuda", git={"dirty_outside_out": False, "changes": []})
    repo, _ = _study_repo(tmp_path / "a", monkeypatch, {**FROZEN, "micro_batches": {"A": 1, "B": 3, "C": 1, "D": 1}})
    with pytest.raises(LR.HardRuleError, match="micro_batches"):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, repo / "experiments" / "s1" / "results" / "t", **ok)
    repo, _ = _study_repo(tmp_path / "b", monkeypatch, good)
    assert X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, repo / "experiments" / "s1" / "results" / "t",
                           **ok)["study"]
    # --micro-batches is a development option: refused with --study before anything is written
    monkeypatch.setattr(X, "git_state", lambda *a, **k: {"sha": "x", "dirty": False, "dirty_outside_out": False,
                                                         "changes": []})
    out = repo / "experiments" / "s1" / "results" / "t"
    rc = X.main(["--config", "s1", "--study", "--data", str(tmp_path), "--out", str(out), "--seeds", "101,102,103",
                 "--device", "cuda", "--micro-batches", "D=2"])
    assert rc == 2 and "--micro-batches is a development option" in capsys.readouterr().err
    assert not out.exists()
    # and with the timing probe (it finds the count itself)
    assert X.main(["--config", "s1", "--timing-probe", "--data", str(tmp_path), "--out", str(tmp_path / "dev-probe-x"),
                   "--seeds", "900", "--micro-batches", "D=2"]) == 2


def test_out_of_memory_in_a_run_is_resumable_not_a_divergence(tmp_path: Path, data_dir: Path, monkeypatch):
    calls = []

    def trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        calls.append(resume)
        d = Path(out)
        (d / "ckpt").mkdir(parents=True, exist_ok=True)
        (d / "ckpt" / "last.pt").write_bytes(b"x")
        if len(calls) == 1:
            (d / "manifest.json").write_text(json.dumps({"status": "crashed", "final": {"step": 7}}))
            raise torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")
        (d / "manifest.json").write_text(json.dumps({"status": "completed", "final": {"step": 3}}))
        return {"status": "completed", "out": str(d)}

    monkeypatch.setitem(X.TRAINERS, "bp", trainer)
    plan = X.build_plans("tiny", ["A"], [900], tmp_path / "dev-oom", steps=3, micro_batches={"A": 2})[0]
    guard = {"label": X.DEV_LABEL, "study": False, "freeze_sha256": None}
    with pytest.raises(X.OutOfMemoryStop, match="rerun the same command"):
        X.ensure_trained(plan, data_dir, "cpu", guard, None, None, lambda m: None)
    st = json.loads((plan.run_dir / "harness.json").read_text())
    assert st["crashes"] == [] and st["status"] == "interrupted" and st["segments"][-1]["status"] == "out_of_memory"
    st = X.ensure_trained(plan, data_dir, "cpu", guard, None, None, lambda m: None)
    assert st["status"] == "trained" and calls == [None, ""] and st["micro_batches"] == 2


def test_a_killed_training_segment_is_counted_on_resume(tmp_path: Path, data_dir: Path, monkeypatch):
    """A2.6: the open segment's training time is written to harness.json while it trains (heartbeat); a process
    killed without returning (reboot, power loss) leaves it open, and the next run closes it as "killed", so the
    wall-clock cap, W_A and train_wall_s include it."""
    monkeypatch.setattr(X, "SEGMENT_HEARTBEAT_S", 0.05)
    plan = X.build_plans("tiny", ["A"], [900], tmp_path / "dev-kill", steps=3)[0]
    hj = plan.run_dir / "harness.json"
    seen: dict = {}

    class Killed(BaseException):
        pass

    def killed_trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        import time
        time.sleep(0.4)
        seen["at_kill"] = hj.read_text()                 # harness.json as a SIGKILL would leave it
        raise Killed()

    monkeypatch.setitem(X.TRAINERS, "bp", killed_trainer)
    guard = {"label": X.DEV_LABEL, "study": False, "freeze_sha256": None}
    with pytest.raises(Killed):
        X.ensure_trained(plan, data_dir, "cpu", guard, None, None, lambda m: None)
    at_kill = json.loads(seen["at_kill"])
    assert at_kill["status"] == "training" and at_kill["segments"] == []
    beat = at_kill["open_segment"]["wall_s"]
    assert beat >= 0.15 and "heartbeat_utc" in at_kill["open_segment"]
    hj.write_text(seen["at_kill"])                           # nothing after the kill ran
    said: list[str] = []

    def done_trainer(plan, out, data_dir, device, resume, branch, study, freeze_path, verbose):
        d = Path(out)
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text(json.dumps({"status": "completed", "final": {"step": 3}}))
        return {"status": "completed", "out": str(d)}

    monkeypatch.setitem(X.TRAINERS, "bp", done_trainer)
    st = X.ensure_trained(plan, data_dir, "cpu", guard, 3600.0, None, said.append)
    assert st["status"] == "trained" and "open_segment" not in st
    assert [s["status"] for s in st["segments"]] == ["killed", "completed"]
    assert st["segments"][0]["wall_s"] == beat and st["wall_s"] >= beat
    assert X.reference_wall_s(st) == st["wall_s"]
    assert any("cut off" in m and "A2.6" in m for m in said)
    # an operator interrupt closes its segment at once, with its time
    plan2 = X.build_plans("tiny", ["A"], [901], tmp_path / "dev-kill", steps=3)[0]
    monkeypatch.setitem(X.TRAINERS, "bp", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        X.ensure_trained(plan2, data_dir, "cpu", guard, None, None, lambda m: None)
    st2 = json.loads((plan2.run_dir / "harness.json").read_text())
    assert "open_segment" not in st2 and [s["status"] for s in st2["segments"]] == ["interrupted"]


def test_a_sigkilled_harness_run_leaves_its_time_for_the_resume(tmp_path: Path, data_dir: Path, monkeypatch):
    """The same with a real SIGKILL of a dev training run (dev/smoke, not study; tiny preset, dev seed 900)."""
    import signal
    import sys
    import time

    out = tmp_path / "runs" / "dev-killtest"
    args = ["--config", "tiny", "--data", str(data_dir), "--out", str(out), "--arms", "A", "--seeds", "900",
            "--steps", "100000", "--train-only", "--device", "cpu"]
    code = ("import sys; from ucm import experiments_s1 as X; X.SEGMENT_HEARTBEAT_S = 0.2; "
            "sys.exit(X.main(sys.argv[1:]))")
    proc = subprocess.Popen([sys.executable, "-c", code, *args], cwd=UNIFIED, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONPATH": str(UNIFIED)})
    hj = out / "runs" / "A-s900" / "harness.json"
    beat = 0.0
    try:
        deadline = time.time() + 240
        while time.time() < deadline and beat < 1.0:
            time.sleep(0.2)
            try:
                beat = float((json.loads(hj.read_text()).get("open_segment") or {}).get("wall_s") or 0.0)
            except (OSError, ValueError):
                pass
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=60)
    assert beat >= 1.0, "no heartbeat of the open segment"
    st = json.loads(hj.read_text())
    assert st["status"] == "training" and st["segments"] == [] and st["open_segment"]["wall_s"] >= 1.0
    assert X.close_open_segment(st)["status"] == "killed"
    assert X._segment_wall(st) >= 1.0


# =========================================================================== probe and plan

def test_fit_micro_batches_retries_on_out_of_memory_and_headroom():
    seen = []

    def timer(n):
        seen.append(n)
        if n < 4:
            raise torch.cuda.OutOfMemoryError(f"CUDA out of memory with {n}")
        return {"s_per_step": 0.5 * n, "peak_mem_mb": 1000.0, "peak_reserved_mb": 1200.0}

    r = PR.fit_micro_batches(timer, 8192.0, say=lambda m: None)
    assert seen == [1, 2, 4] and r["micro_batches"] == 4 and r["s_per_step"] == 2.0 and not r["out_of_memory"]
    assert [t["out_of_memory"] for t in r["tried"]] == [True, True, False]
    # above 90% of the GPU's memory counts as not fitting; a RuntimeError saying "out of memory" counts too
    peaks = {1: 7900.0, 2: 7500.0, 4: 6000.0}

    def timer2(n):
        if n == 1:
            raise RuntimeError("CUDA error: out of memory")
        return {"s_per_step": 1.0, "peak_mem_mb": peaks[n] - 100, "peak_reserved_mb": peaks[n]}

    r = PR.fit_micro_batches(timer2, 8192.0, say=lambda m: None)
    assert r["micro_batches"] == 4 and [t.get("within_headroom") for t in r["tried"]] == [None, False, True]
    r = PR.fit_micro_batches(lambda n: (_ for _ in ()).throw(torch.cuda.OutOfMemoryError("oom")), 8192.0,
                             say=lambda m: None)
    assert r["out_of_memory"] and r["micro_batches"] is None and len(r["tried"]) == 4
    with pytest.raises(ValueError, match="not memory"):                     # anything else propagates
        PR.fit_micro_batches(lambda n: (_ for _ in ()).throw(ValueError("not memory")), None, say=lambda m: None)


def test_a_headroom_miss_is_not_out_of_memory_and_never_k3(tmp_path: Path, data_dir: Path, monkeypatch, capsys):
    """Every count ran, but the peak stayed above 90%: not out of memory (K3 is only for CUDA out-of-memory at
    every count up to 8). The smallest count that ran is recorded; the plan warns and leaves it to the owner."""
    said: list[str] = []
    big = lambda n: {"s_per_step": 1.0 + n, "peak_mem_mb": 7000.0, "peak_reserved_mb": 7500.0}   # noqa: E731
    r = PR.fit_micro_batches(big, 8000.0, said.append, "s1 D")
    assert r["out_of_memory"] is False and r["headroom_exceeded"] is True
    assert r["micro_batches"] == 1 and r["s_per_step"] == 2.0 and len(r["tried"]) == 4
    assert not any("K3" in m or "out of memory with" in m for m in said)

    def mixed(n):                                       # out of memory at 1, then ran above the headroom
        if n == 1:
            raise torch.cuda.OutOfMemoryError("CUDA out of memory (test)")
        return big(n)

    r = PR.fit_micro_batches(mixed, 8000.0, lambda m: None)
    assert (r["out_of_memory"], r["headroom_exceeded"], r["micro_batches"], r["s_per_step"]) == (False, True, 2, 3.0)
    r = PR.fit_micro_batches(lambda n: (_ for _ in ()).throw(torch.cuda.OutOfMemoryError("oom")), 8000.0,
                             lambda m: None)
    assert r["out_of_memory"] is True and r["headroom_exceeded"] is False and r["micro_batches"] is None
    # the probe's message and record
    _stand_in_s1(monkeypatch)
    monkeypatch.setattr(PR, "DEFAULT_STEPS", 4)
    monkeypatch.setattr(PR, "DEFAULT_WARMUP", 1)
    real_fit = PR.fit_micro_batches
    monkeypatch.setattr(PR, "fit_micro_batches",
                        lambda timer, total, say, what: real_fit(big if what.endswith(" D") else
                                                                 (lambda n: {**big(n), "peak_reserved_mb": 100.0}),
                                                                 8000.0, say, what))
    res = PR.run_probe(data_dir, tmp_path / "dev-probe-h", device="cpu", amp=False, configs=("s1",), arms=("A", "D"),
                       steps=4, warmup=1)
    printed = capsys.readouterr().out
    assert res["configs"]["s1"]["variants"]["D"]["headroom_exceeded"] is True
    assert res["configs"]["s1"]["variants"]["D"]["out_of_memory"] is False
    assert "not K3" in printed and "does not fit even with 8" not in printed and "K2 exhausted" not in printed
    # the plan: planned at the smallest count that ran, with a warning and no K3
    pr = _probe("NVIDIA GeForce RTX 2060 SUPER", FAST)
    pr["configs"]["s1"]["variants"]["D"].update(micro_batches=2, headroom_exceeded=True, out_of_memory=False,
                                                s_per_step=0.2)
    res = BU.plan([pr], {"RTX 2060": 0.075})
    c = res["chosen"]
    assert c["headroom_exceeded"] == ["D"] and c["micro_batches"]["D"] == 2 and c["s_per_step"]["D"] == 0.2
    text = BU.format_plan(res)
    assert "NOT out of memory, so NOT contingency K3" in text and "owner decides" in text
    assert "K2 is exhausted" not in text and "K3 for D" not in text


def test_plan_warns_when_a101_projects_over_72_hours():
    """Amendment 2, A2.3: time is the binding limit; the plan says when K1 (time) will fire at step 1,500."""
    slow = {"A": 14.0, "B": {4: 20.0, 8: 25.0, 16: 30.0}, "C": 15.0, "D": 16.0}
    res = BU.plan([_probe("NVIDIA GeForce RTX 2060 SUPER", slow, ov=0.05)], {"RTX 2060": 0.001})
    c = res["chosen"]
    k1 = c["a101"]["k1_time"]
    assert c["steps"] == 20000 and k1["fires"] and k1["hours"] > 72
    want = int(48 * 3600 / (14.0 + 0.05 * 14.0) / 1000) * 1000
    assert k1["steps"] == want == 11000
    text = BU.format_plan(res)
    assert "WARNING: A101 projects" in text and "K1 (time) will fire at step 1500" in text
    assert f"about {want}" in text and "RunPod path" in text and "A2.3" in text
    slower = {**slow, "A": 40.0}
    k1 = BU.plan([_probe("NVIDIA GeForce RTX 2060 SUPER", slower)], {"RTX 2060": 0.001})["chosen"]["a101"]["k1_time"]
    assert k1["fires"] and k1["steps"] is None                              # below 10,000: the owner decides
    assert "owner decision" in BU.k1_time_warning({"a101": {"k1_time": k1}})
    assert "WARNING: A101" not in BU.format_plan(BU.plan([_probe("NVIDIA GeForce RTX 2060 SUPER", FAST)],
                                                         {"RTX 2060": 0.075}))


def test_probe_records_the_fitting_count_and_the_plan_uses_it(tmp_path: Path, data_dir: Path, monkeypatch, capsys):
    _stand_in_s1(monkeypatch)
    # batches that split into 4 micro-batches (test only; the real s1 batches are 32 rows)
    monkeypatch.setitem(TB.TRAIN_PRESETS, "s1", dict(TB.TRAIN_PRESETS["s1"], text_batch=4, phys_batch=4,
                                                     align_batch=8, phys_train_episodes=5))
    monkeypatch.setattr(PR, "DEFAULT_STEPS", 4)
    monkeypatch.setattr(PR, "DEFAULT_WARMUP", 1)
    real = PR.time_variant
    asked = []

    def tv(config, arm, rc, *a, micro_batches=1, **k):
        asked.append((config, arm, rc.get("inference_iters"), micro_batches))
        if config == "s1" and arm == "D" and micro_batches < 4:
            raise torch.cuda.OutOfMemoryError("CUDA out of memory (test)")
        return real(config, arm, rc, *a, micro_batches=micro_batches, **k)

    monkeypatch.setattr(PR, "time_variant", tv)
    out = tmp_path / "dev-probe-cpu"
    res = PR.run_probe(data_dir, out, device="cpu", amp=False, configs=("s1",), arms=("A", "D"), steps=4, warmup=1)
    v = res["configs"]["s1"]["variants"]
    assert v["A"]["micro_batches"] == 1 and v["D"]["micro_batches"] == 4
    assert [t["micro_batches"] for t in v["D"]["tried"]] == [1, 2, 4] and v["D"]["s_per_step"] > 0
    assert [x[3] for x in asked if x[1] == "D"] == [1, 2, 4]
    printed = capsys.readouterr().out
    assert "CUDA out of memory with 1 micro-batch" in printed and "4 micro-batches (K2)" in printed
    # the plan: D's seconds per step at 4 micro-batches, the counts in the FREEZE fragment
    pr = json.loads((out / "probe.json").read_text())
    pr["gpu_name"] = "NVIDIA GeForce RTX 2060 SUPER"
    blk = pr["configs"]["s1"]["variants"]
    for arm, key in (("B", "B@inference_iters=16"), ("C", "C")):
        blk[key] = dict(blk["A"], arm=arm, rule_config={"inference_iters": 16} if arm == "B" else {})
    plan = BU.plan([pr], {"RTX 2060": 0.075}, tuning_done=True)
    c = plan["chosen"]
    assert c["micro_batches"] == {"A": 1, "B": 1, "C": 1, "D": 4} and c["s_per_step"]["D"] == v["D"]["s_per_step"]
    assert plan["fragment"]["micro_batches"] == {"A": 1, "B": 1, "C": 1, "D": 4}
    text = BU.format_plan(plan)
    assert "A=1 B=1 C=1 D=4" in text and "FREEZE.md" in text
    monkeypatch.setenv("UCM_HOST_WORD", "machine")
    assert "machine-hours" in BU.format_plan(plan)


def test_plan_without_k2_keeps_counts_of_one_and_warns_when_smoke_needs_k2():
    pr = _probe("NVIDIA GeForce RTX 2060 SUPER", FAST)                     # an Amendment 1 probe: no K2 fields
    res = BU.plan([pr], {"RTX 2060": 0.075})
    assert res["fragment"]["micro_batches"] == {"A": 1, "B": 1, "C": 1, "D": 1}
    assert "WARNING" not in BU.format_plan(res)
    pr["configs"]["smoke"]["variants"]["D"]["micro_batches"] = 2
    text = BU.format_plan(BU.plan([pr], {"RTX 2060": 0.075}))
    assert "WARNING: the smoke preset needs more than one micro-batch" in text and "D=2" in text


# =========================================================================== local (WSL2) script

def _bash(args: list[str], env: dict, cwd: Path | None = None):
    full = {**os.environ, **env}
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_ASKPASS", "UCM_LOCAL",
              "UCM_WORKSPACE", "UCM_HOST_WORD"):
        if k not in env:
            full.pop(k, None)
    return subprocess.run(["bash", *args], capture_output=True, text=True, env=full, cwd=cwd, timeout=300)


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is needed")


@needs_bash
def test_tune_refuses_a_plan_older_than_the_latest_probe(tmp_path: Path):
    """tune reads plan.json: a plan written before the latest probe (for example one left from before the
    limits were dropped) is refused with the next step, not with "the plan chose no GPU type"."""
    ws = tmp_path / "ws"
    root = ws / "s1"
    probe = root / "probes" / "dev-probe-dry-run-gpu" / "probe.json"
    probe.parent.mkdir(parents=True)
    plan = root / "plan.json"
    plan.write_text(json.dumps({"chosen": None}))
    probe.write_text("{}")
    os.utime(plan, (1_000_000, 1_000_000))                                    # the plan is older than the probe
    env = {"UCM_WORKSPACE": str(ws), "HOME": str(tmp_path), "UCM_DRY_RUN_GPU": "DRY-RUN GPU"}
    r = _bash([str(LOCAL), "tune", "--dry-run", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 2 and "older than this machine's latest timing probe" in r.stderr, r.stderr
    assert "plan' first, then tune" in r.stderr and "chose no GPU type" not in r.stderr
    # a plan written after the probe passes this check (and then the chosen-GPU check applies as before)
    os.utime(plan, None)
    os.utime(probe, (1_000_000, 1_000_000))
    r = _bash([str(LOCAL), "tune", "--dry-run", "--usd-per-hour", "0.075"], env)
    assert "older than" not in r.stderr and "chose no GPU type" in r.stderr


@needs_bash
def test_local_script_dry_run_prints_every_phase(tmp_path: Path):
    for s in (LOCAL, RUNPOD, UNIFIED / "scripts" / "run_s1_gpu.sh"):
        assert _bash(["-n", str(s)], {}).returncode == 0
    ws = tmp_path / "ws"
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_CUDA_TAG": "", "HOME": str(tmp_path)}
    common = ["--dry-run", "--ref", "main", "--usd-per-hour", "0.075"]
    outs = {}
    for phase in ("setup", "probe", "push-probe", "plan", "tune", "push-tune", "study", "push-results", "status",
                  "check-gpu"):
        r = _bash([str(LOCAL), phase, *common], env)
        assert r.returncode == 0, (phase, r.stderr)
        assert FAKE_TOKEN not in r.stdout + r.stderr
        said = [ln for ln in r.stdout.splitlines() if ln.startswith("[")]
        assert all(ln.startswith("[local_s1 ") for ln in said), (phase, said)
        assert not any(" pod" in ln or "RunPod" in ln for ln in said), (phase, said)
        if phase in ("setup", "probe", "tune", "study"):
            assert "start --phase" in r.stdout and "stop --phase" in r.stdout, phase
        outs[phase] = r.stdout
    # setup: the venv first, then the GPU check, then the rest (tests and data)
    s = outs["setup"]
    assert s.index("UCM_STOP_AFTER_VENV=1") < s.index("would check with") < s.index("UCM_DEV_DATA=")
    assert "venv-cu128" in s and "sm_XY" in s and "git clone --quiet https://github.com/" in s
    assert str(ws / "s1" / "data_cache" / "dev") in s
    # probe: dev data, no push, next step the plan of this machine
    p = outs["probe"]
    assert "--timing-probe --config s1" in p and "--seeds 900" in p and "s1-probes" not in p
    assert "next: bash " + str(LOCAL) + " plan" in p
    # plan: one probe of this machine at its electricity price, no --price needed
    plan_lines = [ln for ln in outs["plan"].splitlines() if "ucm.budget plan" in ln]
    assert len(plan_lines) == 1 and plan_lines[0].count("--probe ") == 1
    assert "DRY-RUN\\ GPU=0.075" in plan_lines[0] and str(ws / "s1" / "plan.json") in plan_lines[0]
    # study: pushes through local_s1.sh after every run when the token is exported
    assert "--after-run-cmd" in outs["study"] and "local_s1.sh" in outs["study"] and "--study" in outs["study"]
    r = _bash([str(LOCAL), "study", "--dry-run", "--usd-per-hour", "0.075"], {**env, "GITHUB_TOKEN": ""})
    assert r.returncode == 0 and "--after-run-cmd" not in r.stdout and "not pushed" in r.stdout
    # local mode refuses --price (one GPU type) and needs a positive electricity price
    r = _bash([str(LOCAL), "plan", "--dry-run", "--usd-per-hour", "0.075", "--price", "A40=0.4"], env)
    assert r.returncode == 2 and "electricity" in r.stderr
    r = _bash([str(LOCAL), "study", "--dry-run", "--usd-per-hour", "0"], env)
    assert r.returncode == 2 and "above 0" in r.stderr
    r = _bash([str(LOCAL), "study", "--dry-run"], {**env, "UCM_USD_PER_HOUR": ""})
    assert r.returncode == 2 and "electricity" in r.stderr
    assert not ws.exists()                                                  # a dry run creates nothing
    # the default workspace is in the Linux home directory
    r = _bash([str(LOCAL), "status", "--dry-run"], {"HOME": str(tmp_path), "UCM_CUDA_TAG": ""})
    assert r.returncode == 0 and str(tmp_path / "ucm-s1" / "s1" / "ledger.jsonl") in r.stdout
    assert "local_s1.sh" in _bash([str(LOCAL), "--help"], env).stdout
    # the WSL driver tools join PATH when they exist (text check; /usr/lib/wsl/lib exists only under WSL)
    assert "/usr/lib/wsl/lib" in RUNPOD.read_text()


@needs_bash
def test_local_script_refuses_a_windows_drive(tmp_path: Path):
    env = {"GITHUB_TOKEN": "", "UCM_CUDA_TAG": "", "HOME": str(tmp_path)}
    for ws in ("/mnt/c/Users/me/ucm-s1", "/mnt/d"):
        r = _bash([str(LOCAL), "status", "--dry-run"], {**env, "UCM_WORKSPACE": ws})
        assert r.returncode == 2 and "Windows drive" in r.stderr and "cd ~" in r.stderr, ws
    # RunPod mode keeps its behaviour (no such check)
    r = _bash([str(RUNPOD), "status", "--dry-run"], {**env, "UCM_WORKSPACE": "/mnt/c/x"})
    assert r.returncode == 0


def _fake_python(ws: Path, line: str, tag: str = "cu128") -> None:
    py = ws / "s1" / f"venv-{tag}" / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text(f"#!/usr/bin/env bash\necho '{line}'\n")
    py.chmod(0o755)


@needs_bash
def test_local_gpu_check_prints_the_fix(tmp_path: Path):
    ws = tmp_path / "ws"
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": "", "UCM_CUDA_TAG": "", "HOME": str(tmp_path)}
    base = "UCM_GPU_CHECK cuda=1 torch=2.9.0+cu128 cudaver=12.8 sm=sm_75 name=NVIDIA_GeForce_RTX_2060_SUPER"
    _fake_python(ws, base + " arch=sm_80,sm_86,sm_90,sm_100,sm_120 matmul=error:AcceleratorError")
    r = _bash([str(LOCAL), "check-gpu", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 2 and "no kernels for this GPU" in r.stderr and "sm_75" in r.stderr
    assert "UCM_CUDA_TAG=cu126" in r.stderr and "RTX 2060 SUPER" in r.stderr
    _fake_python(ws, base + " arch=sm_50,sm_60,sm_70,sm_75,sm_80,sm_86,sm_90 matmul=error:RuntimeError")
    r = _bash([str(LOCAL), "check-gpu", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 2 and "fp16 matmul" in r.stderr and "UCM_CUDA_TAG=cu126" in r.stderr
    _fake_python(ws, "UCM_GPU_CHECK cuda=0 torch=2.9.0+cu128 cudaver=12.8")
    r = _bash([str(LOCAL), "check-gpu", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 2 and "does not see a GPU" in r.stderr and "Windows" in r.stderr
    _fake_python(ws, base + " arch=sm_50,sm_60,sm_70,sm_75,sm_80,sm_86,sm_90 matmul=ok")
    r = _bash([str(LOCAL), "check-gpu", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 0 and "fp16 matmul ok" in r.stdout and "(sm_75)" in r.stdout


OK_CHECK = ("UCM_GPU_CHECK cuda=1 torch=2.9.0+cu126 cudaver=12.6 sm=sm_75 name=NVIDIA_GeForce_RTX_2060_SUPER "
            "arch=sm_50,sm_60,sm_70,sm_75,sm_80,sm_86,sm_90 matmul=ok")


@needs_bash
def test_local_script_remembers_the_price_and_the_guide_commands_run_without_it(tmp_path: Path):
    """LOCAL_WSL.md gives --usd-per-hour once (setup); every later command in the guide runs without it."""
    ws = tmp_path / "ws"
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_CUDA_TAG": "", "HOME": str(tmp_path)}
    _fake_python(ws, OK_CHECK.replace("cu126", "cu128"))
    r = _bash([str(LOCAL), "check-gpu", "--usd-per-hour", "0.075"], env)        # any phase given the price keeps it
    assert r.returncode == 0, r.stderr
    assert (ws / "s1" / "state" / "usd_per_hour").read_text().strip() == "0.075"
    (ws / "s1" / "state" / "ref").write_text("main\n")                     # as the first setup leaves it
    guide = (UNIFIED / "experiments" / "s1" / "LOCAL_WSL.md").read_text(encoding="utf-8")
    for cmd in (["probe"], ["plan"], ["tune"], ["setup"], ["study"], ["study", "--budget-usd", "70"],
                ["study", "--accept-overrun"], ["status"], ["push-results"]):
        assert "bash $L " + " ".join(cmd[:1]) in guide, cmd
        r = _bash([str(LOCAL), *cmd, "--dry-run"], env)
        assert r.returncode == 0, (cmd, r.stderr)
        assert FAKE_TOKEN not in r.stdout + r.stderr
        if cmd[0] in ("probe", "plan", "tune", "setup", "study"):
            assert "electricity price: 0.075 USD per hour (remembered" in r.stdout, cmd
            assert ("GPU=0.075" if cmd[0] == "plan" else "--usd-per-hour 0.075") in r.stdout, cmd
    # a new price replaces the remembered one; a dry run writes nothing
    r = _bash([str(LOCAL), "plan", "--dry-run", "--usd-per-hour", "0.09"], env)
    assert r.returncode == 0 and "GPU=0.09" in r.stdout
    assert (ws / "s1" / "state" / "usd_per_hour").read_text().strip() == "0.075"
    assert _bash([str(LOCAL), "check-gpu", "--usd-per-hour", "0.09"], env).returncode == 0
    assert (ws / "s1" / "state" / "usd_per_hour").read_text().strip() == "0.09"
    # RunPod mode never remembers a price
    r = _bash([str(RUNPOD), "study", "--dry-run"], {**env, "UCM_WORKSPACE": str(ws)})
    assert r.returncode == 2 and "RunPod deploy page" in r.stderr


@needs_bash
def test_local_cuda_tag_is_remembered_and_the_gpu_check_runs_before_probe_tune_and_study(tmp_path: Path):
    ws = tmp_path / "ws"
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": "", "UCM_CUDA_TAG": "", "HOME": str(tmp_path),
           "UCM_USD_PER_HOUR": "0.075"}
    bad = OK_CHECK.replace("cu126", "cu128").replace("sm_70,sm_75,", "").replace("matmul=ok", "matmul=error:X")
    _fake_python(ws, bad)
    r = _bash([str(LOCAL), "check-gpu"], {**env, "UCM_USD_PER_HOUR": ""})
    assert r.returncode == 2
    assert "export UCM_CUDA_TAG=cu126; bash " in r.stderr and "LOCAL_WSL.md section 8" in r.stderr
    assert "section 6" not in r.stderr and "--usd-per-hour  " not in r.stderr and "--usd-per-hour (" not in r.stderr
    assert not (ws / "s1" / "state" / "cuda_tag").exists()
    # the fix, given once: the cu126 venv passes and is remembered
    _fake_python(ws, OK_CHECK, tag="cu126")
    r = _bash([str(LOCAL), "check-gpu"], {**env, "UCM_CUDA_TAG": "cu126"})
    assert r.returncode == 0 and "remembered" in r.stdout and "venv-cu128 is no longer used" in r.stdout
    assert (ws / "s1" / "state" / "cuda_tag").read_text().strip() == "cu126"
    # later phases without UCM_CUDA_TAG use venv-cu126, and check the GPU first
    for phase in ("probe", "tune", "study"):
        r = _bash([str(LOCAL), phase, "--dry-run"], env)
        assert r.returncode == 0, (phase, r.stderr)
        assert "venv-cu126/bin/python" in r.stdout and "venv-cu128/bin/python" not in r.stdout, phase
        assert "would check with" in r.stdout, phase
    # without --dry-run the check runs at the start of probe and stops with the fix (here: the build is broken)
    (ws / "s1" / "Crossengin-demo" / "unified").mkdir(parents=True)
    _fake_python(ws, bad, tag="cu126")
    r = _bash([str(LOCAL), "probe"], env)
    assert r.returncode == 2 and "no kernels for this GPU" in r.stderr and "timing probe on" not in r.stdout
    # RunPod mode ignores the local state
    r = _bash([str(RUNPOD), "probe", "--dry-run"], {**env, "UCM_WORKSPACE": str(ws)})
    assert r.returncode == 0 and "venv-cu128" in r.stdout and "would check with" not in r.stdout


def _fake_nvidia_smi(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    smi = d / "nvidia-smi"
    smi.write_text("#!/usr/bin/env bash\n"
                   "case \"$*\" in *query-gpu*) echo 'NVIDIA GeForce RTX 2060 SUPER' ;;\n"
                   "  *) echo '| NVIDIA-SMI 576.02   Driver Version: 576.02   CUDA Version: 12.9 |' ;; esac\n")
    smi.chmod(0o755)
    return d


@needs_bash
def test_local_setup_checks_the_windows_drive_that_holds_the_wsl_disk(tmp_path: Path):
    """Under WSL2 Linux reports the virtual disk's maximum size, not the free space of C:; setup checks the
    Windows drive (here a stand-in directory) and refuses when it cannot hold what is still to come."""
    ws = tmp_path / "ws"
    bin_dir = _fake_nvidia_smi(tmp_path / "bin")
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": "", "UCM_CUDA_TAG": "", "HOME": str(tmp_path),
           "PATH": f"{bin_dir}:{os.environ['PATH']}", "UCM_WSL_HOST_DRIVE": str(tmp_path), "UCM_SKIP_TESTS": "1"}
    r = _bash([str(LOCAL), "setup", "--usd-per-hour", "0.075"], {**env, "UCM_DISK_NEED_GB": "100000000"})
    assert r.returncode == 2
    assert f"the Windows drive {tmp_path}, which holds the WSL virtual disk" in r.stderr
    assert "Linux's own free space does not show this" in r.stderr and "section 1.4" in r.stderr
    r = _bash([str(LOCAL), "setup", "--usd-per-hour", "0.075"], {**env, "UCM_DISK_NEED_GB": "1"})
    assert r.returncode == 2 and "give --ref" in r.stderr                  # past both disk checks
    assert f"Windows drive {tmp_path}:" in r.stdout and "still needed" in r.stdout
    for phase in ("setup", "study", "status"):
        r = _bash([str(LOCAL), phase, "--dry-run", "--ref", "main"], env)
        assert r.returncode == 0 and "would check the free space of the Windows drive" in r.stdout, phase
    # RunPod mode: no Windows drive
    r = _bash([str(RUNPOD), "setup", "--dry-run", "--ref", "main", "--usd-per-hour", "0.4"], env)
    assert r.returncode == 0 and "Windows drive" not in r.stdout
    guide = (UNIFIED / "experiments" / "s1" / "LOCAL_WSL.md").read_text(encoding="utf-8")
    assert "refuses to start when Linux reports less than 40 GB" not in guide


# =========================================================================== the amendment text

def test_prereg_amendment_2_is_an_addition():
    text = (UNIFIED / "experiments" / "s1" / "PREREG.md").read_text(encoding="utf-8")
    assert "fail" not in text.lower()
    assert text.count("## Amendment 2 (registered before any study run, 2026-12-16)") == 1
    a2 = text.split("## Amendment 2", 1)[1]
    assert "## Amendment 1" in text.split("## Amendment 2", 1)[0]                   # appended after Amendment 1
    for needle in ('"micro_batches"', "90% of the GPU's total memory", "RTX 2060 Super", "electricity",
                   "A K1 stop restarts A101 from scratch", "K3 unchanged", '"headroom_exceeded": true',
                   "never invokes K3", "one gradient-free forward pass of the whole", "status \"killed\"",
                   "the tuning of A1.6 runs again on that", "restarts from A101 with all 12 runs"):
        assert needle in " ".join(a2.split()), needle
    for gone in ("may double that arm's count", "The tuning already done on the local GPU stands",
                 "means over\n  its micro-batches (logs only, never a metric)"):
        assert gone not in a2, gone
    assert (UNIFIED / "experiments" / "s1" / "LOCAL_WSL.md").exists()
