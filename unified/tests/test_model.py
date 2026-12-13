"""Tests of the Stage 1.1 model (ucm.model): scan, core equivalences, router,
plastic layer, memory reader, encoders, heads, losses, sessions and
checkpoints. Everything runs on CPU in float32 with the "tiny" preset (or
smaller hand-made configs) and synthetic inputs; no network, no data dir."""

from __future__ import annotations

import math

import pytest
import torch

from ucm import hv
from ucm.memory import AssociativeMemory
from ucm.model import losses as L
from ucm.model.config import PRESETS, ModelConfig
from ucm.model.core import (CoreState, MemoryBank, MemoryReader, PlasticLayer, PredictiveCore,
                            _hold_inactive, linear_scan, linear_scan_sequential)
from ucm.model.encoders import PAD_BYTE, PhysicsEncoder, bytes_to_patches
from ucm.model.model import CHECKPOINT_FORMAT, UnifiedModel

K_TINY = PRESETS["tiny"]["hv_dim"]


@pytest.fixture(autouse=True, scope="module")
def _one_thread():
    """Tiny tensors run fastest single-threaded and are then insensitive to
    other processes on the machine; the previous setting is restored."""
    old = torch.get_num_threads()
    torch.set_num_threads(1)
    yield
    torch.set_num_threads(old)


# --------------------------------------------------------------------------- helpers

def tiny_cfg(**kw) -> ModelConfig:
    return ModelConfig.preset("tiny", **kw)


def rand_bank(n: int, K: int, seed: int = 0, id_offset: int = 100) -> MemoryBank:
    g = torch.Generator().manual_seed(seed)
    keys = torch.randn(n, K, generator=g).sign()
    vals = torch.randn(n, K, generator=g).sign()
    return MemoryBank(keys, vals, torch.arange(n) + id_offset)


def make_core(seed: int = 0, **kw) -> PredictiveCore:
    """Tiny core in eval mode with non-zero W_slow and W_o (both init 0), so
    the plastic layer and the memory read actually contribute."""
    torch.manual_seed(seed)
    core = PredictiveCore(tiny_cfg(**kw)).eval()
    with torch.no_grad():
        for lv in core.levels:
            if lv.plastic is not None:
                lv.plastic.W_slow.normal_(0.0, 0.3)
        core.reader.W_o.weight.normal_(0.0, 0.1)
    return core


def phys_inputs(B: int, T: int, N: int = 6, seed: int = 0):
    g = torch.Generator().manual_seed(seed)
    mask = torch.zeros(B, N, dtype=torch.bool)
    for b in range(B):
        mask[b, : 2 + b % 3] = True
    box = torch.tensor([[4.0, 3.0], [5.0, 5.0], [3.0, 6.0]])[:B % 3 or 3].repeat(B, 1)[:B]
    pos = torch.rand(B, T + 1, N, 2, generator=g) * box[:, None, None, :]
    vel = torch.randn(B, T + 1, N, 2, generator=g)
    obs = torch.cat([pos, vel], dim=-1) * mask[:, None, :, None]
    params = {"radius": torch.full((B, N), 0.2), "mass": torch.rand(B, N, generator=g) + 0.5, "box": box,
              "gravity": torch.full((B,), 9.81), "restitution": torch.full((B,), 0.9),
              "friction": torch.full((B,), 0.1), "dt": torch.full((B,), 0.02)}
    actions = torch.tensor([-1.0, 0.0, 0.0]).repeat(B, T, 1)
    actions[0, min(2, T - 1)] = torch.tensor([1.0, 0.5, -0.3])
    return obs, mask, params, actions


def mixed_batch(cfg: ModelConfig, B: int = 2, T: int = 6, seed: int = 0) -> dict:
    g = torch.Generator().manual_seed(seed)
    P, K = cfg.patch_bytes, cfg.hv_dim
    obs, mask, params, actions = phys_inputs(B, T, cfg.max_balls, seed)
    patches, n = bytes_to_patches(["Paris is the capital of France.", "Who?"][:B], P, 64)
    codes = {f"{s}_code": torch.randn(B, K, generator=g).sign() for s in ("s", "r1", "r2", "o")}
    return {
        "text": {"bytes": torch.randint(0, 256, (B, (T + 1) * P), generator=g),
                 "reset": torch.tensor([True, False][:B])},
        "phys": {"obs": obs, "mask": mask, "actions": actions, "params": params,
                 "value_target": torch.randn(B, T, generator=g), "valid": torch.ones(B, T, dtype=torch.bool),
                 "reset": torch.ones(B, dtype=torch.bool)},
        "align": {"patches": patches, "n_patches": n, **codes, "o_mask": torch.tensor([1.0, 0.0][:B]),
                  "fact_code": torch.randn(B, K, generator=g).sign(), "fact_mask": torch.tensor([1.0, 0.0][:B]),
                  "kind": ["sentence", "question1"][:B]},
    }


# --------------------------------------------------------------------------- config

def test_config_roundtrip_and_validation():
    for name in ("tiny", "smoke", "s1"):
        cfg = ModelConfig.preset(name)
        assert ModelConfig.from_dict(cfg.to_dict()) == cfg
        assert cfg.hidden_size == cfg.n_columns * cfg.column_width
        assert cfg.mem_level == cfg.n_levels // 2
        assert cfg.level_input_dim(0) == cfg.d_model
        assert cfg.level_input_dim(1) == cfg.hidden_size + cfg.d_model
        assert cfg.target_dim(0) == cfg.d_model and cfg.target_dim(1) == cfg.hidden_size
    assert isinstance(ModelConfig.from_dict({"phys_obs_scale": [1, 2, 3, 4]}).phys_obs_scale, tuple)
    with pytest.raises(ValueError):
        ModelConfig.preset("huge")
    with pytest.raises(ValueError):
        ModelConfig.from_dict({"no_such_field": 1})
    for bad in (dict(n_levels=1), dict(top_k_columns=5), dict(d_model=66), dict(plastic_lambda=0.0),
                dict(hv_kind="x"), dict(patch_decoder="x"), dict(memory_level=2), dict(lambda_vc=-1.0)):
        with pytest.raises(ValueError):
            tiny_cfg(**bad)


