"""Tests of arm B, predictive coding (``ucm.train.train_pc``, owner: PC).

Synthetic data only (the prepared-data layout of ``test_train.make_data_dir``
in ``tmp_path``); tiny preset; dev seeds >= 900 (PREREG.md HARD RULE).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import torch

from test_train import make_data_dir
from ucm.model.config import ModelConfig
from ucm.model.model import UnifiedModel
from ucm.reason import make_codebooks
from ucm.train import local_rules as LR
from ucm.train import train_bp as TB
from ucm.train import train_pc as TP

SEED = 900


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


def _cfgs(**over):
    t = dict(steps=4, text_batch=2, text_seq_patches=6, phys_batch=2, phys_seq_len=4, phys_episode_steps=8,
             phys_train_episodes=3, align_batch=3, align_max_bytes=48, log_every=1, ckpt_every=100,
             warmup_steps=1, val_every=0, seed=SEED)
    t.update(over)
    return ModelConfig.preset("tiny", plastic_eta=0.0), TB.TrainConfig.preset("tiny", **t)


def _setup(data_dir: Path, tmp_path: Path, plastic_eta: float = 0.0):
    m, t = _cfgs()
    m = ModelConfig.preset("tiny", plastic_eta=plastic_eta)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    bank = TB.build_training_bank(data_dir, cb)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / "cache", cb)
    return model, bank, batcher


def _log(run: Path) -> list[dict]:
    return [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]


# --------------------------------------------------------------------------- forward and energy

@pytest.mark.parametrize("plastic_eta", [0.0, 0.05])
def test_forward_values_and_initial_energy_equal_the_s11_forward(data_dir: Path, tmp_path: Path, plastic_eta: float):
    model, bank, batcher = _setup(data_dir, tmp_path, plastic_eta)
    batch = batcher.next_batch()
    with torch.no_grad():
        ref = model(batch, memory=bank)
    streams = TP.pc_forward(model, batch, None, bank)
    assert set(streams) == {"text", "phys", "align"}
    for name in ("text", "phys"):
        for a, b in zip(streams[name].out.state.h, ref.state[name].h):
            assert torch.allclose(a, b, atol=1e-6)
    # energy at the forward values: node errors ~0, total = S1.1 objective
    nodes = {s: dict(st.nodes) for s, st in streams.items()}
    terms = TP.energy_terms(model, streams, nodes, include_latent=True)
    for t in terms:
        if t.kind == "node":
            assert float(t.value.detach()) < 1e-8, (t.stream, t.key, float(t.value.detach()))
    assert float(TP.total_energy(terms).detach()) == pytest.approx(float(ref.loss), rel=1e-5)
    losses = TP.s11_losses(terms, model.cfg.n_levels)
    assert set(losses) == set(ref.losses)
    for k, v in ref.losses.items():
        assert float(losses[k]) == pytest.approx(float(v), rel=1e-5, abs=1e-7), k
    # per-position energies add up to the separable part of E
    pos: dict[str, torch.Tensor] = {}
    terms = TP.energy_terms(model, streams, nodes, include_latent=False, pos_energy=pos)
    sep = sum(float(pos[s].sum()) / streams[s].norm for s in streams)
    sep += sum(float(t.energy.detach()) for t in terms if t.kind in ("vc", "bal"))
    assert sep == pytest.approx(float(TP.total_energy(terms).detach()), rel=1e-5)


def test_energy_is_local_in_time(data_dir: Path, tmp_path: Path):
    """Perturbing the nodes at one position changes only that position's
    energy: the previous state is held, so nothing crosses a time step."""
    model, bank, batcher = _setup(data_dir, tmp_path)
    streams = TP.pc_forward(model, batcher.next_batch(), None, bank)
    nodes = {s: {k: v.clone() for k, v in st.nodes.items()} for s, st in streams.items()}
    base: dict[str, torch.Tensor] = {}
    TP.energy_terms(model, streams, nodes, include_latent=False, pos_energy=base)
    g = torch.Generator().manual_seed(SEED)
    for k in nodes["text"]:
        nodes["text"][k][1, 3] += torch.randn(nodes["text"][k].shape[-1], generator=g)
    new: dict[str, torch.Tensor] = {}
    TP.energy_terms(model, streams, nodes, include_latent=False, pos_energy=new)
    diff = (new["text"] - base["text"]).abs()
    assert float(diff[1, 3]) > 1e-3
    diff[1, 3] = 0.0
    assert float(diff.max()) == 0.0
    for s in ("phys", "align"):
        assert torch.equal(new[s], base[s])


# --------------------------------------------------------------------------- locality of the weight update

def test_no_parameter_gets_gradient_from_another_modules_energy(data_dir: Path, tmp_path: Path):
    """Hook test: backpropagate every energy term on its own; the parameter
    hooks that fire must all belong to the term's owner module (so no
    gradient crosses a level or module boundary), and their sum is the
    gradient the trainer uses."""
    model, bank, batcher = _setup(data_dir, tmp_path)
    streams = TP.pc_forward(model, batcher.next_batch(), None, bank)
    model.zero_grad(set_to_none=True)
    res = TP.pc_gradients(model, streams, TP.PCConfig(inference_iters=4, state_lr=0.2), keep_terms=True)
    total = {n: p.grad.clone() for n, p in model.named_parameters() if p.grad is not None}
    owner = {n: LR.param_owner(n, model.cfg) for n, _ in model.named_parameters()}
    fired: set[str] = set()
    handles = [p.register_hook(lambda g, n=n: fired.add(n)) for n, p in model.named_parameters()]
    summed: dict[str, torch.Tensor] = {}
    seen_owners: set[str] = set()
    try:
        for term in res.terms:
            fired.clear()
            model.zero_grad(set_to_none=True)
            term.energy.backward(retain_graph=True)
            owners = {owner[n] for n in fired}
            assert owners <= {term.owner}, (term.stream, term.kind, term.key, term.level, owners)
            seen_owners |= owners
            for n, p in model.named_parameters():
                if p.grad is not None:
                    assert owner[n] == term.owner, n
                    summed[n] = summed.get(n, 0) + p.grad
    finally:
        for h in handles:
            h.remove()
    assert seen_owners == {"input", "level0", "level1", "readout", "head:byte", "head:phys", "head:value",
                           "head:bind"}
    assert set(summed) == set(total)
    for n in total:
        assert torch.allclose(summed[n], total[n], atol=1e-6, rtol=1e-5), n
    # the node values are leaves without gradient: no error reaches them in the weight phase
    for d in res.nodes.values():
        for v in d.values():
            assert not v.requires_grad and v.grad is None
    # a level's own node term touches only that level (explicit cross-level check)
    lvl1 = [t for t in res.terms if t.kind == "node" and t.key == "y1" and t.stream == "text"][0]
    model.zero_grad(set_to_none=True)
    lvl1.energy.backward(retain_graph=True)
    for n, p in model.named_parameters():
        if owner[n] != "level1":
            assert p.grad is None, n
    assert any(p.grad is not None and float(p.grad.abs().sum()) > 0
               for n, p in model.named_parameters() if owner[n] == "level1")


def test_inference_moves_nodes_only(data_dir: Path, tmp_path: Path):
    model, bank, batcher = _setup(data_dir, tmp_path)
    streams = TP.pc_forward(model, batcher.next_batch(), None, bank)
    before = {n: p.detach().clone() for n, p in model.named_parameters()}
    model.zero_grad(set_to_none=True)
    nodes, trace, first, info = TP.infer_nodes(model, streams, 5, 0.2)
    assert len(trace) == 5 and first is not None
    for n, p in model.named_parameters():
        assert p.grad is None, n
        assert torch.equal(p.detach(), before[n]), n
    shift = max(float((nodes[s][k] - st.nodes[k]).abs().max()) for s, st in streams.items() for k in st.nodes)
    assert shift > 0.0


@pytest.mark.parametrize("step_control,lr", [("backtrack", 0.2), ("backtrack", 0.05), ("fixed", 0.0005)])
def test_energy_decreases_over_inference_iterations(data_dir: Path, tmp_path: Path, step_control: str, lr: float):
    model, bank, batcher = _setup(data_dir, tmp_path)
    streams = TP.pc_forward(model, batcher.next_batch(), None, bank)
    model.zero_grad(set_to_none=True)
    res = TP.pc_gradients(model, streams, TP.PCConfig(inference_iters=12, state_lr=lr, step_control=step_control))
    e = res.energy
    assert len(e) == 13
    for a, b in zip(e, e[1:]):
        assert b <= a + 1e-5 * abs(a), e
    assert e[-1] < e[0] - 1e-4, e
    if step_control == "fixed":
        assert res.stats["rejected_steps"] == 0 and res.stats["gamma_mean"] == pytest.approx(lr)


def test_fixed_step_at_registered_values_is_not_stable_and_backtracking_is(data_dir: Path, tmp_path: Path):
    """Documents why ``step_control="backtrack"`` is the default: with the
    registered gamma_inf = 0.2 the fixed step raises the energy at init."""
    model, bank, batcher = _setup(data_dir, tmp_path)
    streams = TP.pc_forward(model, batcher.next_batch(), None, bank)
    fixed = TP.infer_nodes(model, streams, 12, 0.2, "fixed")[1]
    back = TP.infer_nodes(model, streams, 12, 0.2, "backtrack")[1]
    assert max(fixed) > fixed[0] * 1.5
    assert max(back) <= back[0] * (1 + 1e-5)


@pytest.mark.parametrize("dtype", [torch.float16, torch.bfloat16])
def test_initial_node_errors_are_zero_under_amp(data_dir: Path, tmp_path: Path, monkeypatch, dtype):
    """With the forward pass under autocast (CPU fp16 / bf16 autocast stands in
    for CUDA fp16), the initial nodes come from the energy's own float32
    functions, so the node errors start at ~0 and not at the rounding error
    of the low-precision forward (PREREG.md section 2: B's inference and
    energies run in float32)."""
    import contextlib

    model, bank, batcher = _setup(data_dir, tmp_path)
    batch = batcher.next_batch()
    monkeypatch.setattr(TB, "_autocast", lambda device, amp: torch.autocast("cpu", dtype=dtype) if amp
                        else contextlib.nullcontext())
    ref = TP.pc_forward(model, batch, None, bank, amp_on=False)
    streams = TP.pc_forward(model, batch, None, bank, amp_on=True)
    nodes = {s: dict(st.nodes) for s, st in streams.items()}
    for t in TP.energy_terms(model, streams, nodes, include_latent=False):
        if t.kind == "node":
            rms = (2.0 * float(t.value.detach()) * streams[t.stream].norm
                   / max(1, int(streams[t.stream].valid.sum())) / nodes[t.stream][t.key].shape[-1]) ** 0.5
            assert rms < 1e-6, (t.stream, t.key, rms)
    # the held constants come from the autocast pass (they differ from fp32), the nodes are float32
    assert any(not torch.equal(a, b) for s in streams for a, b in zip(streams[s].h_prev, ref[s].h_prev))
    assert all(v.dtype == torch.float32 for d in nodes.values() for v in d.values())


def _owner_cos(model: UnifiedModel, a: dict, b: dict) -> dict[str, float]:
    out = {}
    for o, names in LR.owner_param_names(model).items():
        x = torch.cat([a[n].flatten() for n in names])
        y = torch.cat([b[n].flatten() for n in names])
        if float(y.norm()) > 0:
            out[o] = float(torch.nn.functional.cosine_similarity(x, y, dim=0))
    return out


def _grads(model: UnifiedModel) -> dict[str, torch.Tensor]:
    return {n: (p.grad.detach().clone() if p.grad is not None else torch.zeros_like(p))
            for n, p in model.named_parameters()}


@pytest.mark.parametrize("stream", ["text", "align"])
def test_weight_gradient_near_equilibrium_matches_time_local_backprop(data_dir: Path, tmp_path: Path, stream: str):
    """Credit assignment: near the inference equilibrium the PC weight
    gradient of every owner (input, each level, readout) points like the
    time-local backprop gradient of the same energy (the module functions
    chained with h_{t-1} and TD_l(h_{t-1}) held). A rule in which no task
    error reached the encoders or levels would fail here; so would one whose
    level and input updates ignore the clamped targets (checked directly)."""
    model, bank, batcher = _setup(data_dir, tmp_path)
    batch = {stream: batcher.next_batch()[stream]}
    streams = TP.pc_forward(model, batch, None, bank)
    chained = {}
    for s, st in streams.items():                    # chained module functions, with gradient
        x = TP.input_mu(model, s, st.data)
        nodes, u, ys = {"x": x}, x, []
        for l in range(model.cfg.n_levels):
            y, _ = TP.level_mu(model.core, l, u, st.h_prev[l], st.F_prev[l], st.memory)
            nodes[f"y{l}"] = y
            ys.append(y)
            u = torch.cat([y, (x if l == 0 else ys[l - 1]) - st.pred[l]], dim=-1)
        nodes["r"] = model.core._readout(ys).float()
        chained[s] = nodes
    model.zero_grad(set_to_none=True)
    TP.total_energy(TP.energy_terms(model, streams, chained, include_latent=True)).backward()
    bp = _grads(model)
    pcfg = TP.PCConfig(inference_iters=300, state_lr=0.1)
    model.zero_grad(set_to_none=True)
    TP.pc_gradients(model, streams, pcfg)
    pc = _grads(model)
    cos = _owner_cos(model, pc, bp)
    for o in ("input", "level0", "level1", "readout"):
        assert cos[o] > 0.8, (o, cos)
    # the level and input updates depend on the clamped targets
    st = streams[stream]
    if stream == "text":
        st.data["tgt"] = (st.data["tgt"] + 1) % 256
    else:
        st.data["codes"] = {k: -v for k, v in st.data["codes"].items()}
    model.zero_grad(set_to_none=True)
    TP.pc_gradients(model, streams, TP.PCConfig(inference_iters=20, state_lr=0.1))
    moved = _grads(model)
    model.zero_grad(set_to_none=True)
    if stream == "text":                             # restore the targets and repeat at 20 iterations
        st.data["tgt"] = (st.data["tgt"] - 1) % 256
    else:
        st.data["codes"] = {k: -v for k, v in st.data["codes"].items()}
    TP.pc_gradients(model, streams, TP.PCConfig(inference_iters=20, state_lr=0.1))
    base = _grads(model)
    for o in ("input", "level0", "level1"):
        names = LR.owner_param_names(model)[o]
        d = max(float((moved[n] - base[n]).abs().max()) for n in names)
        assert d > 1e-6, (o, d)


def test_tiny_model_loss_decreases_on_a_toy_pattern():
    torch.manual_seed(SEED)
    cfg = ModelConfig.preset("tiny", plastic_eta=0.0)
    model = UnifiedModel(cfg)
    P, T, B = cfg.patch_bytes, 8, 4
    pattern = b"the cat sat on the mat. "
    rows = [(pattern * 8)[3 * b: 3 * b + (T + 1) * P] for b in range(B)]
    batch = {"text": {"bytes": torch.tensor([list(r) for r in rows], dtype=torch.long),
                      "reset": torch.ones(B, dtype=torch.bool)}}
    opt = TB.make_optimizer(model, TB.TrainConfig(lr=3e-3, weight_decay=0.0))
    pcfg = TP.PCConfig(inference_iters=6, state_lr=0.2)
    first = last = None
    moved = {}
    for i in range(40):
        streams = TP.pc_forward(model, batch, None, None)
        opt.zero_grad(set_to_none=True)
        res = TP.pc_gradients(model, streams, pcfg)
        if i == 0:
            first = float(res.losses["byte_ce"])
            moved = {n: p.detach().clone() for n, p in model.named_parameters()}
        last = float(res.losses["byte_ce"])
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()
    assert last < 0.5 * first, (first, last)
    owners = LR.owner_param_names(model)
    params = dict(model.named_parameters())
    for o in ("input", "level0", "level1", "readout", "head:byte"):
        assert any(not torch.equal(params[n].detach(), moved[n]) for n in owners[o]), o


# --------------------------------------------------------------------------- trainer

def test_trainer_records_rule_pc_in_config_manifest_logs_and_checkpoint(data_dir: Path, tmp_path: Path):
    m, t = _cfgs(steps=3)
    run = tmp_path / "dev-pc"
    pc = {"inference_iters": 3, "state_lr": 0.2}
    summary = TP.train(m, t, data_dir, run, argv=["test"], verbose=False, pc=pc)
    assert summary["status"] == "completed" and summary["step"] == 3 and summary["label"] == LR.DEV_LABEL
    cfg = json.loads((run / "config.json").read_text())
    rc = {"inference_iters": 3, "state_lr": 0.2, "step_control": "backtrack"}
    assert cfg["rule"] == "pc" and cfg["rule_config"] == rc
    assert set(cfg) == {"model", "train", "rule", "rule_config", "label"} and cfg["label"] == LR.DEV_LABEL
    assert _log(run)[0] == {"header": True, "label": LR.DEV_LABEL}           # dev numbers are labelled
    man = json.loads((run / "manifest.json").read_text())
    assert man["rule"] == "pc" and man["rule_config"] == rc and man["config"]["rule"] == "pc"
    assert man["label"] == "dev/smoke, not study" and man["study"] is False and man["freeze_sha256"] is None
    assert man["status"] == "completed" and man["seeds"]["torch"] == SEED and len(man["batch_sha256"]) == 64
    logs = [r for r in _log(run) if "loss" in r]
    assert [r["step"] for r in logs] == [1, 2, 3]
    for r in logs:
        assert r["rule"] == "pc" and {"byte_ce", "latent", "vc", "phys", "value", "bind", "bal"} == set(r["losses"])
        assert "text/bpb" in r["diagnostics"] and len(r["pc"]["energy"]) == 4
        assert r["pc"]["energy_final"] <= r["pc"]["energy_init"] * (1 + 1e-5)
    payload = torch.load(run / "ckpt" / "last.pt", weights_only=False)
    assert payload["rule"] == "pc" and payload["rule_config"] == rc and payload["batch_sha256"] == man["batch_sha256"]
    model, _ = UnifiedModel.load_checkpoint(str(run / "ckpt" / "last.pt"))
    assert model.cfg.name == "tiny"
    # gate G3: the digest is the running sha256 of exactly the batches the loaders give for this seed
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / "cache2", cb)
    d = None
    for _ in range(3):
        d = LR.batch_digest(d, batcher.next_batch())
    assert d == man["batch_sha256"]


def test_resume_equals_uninterrupted_run(data_dir: Path, tmp_path: Path):
    m, t = _cfgs(steps=4)
    pc = {"inference_iters": 3, "state_lr": 0.2}
    full, part = tmp_path / "full", tmp_path / "part"
    TP.train(m, t, data_dir, full, verbose=False, pc=pc)
    first = TP.train(m, t, data_dir, part, stop_after=2, verbose=False, pc=pc)
    assert first["status"] == "interrupted" and first["step"] == 2
    second = TP.train(m, t, data_dir, part, resume="", verbose=False, pc=pc)
    assert second["status"] == "completed" and second["step"] == 4

    def rows(run):
        return [(r["step"], r["loss"], r["losses"], r["lr"], r["grad_norm"], r["pc"]["energy"])
                for r in _log(run) if "loss" in r]

    assert rows(full) == rows(part) and [x[0] for x in rows(full)] == [1, 2, 3, 4]
    pa = torch.load(full / "ckpt" / "last.pt", weights_only=False)
    pb = torch.load(part / "ckpt" / "last.pt", weights_only=False)
    assert pa["step"] == pb["step"] == 4 and pa["batch_sha256"] == pb["batch_sha256"]
    for k in pa["model_state"]:
        assert torch.equal(pa["model_state"][k], pb["model_state"][k]), k
    for k, sa in pa["optimizer"]["state"].items():
        for name, v in sa.items():
            assert torch.equal(torch.as_tensor(v), torch.as_tensor(pb["optimizer"]["state"][k][name]))
    assert pa["loaders"] == pb["loaders"] and pa["scheduler"] == pb["scheduler"]
    for s in ("text", "phys"):
        for x, y in zip(pa["carry_state"][s]["h"], pb["carry_state"][s]["h"]):
            assert torch.equal(x, y)
    ma = json.loads((full / "manifest.json").read_text())
    mb = json.loads((part / "manifest.json").read_text())
    assert ma["batch_sha256"] == mb["batch_sha256"]


def test_hard_rule_refusals(data_dir: Path, tmp_path: Path):
    for seed in (0, 101, 102, 103, 899):
        m, t = _cfgs(seed=seed)
        with pytest.raises(LR.HardRuleError):
            TP.train(m, t, data_dir, tmp_path / f"r{seed}", verbose=False)
        assert not (tmp_path / f"r{seed}").exists()
    m, t = _cfgs()
    s1 = ModelConfig.preset("s1", plastic_eta=0.0)
    with pytest.raises(LR.HardRuleError):
        TP.train(s1, t, data_dir, tmp_path / "s1m", verbose=False)
    renamed = ModelConfig.from_dict({**ModelConfig.preset("s1").to_dict(), "name": "custom"})
    assert LR.is_study_config(renamed, t)
    with pytest.raises(LR.HardRuleError):
        LR.check_hard_rule(m, TB.TrainConfig.preset("s1", seed=SEED))
    with pytest.raises(LR.HardRuleError):   # --study without FREEZE.md
        LR.check_hard_rule(m, t, study=True, freeze_path=tmp_path / "FREEZE.md")
    (tmp_path / "FREEZE.md").write_text("frozen\n")
    with pytest.raises(LR.HardRuleError):   # --study with a dirty tree
        LR.check_hard_rule(m, t, study=True, freeze_path=tmp_path / "FREEZE.md", git={"sha": "x", "dirty": True})
    ok = LR.check_hard_rule(m, t, study=True, freeze_path=tmp_path / "FREEZE.md", git={"sha": "x", "dirty": False})
    assert ok["study"] is True and len(ok["freeze_sha256"]) == 64
    base = ["--data", str(data_dir), "--device", "cpu"]
    assert TP.main(["--config", "tiny", *base, "--out", str(tmp_path / "c0")]) == 2           # default seed 0
    assert TP.main(["--config", "tiny", *base, "--out", str(tmp_path / "c1"), "--seed", "101"]) == 2
    assert TP.main(["--config", "s1", *base, "--out", str(tmp_path / "c2"), "--seed", "900"]) == 2


def test_cli_rule_config_flags_and_resume(data_dir: Path, tmp_path: Path):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"preset": "tiny", "rule": "pc", "rule_config": {"inference_iters": 2, "state_lr": 0.05},
                               "model": {"plastic_eta": 0.0},
                               "train": {"text_batch": 1, "text_seq_patches": 4, "phys_batch": 1, "phys_seq_len": 4,
                                         "phys_episode_steps": 8, "phys_train_episodes": 2, "align_batch": 2,
                                         "align_max_bytes": 32, "warmup_steps": 1, "val_every": 0}}))
    run = tmp_path / "dev-cli"
    base = ["--data", str(data_dir), "--out", str(run), "--device", "cpu"]
    assert TP.main(["--config", str(cfg), *base, "--steps", "2", "--seed", "901", "--log-every", "1",
                    "--state-lr", "0.2"]) == 0
    man = json.loads((run / "manifest.json").read_text())
    assert man["rule_config"] == {"inference_iters": 2, "state_lr": 0.2, "step_control": "backtrack"}
    assert man["seeds"]["text"] == 901 + 11 and man["command"][:3] == ["python", "-m", "ucm.train.train_pc"]
    assert TP.main([*base, "--resume", "--steps", "3"]) == 0
    man = json.loads((run / "manifest.json").read_text())
    assert man["final"]["step"] == 3 and man["resumed_from"] and man["status"] == "completed"
    assert man["rule_config"]["state_lr"] == 0.2           # kept from the checkpoint
    assert TP.main([*base]) == 2                            # no --config and no --resume
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"preset": "tiny", "rule": "ff"}))
    assert TP.main(["--config", str(bad), *base, "--seed", "900"]) == 2
    assert TP.main(["--config", "tiny", *base, "--seed", "900", "--inference-iters", "-1"]) == 2
    # a backprop checkpoint is not resumed by the PC trainer
    bp_run = tmp_path / "bp"
    m, t = _cfgs(steps=1)
    TB.train(m, t, data_dir, bp_run, verbose=False)
    assert TP.main(["--data", str(data_dir), "--out", str(bp_run), "--resume"]) == 2
    with pytest.raises(ValueError, match="rule"):
        TP.train(m, t, data_dir, bp_run, resume="", verbose=False)


def test_pc_config_validation():
    assert TP.PCConfig().to_dict() == {"inference_iters": 8, "state_lr": 0.1, "step_control": "backtrack"}
    assert TP.PCConfig.from_dict({"inference_iters": 0}).inference_iters == 0
    for bad in ({"inference_iters": -1}, {"state_lr": 0.0}, {"state_lr": float("nan")},
                {"step_control": "adam"}, {"theta": 1.0}):
        with pytest.raises(ValueError):
            TP.PCConfig.from_dict(bad)
