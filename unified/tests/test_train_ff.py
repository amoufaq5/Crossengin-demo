"""Tests of ``ucm.train.train_ff`` (arm C, Forward-Forward).

Synthetic data only (``test_train.make_data_dir`` in ``tmp_path``), tiny
preset, dev seeds >= 900 (PREREG.md HARD RULE). No network.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import torch

from test_train import make_data_dir

from ucm.model.config import ModelConfig
from ucm.model.model import UnifiedModel
from ucm.reason import make_codebooks
from ucm.train import local_rules as LR
from ucm.train import train_bp as TB
from ucm.train import train_ff as F
from ucm.train.data import batch_to_device

SEED = 900


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


def _tiny(**over):
    t = dict(steps=4, seed=SEED, text_batch=2, text_seq_patches=6, phys_batch=3, phys_seq_len=8,
             phys_episode_steps=16, phys_train_episodes=4, align_batch=4, align_max_bytes=48, log_every=1,
             ckpt_every=100, warmup_steps=1, val_every=0)
    t.update(over)
    return ModelConfig.preset("tiny", plastic_eta=0.0), TB.TrainConfig.preset("tiny", **t)


def _batch(data_dir: Path, tmp_path: Path, mcfg, tcfg):
    cb = make_codebooks(mcfg.hv_dim, seed=mcfg.hv_seed, kind=mcfg.hv_kind)
    batcher = TB.build_batcher(mcfg, tcfg, data_dir, tmp_path / "cache", cb)
    bank = TB.build_training_bank(data_dir, cb)
    return batcher.next_batch(), bank


def _log(run: Path) -> list[dict]:
    return [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]


# --------------------------------------------------------------------------- negatives

def test_negatives_are_deterministic_per_seed_and_step(data_dir: Path, tmp_path: Path):
    m, t = _tiny(text_batch=3, phys_batch=4)
    batch, _ = _batch(data_dir, tmp_path, m, t)
    fc = F.FFConfig(rho=0.5)
    torch.manual_seed(1)
    np.random.seed(1)
    before = (torch.get_rng_state().clone(), np.random.get_state()[1].copy())
    a = F.make_negatives(batch, fc, SEED, 7, patch_bytes=m.patch_bytes)
    b = F.make_negatives(batch, fc, SEED, 7, patch_bytes=m.patch_bytes)
    # no global RNG is consumed
    assert torch.equal(before[0], torch.get_rng_state()) and np.array_equal(before[1], np.random.get_state()[1])
    for s in ("text", "phys", "align"):
        for k in a[s]:
            assert torch.equal(a[s][k], b[s][k]), (s, k)
    c = F.make_negatives(batch, fc, SEED, 8, patch_bytes=m.patch_bytes)
    d = F.make_negatives(batch, fc, SEED + 1, 7, patch_bytes=m.patch_bytes)
    assert not torch.equal(a["text"]["neg"], c["text"]["neg"]) or not torch.equal(a["phys"]["neg"], c["phys"]["neg"])
    assert not torch.equal(a["text"]["neg"], d["text"]["neg"]) or not torch.equal(a["phys"]["neg"], d["phys"]["neg"])
    # the RNG is the registered one: default_rng([seed + 44, step, stream])
    rng = np.random.default_rng([SEED + 44, 7, 0])
    B, T = a["text"]["neg"].shape
    sel = rng.random((B, T)) < fc.rho
    sel[:, 0] = False
    assert not (a["text"]["neg"].numpy() & ~sel).any()


def test_negative_kinds_follow_the_registered_protocol(data_dir: Path, tmp_path: Path):
    m, t = _tiny(text_batch=3, phys_batch=4, align_batch=8)
    batch, _ = _batch(data_dir, tmp_path, m, t)
    fc = F.FFConfig(rho=0.6)
    assert fc.registered()
    P = m.patch_bytes
    n_text = n_phys = n_align = 0
    for step in range(4):
        neg = F.make_negatives(batch, fc, SEED, step, patch_bytes=P)
        # text: a negative patch is the patch at the same position of another row
        byts = batch["text"]["bytes"]
        B, nb = byts.shape
        T = nb // P - 1
        inp = byts[:, :T * P].reshape(B, T, P)
        tn, mask = neg["text"]["patches"], neg["text"]["neg"]
        assert not mask[:, 0].any()
        assert torch.equal(tn[~mask], inp[~mask])
        for b, tt in mask.nonzero().tolist():
            assert any(torch.equal(tn[b, tt], inp[o, tt]) for o in range(B) if o != b)
            assert not torch.equal(tn[b, tt], inp[b, tt])
            n_text += 1
        # physics: obs of the same episode 2..5 steps ahead; past the window the same episode
        # 2..5 steps back, or (before the window too) another row with the same ball mask at t
        obs = batch["phys"]["obs"]
        pmask = batch["phys"]["mask"]
        Bp, T1 = obs.shape[:2]
        po, pm = neg["phys"]["obs"], neg["phys"]["neg"]
        assert po.shape == obs[:, :-1].shape and torch.equal(neg["phys"]["actions"], batch["phys"]["actions"])
        assert not pm[:, 0].any()
        assert torch.equal(po[~pm], obs[:, :-1][~pm])
        for b, tt in pm.nonzero().tolist():
            ahead = [torch.equal(po[b, tt], obs[b, tt + d]) for d in range(2, 6) if tt + d < T1]
            back = [torch.equal(po[b, tt], obs[b, tt - d]) for d in range(2, 6) if tt + d >= T1 and tt - d >= 0]
            other = [torch.equal(po[b, tt], obs[o, tt]) for o in range(Bp)
                     if o != b and torch.equal(pmask[o], pmask[b])]
            assert any(ahead) or any(back) or any(other)
            n_phys += 1
        # align: only the fact step of a fact row, with the code of another fact row
        ab = batch["align"]
        am = neg["align"]["neg"]
        fm = ab["fact_mask"] > 0.5
        for b, tt in am.nonzero().tolist():
            assert bool(fm[b]) and tt == int(ab["n_patches"][b])
            assert any(torch.equal(neg["align"]["fact_code"][b], ab["fact_code"][o])
                       for o in range(len(fm)) if o != b and bool(fm[o]))
            n_align += 1
    assert n_text > 0 and n_phys > 0 and n_align > 0
    with pytest.raises(ValueError):
        F.FFConfig(text_neg=("nonsense",)).validate()
    shuffled = F.make_negatives(batch, F.FFConfig(rho=1.0, text_neg=("byte_shuffle",)), SEED, 0, patch_bytes=P)
    tm = shuffled["text"]["neg"]
    inp = batch["text"]["bytes"][:, :-P].reshape(tm.shape[0], -1, P)
    for b, tt in tm.nonzero().tolist():
        assert sorted(shuffled["text"]["patches"][b, tt].tolist()) == sorted(inp[b, tt].tolist())


def test_physics_negatives_never_hold_a_padded_ball():
    """Past the window the fallback uses the same episode's obs at t - delta,
    else a row with the same ball mask, else no negative: a masked-in ball is
    never given padded (all-zero) obs (PREREG.md section 2, C)."""
    B, T, N = 3, 6, 4
    g = torch.Generator().manual_seed(SEED)
    obs = torch.rand(B, T + 1, N, 4, generator=g) + 0.1
    mask = torch.tensor([[True, True, True, True], [True, True, False, False], [True, True, False, False]])
    obs = obs * mask[:, None, :, None]
    batch = {"phys": {"obs": obs, "mask": mask, "actions": torch.zeros(B, T, 3),
                      "valid": torch.ones(B, T, dtype=torch.bool)}}
    fc = F.FFConfig(rho=1.0)
    n_back = n_other = n_drop = 0
    for step in range(12):
        neg = F.make_negatives(batch, fc, SEED, step)["phys"]
        po, pm = neg["obs"], neg["neg"]
        rng = np.random.default_rng([SEED + 44, step, 1])
        rng.random((B, T))                                       # the draws of make_negatives, in order
        delta = rng.integers(2, 6, size=(B, T))
        for b in range(B):
            for t in range(1, T):
                if not bool(pm[b, t]):
                    assert torch.equal(po[b, t], obs[b, t])
                    n_drop += int(t + delta[b, t] > T)
                    continue
                ball = po[b, t][mask[b]]
                assert bool((ball.abs().sum(-1) > 0).all()), (step, b, t)
                d = int(delta[b, t])
                if t + d <= T:
                    assert torch.equal(po[b, t], obs[b, t + d])
                elif t - d >= 0:
                    assert torch.equal(po[b, t], obs[b, t - d])
                    n_back += 1
                else:
                    o = [r for r in range(B) if r != b and torch.equal(po[b, t], obs[r, t])]
                    assert o and all(torch.equal(mask[r], mask[b]) for r in o)
                    n_other += 1
    assert n_back > 0 and n_other > 0 and n_drop > 0, (n_back, n_other, n_drop)


def test_align_ff_term_contrasts_fact_steps_only(data_dir: Path, tmp_path: Path):
    """The align FF term takes the clean fact steps as positives and the
    swapped fact steps as negatives (one modality on both sides), so it
    cannot be met by separating fact steps from text steps; ff_acc is taken
    over fact steps only."""
    m, t = _tiny(align_batch=8)
    batch, bank = _batch(data_dir, tmp_path, m, t)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    fc = F.FFConfig()
    ab = batch["align"]
    negs = F.make_negatives({"align": ab}, fc, SEED, 3, patch_bytes=m.patch_bytes)
    assert bool(negs["align"]["neg"].any())
    with torch.no_grad():
        res = F.ff_forward(model, {"align": ab}, negs, fc, memory=bank, with_diagnostics=True)
        n = ab["n_patches"].long()
        B, Ta = ab["patches"].shape[:2]
        fm = ab["fact_mask"].float() > 0.5
        x = model._text_x(ab["patches"].long())
        pad = torch.zeros_like(x[:, :1])
        at = (torch.arange(Ta + 1)[None, :] == n[:, None]) & fm[:, None]
        fe, fen = model._fact_x(ab["fact_code"].float()), model._fact_x(negs["align"]["fact_code"].float())
        xp = torch.where(at[..., None], fe[:, None, :], torch.cat([x, pad], 1))
        xn = torch.where(at[..., None], fen[:, None, :], torch.cat([x, pad], 1))
        T = xp.shape[1]
        valid = torch.arange(T)[None, :] < (n + fm.long())[:, None]
        neg = negs["align"]["neg"][:, :T] & valid
        both = F.ff_core_pass(model, torch.cat([xp, xn]), F._cat_state(model.init_state(B)), bank)
        for l in range(m.n_levels):
            G = both.goodness[l]
            Gp, Gn = G[:B], G[B:]
            z = torch.zeros_like(valid)
            want = F._ff_term(torch.cat([Gp, Gn]), torch.cat([at, z]), torch.cat([z, neg]), fc.theta)
            every = F._ff_term(torch.cat([Gp, Gn]), torch.cat([valid, z]), torch.cat([z, neg]), fc.theta)
            assert res.ff[f"ff/l{l}"] == pytest.approx(float(want), rel=1e-4, abs=1e-6)
            assert abs(float(every) - float(want)) > 1e-4
            right = float((Gp[at] > fc.theta).float().sum() + (Gn[neg] < fc.theta).float().sum())
            acc = right / float(at.sum() + neg.sum())
            assert res.ff[f"align/ff_acc/l{l}"] == pytest.approx(acc)


# --------------------------------------------------------------------------- locality

def test_no_gradient_crosses_a_block(data_dir: Path, tmp_path: Path):
    m, t = _tiny()
    batch, bank = _batch(data_dir, tmp_path, m, t)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    with torch.no_grad():                      # make the memory read non-trivial (W_o starts at 0)
        model.core.reader.W_o.weight.normal_(0.0, 0.05)
    fc = F.FFConfig(rho=0.5)
    negs = F.make_negatives(batch, fc, SEED, 0, patch_bytes=m.patch_bytes)
    blocks = F.ff_blocks(model)
    assert set(blocks) == {"l0", "l1", "readout"}
    named = dict(model.named_parameters())
    assert sorted(n for ns in blocks.values() for n in ns) == sorted(named)
    assert all(n.startswith(("byte_enc", "phys_enc", "act_enc", "fact_enc", "modality", "core.levels.0"))
               for n in blocks["l0"])
    assert any(n.startswith("core.reader") for n in blocks[f"l{m.mem_level}"])

    per_block: dict[str, dict[str, torch.Tensor]] = {}
    for name in blocks:
        model.zero_grad(set_to_none=True)
        out = F.ff_forward(model, batch, negs, fc, memory=bank, with_diagnostics=False)
        out.block_losses[name].backward()
        grads = {n: p.grad.clone() for n, p in named.items() if p.grad is not None}
        outside = [n for n, g in grads.items() if n not in blocks[name] and bool(g.abs().sum() > 0)]
        assert not outside, (name, outside)
        assert any(bool(grads[n].abs().sum() > 0) for n in blocks[name] if n in grads), name
        per_block[name] = grads
    # the summed loss gives every parameter exactly its own block's gradient
    model.zero_grad(set_to_none=True)
    out = F.ff_forward(model, batch, negs, fc, memory=bank, with_diagnostics=False)
    out.loss.backward()
    for name, ns in blocks.items():
        for n in ns:
            g = named[n].grad
            ref = per_block[name].get(n)
            if ref is None:
                assert g is None or not bool(g.abs().sum() > 0), n
            else:
                assert torch.allclose(g, ref, atol=1e-6, rtol=1e-5), n


def test_no_gradient_crosses_a_time_step():
    m = ModelConfig.preset("tiny")                                  # plastic layer on (eta 0.05)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    with torch.no_grad():
        for lev in model.core.levels:
            lev.plastic.W_slow.normal_(0.0, 0.2)
    B, T = 2, 7
    x = torch.randn(B, T, m.d_model, requires_grad=True)
    st = model.init_state(B)
    st.h = [torch.randn_like(h) for h in st.h]
    out = F.ff_core_pass(model, x, st, None)
    for l in range(m.n_levels):
        g, = torch.autograd.grad(out.goodness[l][:, -1].sum(), x, retain_graph=True, allow_unused=True)
        if l == 0:
            assert g is not None and bool(g[:, -1].abs().sum() > 0)
        if g is not None:
            assert bool((g[:, :-1] == 0).all()), l             # earlier inputs never get gradient
    # levels above 0 see detached inputs: nothing reaches x from them
    g1, = torch.autograd.grad(out.goodness[1].sum(), x, allow_unused=True)
    assert g1 is None or bool((g1 == 0).all())
    # same values as the core's parallel forward (one-step recompute of the scan)
    model.eval()
    ref = model.core(x.detach(), st, None)
    for l in range(m.n_levels):
        assert torch.allclose(out.y[l], ref.y[l], atol=1e-4)
        assert torch.allclose(out.state.h[l], ref.state.h[l], atol=1e-5)
    bad = ModelConfig.preset("tiny", plastic_grad_through_F=True)
    with pytest.raises(ValueError):
        F.ff_core_pass(UnifiedModel(bad), x.detach(), model.init_state(B), None)


# --------------------------------------------------------------------------- learning

def test_positive_goodness_rises_above_negative_on_a_toy_task():
    m = ModelConfig.preset("tiny", plastic_eta=0.0)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    words = [b"abcd", b"efgh", b"ijkl", b"mnop", b"qrst", b"uvwx"]
    B, T = 6, 24
    byts = torch.tensor([list(w * (T + 1)) for w in words], dtype=torch.long)
    batch = {"text": {"bytes": byts, "reset": torch.ones(B, dtype=torch.bool)}}
    fc = F.FFConfig(theta=1.0, rho=0.5)                              # registered "swap_rows" negatives
    opt = torch.optim.Adam(model.parameters(), lr=3e-3)

    def probe():
        with torch.no_grad():
            negs = F.make_negatives(batch, fc, SEED, 10_000, patch_bytes=4)   # a draw never trained on
            return F.ff_forward(model, batch, negs, fc, with_diagnostics=True).ff

    before = probe()
    for step in range(60):
        negs = F.make_negatives(batch, fc, SEED, step, patch_bytes=4)
        out = F.ff_forward(model, batch, negs, fc, with_diagnostics=False)
        opt.zero_grad()
        out.loss.backward()
        opt.step()
    after = probe()
    for l in range(m.n_levels):
        gap0 = before[f"text/g_pos/l{l}"] - before[f"text/g_neg/l{l}"]
        gap1 = after[f"text/g_pos/l{l}"] - after[f"text/g_neg/l{l}"]
        assert gap1 > 0.5 and gap1 > gap0 + 0.5, (l, gap0, gap1)
        assert after[f"ff/l{l}"] < before[f"ff/l{l}"] - 0.3, l
        assert after[f"text/ff_acc/l{l}"] > before[f"text/ff_acc/l{l}"]


# --------------------------------------------------------------------------- trainer

def test_trainer_run_directory_and_manifest(data_dir: Path, tmp_path: Path):
    m, t = _tiny(steps=3, ckpt_every=2, keep_ckpts=1, val_every=3, val_bytes=64)
    run = tmp_path / "dev-ff"
    fc = F.FFConfig(theta=1.0, rho=0.25)
    summary = F.train(m, t, data_dir, run, fcfg=fc, argv=["test"], verbose=False)
    assert summary["status"] == "completed" and summary["step"] == 3 and summary["rule"] == "ff"
    assert np.isfinite(summary["loss"]) and summary["label"] == "dev/smoke, not study"
    man = json.loads((run / "manifest.json").read_text())
    assert man["rule"] == "ff" and man["rule_config"] == fc.to_dict()
    assert man["label"] == "dev/smoke, not study" and man["study"] is False and man["freeze_sha256"] is None
    assert man["status"] == "completed" and man["final"]["step"] == 3 and man["seeds"]["torch"] == SEED
    assert isinstance(man["batch_sha256"], str) and len(man["batch_sha256"]) == 64
    for key in ("run", "created_utc", "updated_utc", "command", "git", "config", "data", "env", "resumed_from",
                "steps", "streams", "memory_bank_entries", "params"):
        assert key in man, key
    cfg = json.loads((run / "config.json").read_text())
    assert cfg["rule"] == "ff" and cfg["rule_config"] == fc.to_dict() and cfg["model"]["plastic_eta"] == 0.0
    steps = [r for r in _log(run) if "loss" in r]
    assert [r["step"] for r in steps] == [1, 2, 3]
    for r in steps:
        assert r["rule"] == "ff" and set(r["losses"]) == {"byte_ce", "latent", "vc", "phys", "value", "bind", "bal"}
        assert set(r["ff"]["blocks"]) == {"l0", "l1", "readout"} and set(r["ff"]["terms"]) == {"ff/l0", "ff/l1"}
        assert "text/g_pos/l0" in r["ff"]["stats"] and "phys/g_neg/l1" in r["ff"]["stats"]
        assert "text/bpb" in r["diagnostics"] and "phys/pos_rmse_m" in r["diagnostics"]
    assert [r["step"] for r in _log(run) if "val_bpb" in r] == [3]
    assert sorted(p.name for p in (run / "ckpt").glob("*.pt")) == ["last.pt", "step-0000003.pt"]
    payload = torch.load(run / "ckpt" / "last.pt", weights_only=False)
    assert payload["rule"] == "ff" and payload["rule_config"] == fc.to_dict()
    assert payload["batch_sha256"] == man["batch_sha256"]
    # the plain forward path of the evaluation reads the checkpoint
    model, _ = UnifiedModel.load_checkpoint(str(run / "ckpt" / "last.pt"))
    nll, nb, _st = model.text_nll(torch.randint(1, 255, (1, 5 * m.patch_bytes)))
    assert bool(torch.isfinite(nll).all()) and int(nb.sum()) > 0
    # the batch sequence matches the shared digest over the same batcher (gate G3)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / "cache2", cb)
    d = None
    for _ in range(3):
        d = LR.batch_digest(d, batcher.next_batch())
    assert d == man["batch_sha256"]


def test_resume_equals_uninterrupted_run(data_dir: Path, tmp_path: Path):
    m, t = _tiny(steps=4)
    fc = F.FFConfig(rho=0.5)
    full, part = tmp_path / "full", tmp_path / "part"
    F.train(m, t, data_dir, full, fcfg=fc, verbose=False)
    first = F.train(m, t, data_dir, part, fcfg=fc, stop_after=2, verbose=False)
    assert first["status"] == "interrupted" and first["step"] == 2
    second = F.train(m, t, data_dir, part, resume="", verbose=False)        # ff config from the checkpoint
    assert second["status"] == "completed" and second["step"] == 4

    def rows(run):
        return [(r["step"], r["loss"], r["losses"], r["lr"], r["grad_norm"], r["ff"]) for r in _log(run) if "loss" in r]

    assert rows(full) == rows(part) and [r[0] for r in rows(full)] == [1, 2, 3, 4]
    pa = torch.load(full / "ckpt" / "last.pt", weights_only=False)
    pb = torch.load(part / "ckpt" / "last.pt", weights_only=False)
    assert pa["step"] == pb["step"] == 4 and pa["batch_sha256"] == pb["batch_sha256"]
    assert pa["rule_config"] == pb["rule_config"] == fc.to_dict()
    for k in pa["model_state"]:
        assert torch.equal(pa["model_state"][k], pb["model_state"][k]), k
    for k, sa in pa["optimizer"]["state"].items():
        for name, v in sa.items():
            assert torch.equal(torch.as_tensor(v), torch.as_tensor(pb["optimizer"]["state"][k][name]))
    assert pa["loaders"] == pb["loaders"] and pa["scheduler"] == pb["scheduler"]
    for s in ("text", "phys"):
        for x, y in zip(pa["carry_state"][s]["h"], pb["carry_state"][s]["h"]):
            assert torch.equal(x, y)


def test_hard_rule_and_cli(data_dir: Path, tmp_path: Path, capsys):
    m, t = _tiny()
    for seed in (0, 101, 899):
        t.seed = seed
        with pytest.raises(LR.HardRuleError):
            F.train(m, t, data_dir, tmp_path / f"r{seed}", verbose=False)
        assert not (tmp_path / f"r{seed}").exists()
    t.seed = SEED
    with pytest.raises(LR.HardRuleError):
        F.train(ModelConfig.preset("s1"), t, data_dir, tmp_path / "s1", verbose=False)
    with pytest.raises(ValueError):
        F.train(ModelConfig.preset("tiny", plastic_grad_through_F=True), t, data_dir, tmp_path / "gF", verbose=False)

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"preset": "tiny", "rule": "ff", "rule_config": {"theta": 1.0, "rho": 0.25},
                               "model": {"plastic_eta": 0.0}, "train": {
        "text_batch": 1, "text_seq_patches": 4, "phys_batch": 2, "phys_seq_len": 4, "phys_episode_steps": 8,
        "phys_train_episodes": 2, "align_batch": 2, "align_max_bytes": 32, "warmup_steps": 1}}))
    run = tmp_path / "cli"
    base = ["--data", str(data_dir), "--out", str(run), "--device", "cpu"]
    assert F.main(["--config", str(cfg), *base, "--steps", "2", "--log-every", "1", "--rho", "0.5"]) == 0
    printed = capsys.readouterr().out
    assert "using 900" in printed
    assert all(line.startswith("[dev/smoke, not study]") for line in printed.splitlines() if line.strip())
    man = json.loads((run / "manifest.json").read_text())
    assert man["seeds"]["text"] == SEED + 11 and man["rule_config"]["rho"] == 0.5 and man["rule_config"]["theta"] == 1.0
    assert F.main([*base, "--resume", "--steps", "3"]) == 0
    man = json.loads((run / "manifest.json").read_text())
    assert man["final"]["step"] == 3 and man["resumed_from"] and man["status"] == "completed"
    assert man["rule_config"]["rho"] == 0.5
    assert F.main([*base]) == 2                                                   # neither --config nor --resume
    assert F.main(["--config", str(cfg), "--data", str(data_dir), "--out", str(tmp_path / "x"), "--seed", "101"]) == 2
    assert F.main(["--config", "s1", "--data", str(data_dir), "--out", str(tmp_path / "y"), "--seed", "900"]) == 2
    bp_run = tmp_path / "bp"
    mb, tb = _tiny(steps=1)
    TB.train(mb, tb, data_dir, bp_run, verbose=False)
    assert F.main(["--data", str(data_dir), "--out", str(bp_run), "--resume"]) == 2  # a bp checkpoint is refused