def test_preset_parameter_budgets():
    budgets = {"tiny": (0, 200_000), "smoke": (1_000_000, 2_000_000), "s1": (8_000_000, 12_000_000)}
    for name, (lo, hi) in budgets.items():
        torch.manual_seed(0)
        n = UnifiedModel(ModelConfig.preset(name)).num_parameters()
        assert lo <= n < hi, (name, n)


# --------------------------------------------------------------------------- scan

@pytest.mark.parametrize("T", [1, 7, 64, 1000])
def test_linear_scan_equals_sequential(T):
    g = torch.Generator().manual_seed(T)
    B, H = 3, 8
    a = torch.rand(B, T, H, generator=g)
    v = torch.randn(B, T, H, generator=g)
    a[1] = 1.0                      # a row with a = 1 and v = 0: state carried unchanged
    v[1] = 0.0
    h0 = torch.randn(B, H, generator=g)
    for init in (None, h0):
        fast = linear_scan(a, v, init)
        ref = linear_scan_sequential(a, v, init)
        assert fast.dtype == torch.float32 and fast.shape == (B, T, H)
        assert torch.allclose(fast, ref, atol=1e-5, rtol=0)
    assert torch.equal(linear_scan(a, v, h0)[1], h0[1].expand(T, H))


def test_linear_scan_gradcheck():
    g = torch.Generator().manual_seed(0)
    a = torch.rand(2, 5, 3, generator=g, dtype=torch.float64).requires_grad_()
    v = torch.randn(2, 5, 3, generator=g, dtype=torch.float64).requires_grad_()
    h0 = torch.randn(2, 3, generator=g, dtype=torch.float64).requires_grad_()
    assert torch.autograd.gradcheck(lambda a, v, h0: linear_scan(a, v, h0, chunk=2), (a, v, h0))
    assert torch.autograd.gradcheck(lambda a, v, h0: linear_scan(a, v, h0, chunk=8), (a, v, h0))


# --------------------------------------------------------------------------- core equivalences

def _compare_forward_step(core: PredictiveCore, x: torch.Tensor, bank, gain: float):
    with torch.no_grad():
        out = core(x, memory=bank, moment_gain=gain)
        st = core.init_state(x.shape[0])
        steps = []
        for t in range(x.shape[1]):
            st, so = core.step(st, x[:, t], memory=bank, moment_gain=gain)
            steps.append(so)
    tol = dict(atol=1e-4, rtol=0)
    L_ = core.cfg.n_levels
    assert torch.allclose(torch.stack([s.readout for s in steps], 1), out.readout, **tol)
    for l in range(L_):
        for name in ("y", "pred", "err", "gates", "router_probs", "target"):
            seq = torch.stack([getattr(s, name)[l] for s in steps], 1)
            assert torch.allclose(seq, getattr(out, name)[l], **tol), (name, l)
        assert torch.allclose(st.h[l], out.state.h[l], **tol)
        assert torch.allclose(st.F[l], out.state.F[l], **tol)
    assert torch.equal(torch.stack([s.moments for s in steps], 1), out.moments)
    assert torch.allclose(torch.stack([s.surprise for s in steps], 1), out.surprise, **tol)
    assert torch.allclose(torch.stack([s.plastic_norm for s in steps], 1), out.plastic_norm, **tol)
    assert torch.equal(torch.stack([s.mem_ids for s in steps], 1), out.mem_ids)
    assert torch.allclose(torch.stack([s.mem_weights for s in steps], 1), out.mem_weights, **tol)
    assert torch.equal(st.steps, out.state.steps)
    return out


@pytest.mark.parametrize("gain", [0.0, 3.0])
def test_core_forward_equals_step(gain):
    core = make_core(moment_threshold=1.0)
    bank = rand_bank(12, K_TINY)
    x = torch.randn(3, 10, core.cfg.d_model, generator=torch.Generator().manual_seed(1))
    out = _compare_forward_step(core, x, bank, gain)
    assert out.moments.any() and not out.moments.all()      # gain actually matters on some steps
    assert out.plastic_norm.max() > 0                        # fast weights moved
    assert (out.mem_ids >= 100).all()                        # bank ids, top-k filled


def test_core_moment_gain_changes_fast_weights():
    core = make_core(moment_threshold=1.0)
    x = torch.randn(2, 10, core.cfg.d_model, generator=torch.Generator().manual_seed(1))
    with torch.no_grad():
        a = core(x, moment_gain=0.0).state.F
        b = core(x, moment_gain=3.0).state.F
    assert any(not torch.allclose(fa, fb) for fa, fb in zip(a, b))


def test_core_forward_in_two_chunks():
    core = make_core()
    bank = rand_bank(8, K_TINY)
    x = torch.randn(2, 12, core.cfg.d_model, generator=torch.Generator().manual_seed(2))
    with torch.no_grad():
        full = core(x, memory=bank)
        first = core(x[:, :6], memory=bank)
        second = core(x[:, 6:], state=first.state, memory=bank)
    tol = dict(atol=1e-4, rtol=0)
    assert torch.allclose(torch.cat([first.readout, second.readout], 1), full.readout, **tol)
    for l in range(core.cfg.n_levels):
        assert torch.allclose(torch.cat([first.y[l], second.y[l]], 1), full.y[l], **tol)
        assert torch.allclose(second.state.h[l], full.state.h[l], **tol)
        assert torch.allclose(second.state.F[l], full.state.F[l], **tol)
    assert torch.equal(torch.cat([first.moments, second.moments], 1), full.moments)
    assert torch.equal(second.state.steps, torch.full((2,), 12))


def test_core_state_helpers():
    cfg = tiny_cfg()
    st = CoreState.zeros(cfg, 3)
    st = CoreState(h=[t + 1 for t in st.h], F=[t + 2 for t in st.F], steps=st.steps + 5)
    r = st.reset_rows(torch.tensor([True, False, True]))
    assert r.h[0][0].abs().sum() == 0 and r.h[0][1].eq(1).all() and r.F[1][2].abs().sum() == 0
    assert r.steps.tolist() == [0, 5, 0]
    back = CoreState.from_state_dict(st.state_dict())
    assert all(torch.equal(a, b) for a, b in zip(back.h + back.F, st.h + st.F))
    assert len(CoreState.zeros(tiny_cfg(plastic=False), 2).F) == 0


# --------------------------------------------------------------------------- router

def test_router_topk_exact_and_ties():
    cfg = tiny_cfg(n_columns=8, top_k_columns=3, d_model=64)
    core = PredictiveCore(cfg)
    router = core.levels[0].router
    u = torch.randn(5, 7, 64)
    gates, probs = router(u)
    assert ((gates > 0).sum(-1) == 3).all()
    assert torch.allclose(gates.sum(-1), torch.ones(5, 7))
    assert torch.allclose(probs.sum(-1), torch.ones(5, 7))
    top = probs.topk(3, dim=-1).indices
    assert torch.equal(torch.zeros_like(gates, dtype=torch.bool).scatter(-1, top, True), gates > 0)
    with torch.no_grad():                    # all-equal probabilities: lowest indices win
        router.W_r.weight.zero_()
        router.W_r.bias.zero_()
    gates, _ = router(u)
    assert (gates[..., :3] > 0).all() and (gates[..., 3:] == 0).all()


def test_inactive_columns_keep_state_bit_identical():
    core = make_core()
    cfg = core.cfg
    C = cfg.column_width
    bank = rand_bank(6, K_TINY)
    x = torch.randn(2, 9, cfg.d_model, generator=torch.Generator().manual_seed(3))
    # step mode: h and F of inactive columns are bit-identical to the previous step
    st = core.init_state(2)
    with torch.no_grad():
        st, _ = core.step(st, x[:, 0], memory=bank)
        n_checked = 0
        for t in range(1, 9):
            prev = st
            st, so = core.step(prev, x[:, t], memory=bank)
            for l in range(cfg.n_levels):
                inactive = so.gates[l] == 0                                    # [B, M]
                assert (~inactive).sum(-1).eq(cfg.top_k_columns).all()
                for b, c in inactive.nonzero().tolist():
                    assert torch.equal(st.h[l][b, c * C:(c + 1) * C], prev.h[l][b, c * C:(c + 1) * C])
                    assert torch.equal(st.F[l][b, c], prev.F[l][b, c])
                    n_checked += 1
    assert n_checked > 0
    # forward mode: the scanned states of inactive columns equal the previous step exactly
    level = core.levels[0]
    with torch.no_grad():
        g = level.gates(x)
        h0 = torch.randn(2, cfg.hidden_size)
        h = _hold_inactive(linear_scan(g["a"], g["v"], h0), h0, g["active"], C)
        full = torch.cat([h0[:, None], h], 1)
        for b, t, c in (~g["active"]).nonzero().tolist():
            assert torch.equal(full[b, t + 1, c * C:(c + 1) * C], full[b, t, c * C:(c + 1) * C])


def test_router_balance_loss():
    M = 4
    probs = torch.full((2, 8, M), 1.0 / M, requires_grad=True)
    gates = torch.zeros(2, 8, M)
    gates[..., 0], gates[..., 1] = 0.5, 0.5
    gates[1, :, :] = 0.0
    gates[1, :, 2], gates[1, :, 3] = 0.5, 0.5
    bal = L.router_balance(probs, gates)
    assert abs(float(bal.detach()) - 1.0) < 1e-6                 # balanced selections, uniform probs
    skew_p = torch.zeros(2, 8, M)
    skew_p[..., 0] = 1.0
    skew_g = torch.zeros(2, 8, M)
    skew_g[..., 0] = 1.0
    assert abs(float(L.router_balance(skew_p, skew_g)) - M) < 1e-6   # everything on one column
    bal.backward()
    assert probs.grad is not None and probs.grad.abs().sum() > 0
    valid = torch.zeros(2, 8, dtype=torch.bool)
    assert float(L.router_balance(probs, gates, valid).detach()) == 0.0


# --------------------------------------------------------------------------- plastic layer

def _plastic(bound=1.0, lam=0.9, eta=0.5, M=2, C=4):
    cfg = tiny_cfg(n_columns=M, column_width=C, d_model=8, plastic_bound=bound, plastic_lambda=lam,
                   plastic_eta=eta)
    torch.manual_seed(0)
    layer = PlasticLayer(cfg)
    with torch.no_grad():
        layer.W_slow.normal_(0.0, 0.5)
    return layer, M, C


def test_plastic_bound_decay_and_modulator():
    layer, M, C = _plastic(bound=0.7, eta=5.0)
    B = 3
    g = torch.Generator().manual_seed(0)
    active = torch.ones(B, M, dtype=torch.bool)
    F = torch.zeros(B, M, C, C)
    for _ in range(20):                                        # bound holds under strong updates
        _, F = layer.step(torch.randn(B, M * C, generator=g), F, torch.ones(B), active)
        assert (F.flatten(-2).norm(dim=-1) <= 0.7 + 1e-5).all()
    assert F.flatten(-2).norm(dim=-1).max() > 0.6
    norms = []
    for _ in range(60):                                        # m = 0: pure decay lambda^t -> 0
        Fn = layer.step(torch.randn(B, M * C, generator=g), F, torch.zeros(B), active)[1]
        assert torch.allclose(Fn, 0.9 * F, atol=1e-7)
        F = Fn
        norms.append(float(F.norm()))
    assert norms[-1] < 1e-2 * norms[0]
    # the modulator scales the update linearly (below the bound)
    layer2, _, _ = _plastic(bound=100.0, eta=0.1)
    pre = torch.randn(B, M * C, generator=g)
    F0 = torch.zeros(B, M, C, C)
    _, F_half = layer2.step(pre, F0, torch.full((B,), 0.5), active)
    _, F_one = layer2.step(pre, F0, torch.full((B,), 1.0), active)
    assert F_half.abs().sum() > 0
    assert torch.allclose(F_one, 2.0 * F_half, atol=1e-6)
    # inactive columns: F unchanged, no decay
    act = torch.tensor([[True, False]] * B)
    F1 = torch.randn(B, M, C, C, generator=g) * 0.1
    _, F2 = layer2.step(pre, F1, torch.ones(B), act)
    assert torch.equal(F2[:, 1], F1[:, 1]) and not torch.equal(F2[:, 0], F1[:, 0])


def test_plastic_forward_matches_steps_with_gradients():
    layer, M, C = _plastic(bound=1.0, eta=0.5)
    B, T = 2, 7
    g = torch.Generator().manual_seed(1)
    pre = torch.randn(B, T, M * C, generator=g)
    m = torch.rand(B, T, generator=g)
    active = torch.rand(B, T, M, generator=g) > 0.3
    F0 = torch.randn(B, M, C, C, generator=g) * 0.1
    w = torch.randn(B, T, M * C, generator=g)

    p1 = pre.clone().requires_grad_()
    post, FT, norms = layer(p1, F0, m, active)
    (post * w).sum().backward()
    g_pre1, g_W1 = p1.grad.clone(), layer.W_slow.grad.clone()
    layer.W_slow.grad = None

    p2 = pre.clone().requires_grad_()
    F = F0
    posts = []
    for t in range(T):
        pt, F = layer.step(p2[:, t], F, m[:, t], active[:, t])
        posts.append(pt)
    (torch.stack(posts, 1) * w).sum().backward()
    assert torch.allclose(post, torch.stack(posts, 1), atol=1e-6)
    assert torch.allclose(FT, F, atol=1e-6)
    assert torch.allclose(norms[:, -1], F.flatten(-2).norm(dim=-1).mean(-1), atol=1e-6)
    assert torch.allclose(g_pre1, p2.grad, atol=1e-5)          # grad to pre through W_slow + F
    assert torch.allclose(g_W1, layer.W_slow.grad, atol=1e-5)


# --------------------------------------------------------------------------- memory

def test_memory_reader_gradients_and_fixed_codes():
    cfg = tiny_cfg()
    torch.manual_seed(0)
    reader = MemoryReader(cfg)
    with torch.no_grad():
        reader.W_o.weight.normal_(0.0, 0.1)
    bank = rand_bank(30, K_TINY, id_offset=7)
    keys0, vals0 = bank.keys.clone(), bank.values.clone()
    h = torch.randn(4, 5, cfg.hidden_size, requires_grad=True)
    r, info = reader(h, bank)
    assert r.shape == (4, 5, cfg.hidden_size) and info["ids"].shape == (4, 5, cfg.memory_top_k)
    (r ** 2).sum().backward()
    assert reader.W_q.weight.grad.abs().sum() > 0
    assert reader.W_o.weight.grad.abs().sum() > 0
    assert h.grad.abs().sum() > 0
    assert not bank.keys.requires_grad and not bank.values.requires_grad
    assert torch.equal(bank.keys, keys0) and torch.equal(bank.values, vals0)
    # ids are the true top-k by cosine of q = W_q h
    with torch.no_grad():
        q = h.reshape(-1, cfg.hidden_size) @ reader.W_q.weight.T
        sims = hv.similarity_matrix(q, bank.keys)
        top = sims.topk(cfg.memory_top_k, dim=-1)
    assert torch.equal(info["ids"].reshape(-1, cfg.memory_top_k), top.indices + 7)
    assert torch.allclose(info["top_sim"].reshape(-1), top.values[:, 0], atol=1e-5)
    assert torch.allclose(info["weights"].sum(-1), torch.ones(4, 5))
    # chunked scoring gives the same read
    reader.chunk = 7
    r2, info2 = reader(h, bank)
    assert torch.equal(info2["ids"], info["ids"]) and torch.allclose(r2, r, atol=1e-6)
    # empty or missing bank: zeros, ids -1
    for b in (None, MemoryBank.empty(K_TINY)):
        r0, i0 = reader(h, b)
        assert r0.abs().sum() == 0 and (i0["ids"] == -1).all() and i0["weights"].abs().sum() == 0
    # fewer entries than k
    r3, i3 = reader(h, rand_bank(2, K_TINY))
    assert (i3["ids"][..., 2:] == -1).all() and (i3["ids"][..., :2] >= 0).all()


def test_memory_bank_from_memory_uses_read_gate():
    mem = AssociativeMemory(dim=K_TINY, kind="bipolar")
    cb = hv.Codebook("test", K_TINY)
    ids = [mem.write(cb.get(f"k{i}"), cb.get(f"v{i}"), label=f"e{i}") for i in range(5)]
    mem.retract(ids[1])
    mem.edit(ids[2], state="quarantined")
    mem.edit(ids[3], state="candidate")
    bank = MemoryBank.from_memory(mem)
    assert bank.ids.tolist() == [ids[0], ids[4]]
    assert torch.equal(bank.keys[1], cb.get("k4")) and torch.equal(bank.values[0], cb.get("v0"))
    assert MemoryBank.from_memory(mem, include_candidates=True).ids.tolist() == [ids[0], ids[3], ids[4]]
    assert len(MemoryBank.from_memory(mem, min_mean=0.9)) == 0
    mem.close()


# --------------------------------------------------------------------------- encoders / heads

def test_bytes_to_patches_padding_and_lengths():
    patches, n = bytes_to_patches(["abcdef", "", "abcd", b"\xff"], 4)
    assert patches.shape == (4, 2, 4) and patches.dtype == torch.long
    assert n.tolist() == [2, 1, 1, 1]
    assert bytes(patches[0].flatten().tolist()) == b"abcdef" + bytes([PAD_BYTE] * 2)
    assert patches[1].eq(PAD_BYTE).all() and patches[3, 0, 0] == 255
    p2, n2 = bytes_to_patches(["abcdefghij"], 4, max_bytes=9)       # rounded down to 8 bytes
    assert p2.shape == (1, 2, 4) and n2.tolist() == [2]
    p3, _ = bytes_to_patches(["é"], 4)                               # UTF-8: 2 bytes
    assert p3[0, 0, :2].tolist() == [0xC3, 0xA9]


def test_physics_encoder_permutation_invariant_and_ignores_padding():
    cfg = tiny_cfg()
    torch.manual_seed(0)
    enc = PhysicsEncoder(cfg)
    obs, mask, params, _ = phys_inputs(2, 3, cfg.max_balls)
    mask = torch.tensor([[1, 1, 1, 0, 0, 0], [1, 1, 1, 1, 0, 0]], dtype=torch.bool)
    out = enc(obs, mask, params)
    perm = torch.tensor([2, 0, 1, 3, 5, 4])
    params_p = dict(params, radius=params["radius"][:, perm], mass=params["mass"][:, perm])
    out_p = enc(obs[:, :, perm], mask[:, perm], params_p)
    assert torch.allclose(out, out_p, atol=1e-5)
    junk = obs.clone()
    junk[0, :, 3:] = 123.0                                            # padded balls of row 0
    junk_params = dict(params, mass=params["mass"].clone())
    junk_params["mass"][0, 3:] = 99.0
    assert torch.allclose(enc(junk, mask, junk_params)[0], out[0], atol=1e-6)
    empty = enc(obs, torch.zeros_like(mask), params)
    assert torch.isfinite(empty).all()


def test_byte_head_causal_and_generate():
    torch.manual_seed(0)
    m = UnifiedModel(tiny_cfg())
    head = m.byte_head
    readout = torch.randn(3, 5, m.cfg.d_model)
    tgt = torch.randint(0, 256, (3, 5, 4))
    logits = head(readout, tgt)
    assert logits.shape == (3, 5, 4, 256) and logits.dtype == torch.float32
    tgt2 = tgt.clone()
    tgt2[..., 2] = (tgt2[..., 2] + 1) % 256                            # changing byte 2 ...
    logits2 = head(readout, tgt2)
    assert torch.equal(logits[..., :3, :], logits2[..., :3, :])       # ... never changes bytes 0..2
    assert not torch.allclose(logits[..., 3, :], logits2[..., 3, :])
    out = head.generate(readout[:, 0])
    assert out.shape == (3, 4) and torch.equal(out, head.generate(readout[:, 0]))


# --------------------------------------------------------------------------- full model

def test_tiny_mixed_batch_forward_backward():
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg)
    batch = mixed_batch(cfg)
    out = model(batch, memory=rand_bank(16, K_TINY))
    assert set(out.losses) == set(L.LOSS_KEYS)
    assert all(torch.isfinite(v) and v.dtype == torch.float32 for v in out.losses.values())
    assert torch.isfinite(out.loss)
    out.loss.backward()
    grads = [p.grad for p in model.parameters() if p.grad is not None]
    assert grads and all(torch.isfinite(g).all() for g in grads)
    assert set(out.state) == {"text", "phys"}
    assert out.moments["text"].shape == (2, 6, cfg.n_levels, cfg.n_columns)
    d = out.diagnostics
    for key in ("text/bpb", "text/mem_top_sim", "text/mem_weight_entropy", "phys/pos_rmse_m",
                "phys/vel_rmse_mps", "phys/value_rmse_m", "align/bind_cos_s", "align/bind_cos_r1",
                "align/bind_cos_o"):
        assert key in d and math.isfinite(d[key]), key
    for stream in ("text", "phys", "align"):
        for l in range(cfg.n_levels):
            for name in ("router_entropy", "column_usage_max", "moment_rate", "surprise", "latent_mse",
                         "plastic_F_norm", "y_std_min"):
                assert math.isfinite(d[f"{stream}/{name}/l{l}"])
    # a single stream gives only its own loss terms
    only = model({"phys": batch["phys"]})
    assert set(only.losses) == {"phys", "value", "latent", "vc", "bal"}


def test_text_nll_equals_forward_byte_ce():
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    bank = rand_bank(8, K_TINY)
    byts = torch.randint(0, 256, (2, 9 * cfg.patch_bytes), generator=torch.Generator().manual_seed(0))
    with torch.no_grad():
        out = model({"text": {"bytes": byts, "reset": torch.zeros(2, dtype=torch.bool)}}, memory=bank)
    nll, nb, st = model.text_nll(byts, None, memory=bank)
    assert nb.tolist() == [8 * cfg.patch_bytes] * 2
    assert abs(float(nll.sum() / nb.sum()) - float(out.losses["byte_ce"])) < 1e-5
    assert torch.allclose(st.h[0], out.state["text"].h[0], atol=1e-6)


def test_session_step_matches_forward_and_read_text():
    cfg = tiny_cfg(moment_threshold=1.0)
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    with torch.no_grad():
        for lv in model.core.levels:
            lv.plastic.W_slow.normal_(0.0, 0.3)
    patches, _ = bytes_to_patches(["the cat sat on the mat. the cat sat."], cfg.patch_bytes)
    gain = 2.0
    with torch.no_grad():
        ref = model.core(model._text_x(patches), moment_gain=gain)
    sess = model.new_session(1, moment_gain=gain, session_id="s")
    readouts = [model.step(sess, {"patch": patches[:, t]}).readout for t in range(patches.shape[1])]
    assert torch.allclose(torch.stack(readouts, 1), ref.readout, atol=1e-4)
    assert all(torch.allclose(a, b, atol=1e-4) for a, b in zip(sess.core.F, ref.state.F))
    assert sess.steps == patches.shape[1] and sess.calls == patches.shape[1]
    n_events = int(ref.moments.any(-1).sum())
    assert len(sess.moment_log) == n_events > 0
    ev = sess.moment_log[0]
    assert set(ev) == {"step", "row", "level", "columns", "col_err"} and all(c > 1.0 for c in ev["col_err"])
    # read_text continues the same session; fast weights persist until reset
    res = model.read_text(sess, "the cat sat on the mat.")
    assert res["n_bytes"] == len("the cat sat on the mat.") - cfg.patch_bytes
    assert math.isfinite(res["bpb"]) and sess.calls == patches.shape[1] + 1
    assert any(f.abs().sum() > 0 for f in sess.core.F)
    sess.reset_fast_weights()
    assert all(f.abs().sum() == 0 for f in sess.core.F) and any(h.abs().sum() > 0 for h in sess.core.h)
    sess.reset()
    assert sess.steps == 0 and not sess.moment_log and all(h.abs().sum() == 0 for h in sess.core.h)
    # fact and physics steps
    model.step(sess, {"fact": torch.randn(1, cfg.hv_dim).sign()})
    obs, mask, params, actions = phys_inputs(1, 1, cfg.max_balls)
    so = model.step(sess, {"obs": obs[:, 0], "mask": mask, "params": params, "action": actions[:, 0]})
    assert so.readout.shape == (1, cfg.d_model)


def test_rollout_parse_and_encode_shapes():
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    obs, mask, params, actions = phys_inputs(2, 4, cfg.max_balls)
    roll = model.rollout_physics(obs[:, :3], torch.cat([actions, actions], 1), mask, params, horizon=5)
    assert roll.shape == (2, 6, cfg.max_balls, 4)
    assert torch.equal(roll[:, 0], obs[:, 2])
    assert (roll[~mask[:, None, :].expand(2, 6, -1)] == 0).all()
    codes = model.parse_codes(["Where is Paris?", "Who wrote Hamlet and what is its capital?"])
    assert set(codes) == {"s", "r1", "r2", "o"}
    assert all(v.shape == (2, cfg.hv_dim) and v.device.type == "cpu" for v in codes.values())
    # padding never changes a sentence representation
    a = model.encode_sentences(["Where is Paris?"])
    b = model.encode_sentences(["Where is Paris?", "x" * 100])
    assert torch.allclose(a[0], b[0], atol=1e-5)


def test_same_seed_same_init_and_outputs():
    cfg = tiny_cfg()
    torch.manual_seed(5)
    m1 = UnifiedModel(cfg)
    torch.manual_seed(5)
    m2 = UnifiedModel(cfg)
    for (n1, p1), (n2, p2) in zip(m1.state_dict().items(), m2.state_dict().items()):
        assert n1 == n2 and torch.equal(p1, p2)
    batch = mixed_batch(cfg)
    o1, o2 = m1(batch), m2(batch)
    assert all(torch.equal(o1.losses[k], o2.losses[k]) for k in o1.losses)
    torch.manual_seed(6)
    m3 = UnifiedModel(cfg)
    assert not torch.equal(m3.core.levels[0].W_x.weight, m1.core.levels[0].W_x.weight)


def test_parameter_groups_cover_all_parameters():
    torch.manual_seed(0)
    model = UnifiedModel(tiny_cfg())
    groups = model.parameter_groups(0.1)
    ids = [id(p) for g in groups for p in g["params"]]
    assert len(ids) == len(set(ids)) == len(list(model.parameters()))
    decay = {id(p) for p in groups[0]["params"]}
    assert id(model.core.levels[0].W_x.weight) in decay and id(model.core.levels[0].W_x.bias) not in decay
    assert id(model.byte_enc.embed.weight) not in decay and id(model.modality.table) not in decay


def test_checkpoint_roundtrip(tmp_path):
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    with torch.no_grad():
        for lv in model.core.levels:
            lv.plastic.W_slow.normal_(0.0, 0.3)
    path = tmp_path / "ck" / "last.pt"
    model.save_checkpoint(str(path), step=7, note="x")
    assert sorted(p.name for p in path.parent.iterdir()) == ["last.pt"]       # no temp file left
    loaded, payload = UnifiedModel.load_checkpoint(str(path))
    assert payload["format"] == CHECKPOINT_FORMAT and payload["step"] == 7
    assert payload["model_config"] == cfg.to_dict()
    loaded.eval()
    batch = mixed_batch(cfg)
    bank = rand_bank(8, K_TINY)
    with torch.no_grad():
        o1, o2 = model(batch, memory=bank), loaded(batch, memory=bank)
    assert all(torch.equal(o1.losses[k], o2.losses[k]) for k in o1.losses)
    with pytest.raises(ValueError):
        model.save_checkpoint(str(path), model_state={})
    bad = dict(payload, format_version=99)
    torch.save(bad, tmp_path / "newer.pt")
    with pytest.raises(ValueError):
        UnifiedModel.load_checkpoint(str(tmp_path / "newer.pt"))
    torch.save({"format": "other"}, tmp_path / "other.pt")
    with pytest.raises(ValueError):
        UnifiedModel.load_checkpoint(str(tmp_path / "other.pt"))


def test_loss_decreases_on_repeating_bytes():
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg)
    opt = torch.optim.AdamW(model.parameter_groups(0.0), lr=3e-3)
    pattern = b"abcdefgh" * 40
    T = 15
    nbytes = (T + 1) * cfg.patch_bytes
    rows = torch.tensor([list(pattern[o:o + nbytes]) for o in (0, 3)], dtype=torch.long)
    batch = {"text": {"bytes": rows, "reset": torch.ones(2, dtype=torch.bool)}}
    first = last = None
    for _ in range(30):
        out = model(batch, with_diagnostics=False)
        opt.zero_grad()
        out.loss.backward()
        opt.step()
        ce = float(out.losses["byte_ce"].detach())
        first = ce if first is None else first
        last = ce
    assert last < 0.5 * first, (first, last)


# --------------------------------------------------------------------------- review fixes (S1.1)

def test_memory_chunk_smaller_than_top_k_is_rejected_and_merge_is_robust():
    """F1 (model): memory_chunk < memory_top_k is refused by validate(), and
    the reader's chunk merge never asks topk for more columns than it holds."""
    with pytest.raises(ValueError, match="memory_chunk"):
        tiny_cfg(memory_chunk=1)                                  # memory_top_k = 4
    tiny_cfg(memory_chunk=4)                                      # equal is allowed
    cfg = tiny_cfg()
    torch.manual_seed(0)
    reader = MemoryReader(cfg)
    bank = rand_bank(10, K_TINY)
    h = torch.randn(2, cfg.hidden_size)
    with torch.no_grad():
        r_ref, i_ref = reader(h, bank)
        for chunk in (1, 2, 3):                                   # set directly, below the validated range
            reader.chunk = chunk
            r, i = reader(h, bank)
            assert torch.equal(i["ids"], i_ref["ids"]) and torch.allclose(r, r_ref, atol=1e-6)


def test_latent_mse_stops_gradient_at_targets():
    """F2 (model): the next-latent loss moves the prediction only, never its target."""
    g = torch.Generator().manual_seed(0)
    pred = torch.randn(2, 5, 8, generator=g).requires_grad_()
    tgt = torch.randn(2, 5, 8, generator=g).requires_grad_()
    L.latent_mse([pred], [tgt]).backward()
    assert pred.grad is not None and pred.grad.abs().sum() > 0
    assert tgt.grad is None or tgt.grad.abs().sum() == 0


def test_vc_loss_semantics():
    """F2 (model): the variance hinge penalises collapse (not spread), and the
    covariance term covers off-diagonal entries only."""
    g = torch.Generator().manual_seed(0)
    n, d = 4096, 8
    collapsed = torch.ones(n, d) * 3.0
    assert float(L.vc_loss(collapsed, gamma=1.0)) == pytest.approx(1.0 - math.sqrt(1e-4), abs=1e-4)
    white = torch.randn(n, d, generator=g)
    assert float(L.vc_loss(white, gamma=1.0)) < 0.03
    wide = 2.0 * torch.randn(n, d, generator=g)                  # std 2, independent columns
    assert float(L.vc_loss(wide, gamma=1.0)) < 0.03               # the diagonal (variance) is not penalised
    assert float(L.vc_loss(wide, gamma=1.0, cov_weight=0.0)) == pytest.approx(0.0, abs=1e-6)
    base = torch.randn(n, 1, generator=g)
    corr = base.repeat(1, d) + 0.1 * torch.randn(n, d, generator=g)  # strongly correlated columns
    cov_corr = float(L.vc_loss(corr, gamma=0.0, cov_weight=1.0))
    cov_white = float(L.vc_loss(white, gamma=0.0, cov_weight=1.0))
    assert cov_corr > 1.0 > 0.05 > cov_white
    # gradient of the hinge on a nearly collapsed batch pushes the spread up
    z = (1e-2 * torch.randn(64, d, generator=g)).requires_grad_()
    L.vc_loss(z, gamma=1.0, cov_weight=0.0).backward()
    with torch.no_grad():
        z2 = z - 0.1 * z.grad
    assert float(z2.std(dim=0).mean()) > float(z.detach().std(dim=0).mean())


def test_model_vc_term_includes_encoded_input(monkeypatch):
    """F2 (model): the vc term of a stream is taken over x and every level's y."""
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    P = cfg.patch_bytes
    byts = torch.randint(0, 256, (3, 7 * P), generator=torch.Generator().manual_seed(1))
    seen = []
    real = L.vc_loss

    def spy(z, *a, **k):
        seen.append(z.detach().clone())
        return real(z, *a, **k)

    monkeypatch.setattr(L, "vc_loss", spy)
    with torch.no_grad():
        model({"text": {"bytes": byts, "reset": torch.ones(3, dtype=torch.bool)}}, with_diagnostics=False)
        x = model._text_x(byts[:, :6 * P].reshape(3, 6, P)).reshape(-1, cfg.d_model)
    assert len(seen) == cfg.n_levels + 1
    assert torch.allclose(seen[0], x, atol=1e-6)


def test_task_gradient_reaches_router_through_gates():
    """F3 (model): the byte loss alone (no balance term) trains W_r of every level."""
    cfg = tiny_cfg(lambda_bal=0.0)
    torch.manual_seed(0)
    model = UnifiedModel(cfg)
    byts = torch.randint(0, 256, (2, 9 * cfg.patch_bytes), generator=torch.Generator().manual_seed(0))
    out = model({"text": {"bytes": byts, "reset": torch.ones(2, dtype=torch.bool)}}, with_diagnostics=False)
    out.losses["byte_ce"].backward()
    for lv in model.core.levels:
        assert lv.router.W_r.weight.grad is not None and lv.router.W_r.weight.grad.abs().sum() > 0


def test_router_balance_uses_selection_fractions():
    """F3 (model): f_c comes from the selections, not from the probabilities."""
    M = 4
    probs = torch.tensor([0.7, 0.1, 0.1, 0.1]).repeat(2, 5, 1)
    gates = torch.zeros(2, 5, M)
    gates[..., 1] = 1.0                                           # every selection on column 1
    assert float(L.router_balance(probs, gates)) == pytest.approx(M * 0.1, abs=1e-6)       # 0.4, not 2.08
    gates2 = torch.zeros(2, 5, M)
    gates2[..., 0] = 1.0
    assert float(L.router_balance(probs, gates2)) == pytest.approx(M * 0.7, abs=1e-6)


def test_moment_gain_boosts_plastic_rate_only_on_moments():
    """F4 (model): m = s * (1 + gain * any(moment)); without moments the gain changes nothing."""
    g = torch.Generator().manual_seed(0)
    core = make_core(moment_threshold=1e9)                        # no moment can fire
    err = torch.randn(3, 5, core.cfg.d_model, generator=g)
    tgt = torch.randn(3, 5, core.cfg.d_model, generator=g)
    s, _col, mom, m = core._surprise(err, tgt, 3.0)
    assert not mom.any() and torch.equal(m, s)
    x = torch.randn(2, 10, core.cfg.d_model, generator=g)
    with torch.no_grad():
        F0 = core(x, moment_gain=0.0).state.F
        F3 = core(x, moment_gain=3.0).state.F
    assert all(torch.equal(a, b) for a, b in zip(F0, F3))
    core_all = make_core(moment_threshold=0.0)                    # every step is a moment
    s, _col, mom, m = core_all._surprise(err, tgt, 3.0)
    assert mom.any(dim=-1).all() and torch.allclose(m, 4.0 * s)


def test_surprise_is_clipped_after_reset():
    """F4 (model): the modulator stays <= surprise_max, also on the zero-state step."""
    core = make_core(surprise_max=0.05)
    x = 5.0 * torch.randn(2, 6, core.cfg.d_model, generator=torch.Generator().manual_seed(4))
    with torch.no_grad():
        out = core(x)
    assert float(out.surprise.max()) <= 0.05 + 1e-7
    assert float(out.surprise[:, 0].max()) == pytest.approx(0.05)  # the clip binds at the reset step
    s, _c, _m, m = core._surprise(100.0 * torch.ones(2, core.cfg.d_model), torch.ones(2, core.cfg.d_model), 0.0)
    assert torch.allclose(s, torch.full((2,), 0.05)) and torch.allclose(m, s)


def test_latent_loss_skips_reset_step():
    """F4 (model): a reset row's first step (prediction from a zero state) is
    not in the text latent loss; a carried row's first step is."""
    cfg = tiny_cfg()
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    P = cfg.patch_bytes
    byts = torch.randint(0, 256, (2, 7 * P), generator=torch.Generator().manual_seed(2))
    with torch.no_grad():
        out = model({"text": {"bytes": byts, "reset": torch.ones(2, dtype=torch.bool)}}, with_diagnostics=False)
        x = model._text_x(byts[:, :6 * P].reshape(2, 6, P))
        core_out = model.core(x, None, None, 0.0)
    t1 = torch.zeros(2, 6, dtype=torch.bool)
    t1[:, 1:] = True
    expect = L.latent_mse(core_out.pred, core_out.target, t1)
    every = L.latent_mse(core_out.pred, core_out.target, torch.ones(2, 6, dtype=torch.bool))
    assert float(out.losses["latent"]) == pytest.approx(float(expect), rel=1e-5)
    assert abs(float(expect) - float(every)) > 1e-4
    # a carried state (steps > 0): step 0 counts
    with torch.no_grad():
        st = {"text": out.state["text"]}
        out2 = model({"text": {"bytes": byts, "reset": torch.zeros(2, dtype=torch.bool)}}, state=st,
                     with_diagnostics=False)
        core2 = model.core(x, out.state["text"], None, 0.0)
    expect2 = L.latent_mse(core2.pred, core2.target, torch.ones(2, 6, dtype=torch.bool))
    assert float(out2.losses["latent"]) == pytest.approx(float(expect2), rel=1e-5)


def test_total_loss_uses_the_documented_weights():
    """F4 (model): out.loss equals the hand-weighted sum with each term's own lambda."""
    w = dict(lambda_byte=1.1, lambda_lat=0.3, lambda_vc=0.05, lambda_phys=0.7, lambda_val=0.2,
             lambda_bind=0.9, lambda_bal=0.02)
    cfg = tiny_cfg(**w)
    torch.manual_seed(0)
    model = UnifiedModel(cfg).eval()
    with torch.no_grad():
        out = model(mixed_batch(cfg), memory=rand_bank(8, K_TINY), with_diagnostics=False)
    by_key = {"byte_ce": "lambda_byte", "latent": "lambda_lat", "vc": "lambda_vc", "phys": "lambda_phys",
              "value": "lambda_val", "bind": "lambda_bind", "bal": "lambda_bal"}
    manual = sum(w[by_key[k]] * float(v) for k, v in out.losses.items())
    assert set(out.losses) == set(by_key)
    assert float(out.loss) == pytest.approx(manual, rel=1e-6)
