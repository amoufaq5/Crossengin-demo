"""Tests of PREREG.md Amendment 5: arm B's training-time memory reads reuse the step's candidates.

``MemoryReader.candidates`` / ``forward(..., candidates=...)`` / ``candidate_drift`` (``ucm.model.core``) and
their use in ``ucm.train.train_pc`` and ``ucm.train.micro`` (K2). Synthetic data only (``test_train.make_data_dir``
in ``tmp_path``); tiny preset; dev seeds >= 900 (PREREG.md HARD RULE). The pre-search runs on CUDA only; the tests
force it on CPU with ``MemoryReader.presearch_cpu``, as ``tests/test_presearch.py`` does.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import torch
from torch import nn

from test_train import make_data_dir
from ucm.model.config import ModelConfig
from ucm.model.core import CANDIDATES_FALLBACK_M, MemoryBank, MemoryReader
from ucm.model.model import UnifiedModel
from ucm.reason import make_codebooks
from ucm.train import local_rules as LR
from ucm.train import micro as MB
from ucm.train import train_bp as TB
from ucm.train import train_pc as TP

SEED = 900
UNIFIED = Path(__file__).resolve().parents[1]


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


# =========================================================================== helpers

def _cfg(K: int = 128, chunk: int = 256, top_k: int = 8, m: int = 64) -> ModelConfig:
    return ModelConfig.preset("tiny", hv_dim=K, memory_chunk=chunk, memory_top_k=top_k,
                              memory_presearch="fp16" if m else "off", memory_presearch_m=m)


def _reader(cfg: ModelConfig, presearch_cpu: bool, seed: int = SEED) -> MemoryReader:
    torch.manual_seed(seed)
    r = MemoryReader(cfg)
    nn.init.normal_(r.W_o.weight, std=0.05)          # W_o starts at 0; values make r and its gradient non-trivial
    r.presearch_cpu = presearch_cpu
    return r


def _bipolar(n: int, K: int, seed: int) -> torch.Tensor:
    g = torch.Generator().manual_seed(seed)
    return torch.randint(0, 2, (n, K), generator=g).float() * 2 - 1


def _bank(n: int, K: int, seed: int) -> MemoryBank:
    return MemoryBank(_bipolar(n, K, seed), _bipolar(n, K, seed + 1), torch.arange(n))


def _read_and_grads(reader: MemoryReader, bank: MemoryBank, h0: torch.Tensor, cand=None):
    reader.zero_grad(set_to_none=True)
    h = h0.clone().requires_grad_(True)
    r, info = reader(h, bank, candidates=cand)
    (r * torch.linspace(-1, 1, r.shape[-1])).sum().backward()
    return r.detach(), info, reader.W_q.weight.grad.clone(), reader.W_o.weight.grad.clone(), h.grad.clone()


def _rounding_sensitive_bank(reader: MemoryReader, h: torch.Tensor, seed: int, n_low: int = 437):
    """A float bank whose top-64 boundary for the query of ``h [H]`` flips under an fp16 rounding of ``h``.

    With qt the unit query of ``h`` (float32) and qm that of ``h.half().float()``, u0 = qt and u1 the unit part
    of qm orthogonal to qt (qm = cos p u0 + sin p u1): 63 keys score 0.80 to 0.95 against qt, key a = c u0 +
    sqrt(1 - c^2) u1 scores c, key b scores c + delta (delta = sqrt(1 - c^2) sin p / 2) with no u1 part, and the
    rest score below 0.3. So the float32 query's top 64 hold b and not a, the rounded query's hold a and not b
    (score gaps of about 1e-4, far above float32 rounding). Returns (bank, row of a, row of b)."""
    g = torch.Generator().manual_seed(seed)
    K = reader.K
    with torch.no_grad():
        _q, qt = reader._unit_queries(h[None].float())
        _q, qm = reader._unit_queries(h[None].half().float())
    qt, qm = qt[0].double(), qm[0].double()
    e = qm - (qm @ qt) * qt
    sin_p = float(e.norm())
    assert sin_p > 1e-6, "the fp16 rounding of h must move its query"
    basis = torch.linalg.qr(torch.cat([qt[:, None], e[:, None], torch.randn(K, K - 2, generator=g).double()], 1))[0]
    u0, u1, rest = basis[:, 0], basis[:, 1], basis[:, 2:]
    u0, u1 = u0 * torch.sign(u0 @ qt), u1 * torch.sign(u1 @ e)

    def orth(n: int) -> torch.Tensor:
        w = torch.randn(n, K - 2, generator=g).double() @ rest.T
        return w / w.norm(dim=1, keepdim=True)

    c = 0.5
    delta = 0.5 * (1 - c * c) ** 0.5 * sin_p
    cs = torch.cat([torch.linspace(0.80, 0.95, 63, dtype=torch.float64), torch.rand(n_low, generator=g).double() * 0.3])
    keys = cs[:, None] * u0 + (1 - cs[:, None] ** 2).sqrt() * orth(len(cs))
    ka = c * u0 + (1 - c * c) ** 0.5 * u1
    kb = (c + delta) * u0 + (1 - (c + delta) ** 2) ** 0.5 * orth(1)[0]
    keys = torch.cat([keys, ka[None], kb[None]]).float()
    perm = torch.randperm(len(keys), generator=g)
    rows = torch.argsort(perm)                     # rows[j]: the bank row of key j
    bank = MemoryBank(keys[perm], _bipolar(len(keys), K, seed + 1), torch.arange(len(keys)))
    return bank, int(rows[len(cs)]), int(rows[len(cs) + 1])


def _exact_top64(reader: MemoryReader, h: torch.Tensor, bank: MemoryBank) -> torch.Tensor:
    """The exact float32 top-64 rows (ascending) of the float32 query of ``h [H]`` (full matrix product)."""
    with torch.no_grad():
        q = nn.functional.linear(h[None].float(), reader.W_q.weight.float())
        q = q / q.norm(dim=-1, keepdim=True)
        k = bank.keys.float() / bank.keys.float().norm(dim=-1, keepdim=True)
        return (q @ k.T)[0].topk(64).indices.sort().values


def _tiny_pc(presearch: bool = True, **train):
    t = dict(steps=4, text_batch=2, text_seq_patches=6, phys_batch=2, phys_seq_len=4, phys_episode_steps=8,
             phys_train_episodes=3, align_batch=4, align_max_bytes=48, log_every=1, ckpt_every=100,
             warmup_steps=1, val_every=0, seed=SEED)
    t.update(train)
    m = ModelConfig.preset("tiny", plastic_eta=0.0, memory_presearch="fp16" if presearch else "off",
                           memory_presearch_m=64 if presearch else 0)
    return m, TB.TrainConfig.preset("tiny", **t)


def _setup(data_dir: Path, tmp_path: Path, presearch: bool = True, **train):
    m, t = _tiny_pc(presearch, **train)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    model.core.reader.presearch_cpu = presearch
    with torch.no_grad():
        nn.init.normal_(model.core.reader.W_o.weight, std=0.05)     # reads change the nodes (W_o = 0 at init)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    bank = TB.build_training_bank(data_dir, cb)
    batcher = TB.build_batcher(m, t, data_dir, tmp_path / "cache", cb)
    return model, bank, batcher, t


def _ctx(model, bank, tcfg, rule_config):
    return LR.StepContext(model=model, bank=bank, device=torch.device("cpu"), amp_on=False, scaler=None, tcfg=tcfg,
                          rule_config=rule_config, step=0)


def _step_grads(model, ctx, batch, **kw):
    model.zero_grad(set_to_none=True)
    res = TP.pc_train_step(ctx, batch, None, False, **kw)
    grads = {n: p.grad.clone() for n, p in model.named_parameters() if p.grad is not None}
    return res, grads


# =========================================================================== the reader

def test_candidate_read_equals_the_presearch_read_bit_for_bit():
    """With the pre-search (forced on CPU), a read with the candidates of its own queries is the Amendment 4 read:
    ids, weights, top_sim, r and the gradients of W_q, W_o and the input, bit for bit."""
    cfg = _cfg(K=128, chunk=256, top_k=8, m=64)
    rd = _reader(cfg, presearch_cpu=True)
    bank = _bank(3000, 128, SEED)
    h0 = torch.randn(3, 5, cfg.hidden_size, generator=torch.Generator().manual_seed(SEED))
    cand = rd.candidates(h0, bank)
    assert cand.shape == (3, 5, 64) and cand.dtype == torch.long
    assert bool((cand[..., 1:] > cand[..., :-1]).all())                         # ascending, distinct rows
    full = _read_and_grads(rd, bank, h0)
    cached = _read_and_grads(rd, bank, h0, cand)
    for a, b in zip(full[:1] + full[2:], cached[:1] + cached[2:]):
        assert torch.equal(a, b)
    for k in ("ids", "weights", "top_sim"):
        assert torch.equal(full[1][k], cached[1][k]), k
    d = rd.candidate_drift(h0, bank, cand, r_diff=True)
    assert d == {"positions": 15, "outside": 0, "ids_differ": 0, "max_r_diff": 0.0}


def test_candidate_read_on_the_exact_path_selects_the_exact_top_k():
    """Pre-search off (CPU, the ``tiny`` preset): the candidates are the exact float32 top 64; on a bank without
    equal keys the read selects the same entries as the exact read. The selection is rescored element-wise, so
    the order inside the k and the summation order can differ by rounding: sets equal, values within 1e-6."""
    cfg = _cfg(K=128, chunk=256, top_k=8, m=0)
    rd = _reader(cfg, presearch_cpu=False)
    assert rd.candidate_m() == CANDIDATES_FALLBACK_M == 64
    bank = MemoryBank(torch.randn(2000, 128, generator=torch.Generator().manual_seed(SEED)),
                      torch.randn(2000, 128, generator=torch.Generator().manual_seed(SEED + 1)), torch.arange(2000))
    h0 = torch.randn(4, 6, cfg.hidden_size, generator=torch.Generator().manual_seed(SEED + 2))
    cand = rd.candidates(h0, bank)
    assert cand.shape == (4, 6, 64)
    full = _read_and_grads(rd, bank, h0)
    cached = _read_and_grads(rd, bank, h0, cand)
    assert torch.equal(full[1]["ids"].sort(dim=-1).values, cached[1]["ids"].sort(dim=-1).values)
    assert torch.allclose(full[1]["top_sim"], cached[1]["top_sim"], atol=1e-6)
    for a, b in zip(full[:1] + full[2:], cached[:1] + cached[2:]):
        assert torch.allclose(a, b, atol=1e-6, rtol=1e-5)
    # the exact top 64 hold the exact top 8 (full matrix product, independent of the reader's chunking)
    with torch.no_grad():
        q = nn.functional.linear(h0, rd.W_q.weight).reshape(-1, 128)
        q = q / q.norm(dim=-1, keepdim=True)
        k = bank.keys / bank.keys.norm(dim=-1, keepdim=True)
        top = (q @ k.T).topk(64, dim=-1).indices.sort(dim=-1).values
    assert torch.equal(top, cand.reshape(-1, 64))


def test_candidates_come_from_the_float32_query_where_fp16_rounding_would_change_them():
    """Amendment 5 (A5.1): the candidates are the exact float32 top 64 of the float32 query of ``h``. On a bank
    whose 64th place flips under an fp16 rounding of ``h``, ``candidates`` keeps the float32 query's entry (a
    query computed from a rounded ``h`` would keep the other one). Exact path (CPU, pre-search off)."""
    cfg = _cfg(K=128, chunk=256, top_k=8, m=0)
    rd = _reader(cfg, presearch_cpu=False)
    h = torch.randn(cfg.hidden_size, generator=torch.Generator().manual_seed(SEED + 5))
    bank, row_a, row_b = _rounding_sensitive_bank(rd, h, SEED + 6)
    cand = rd.candidates(h[None], bank)[0]
    assert torch.equal(cand, _exact_top64(rd, h, bank))
    assert row_b in cand.tolist() and row_a not in cand.tolist()
    # the bank does what it should: the rounded query's exact top 64 hold a instead of b
    assert row_a in _exact_top64(rd, h.half().float(), bank).tolist()


@pytest.mark.parametrize("presearch", [True, False])
def test_candidates_keep_the_lowest_rows_of_a_tie_group_and_fall_back_to_64(presearch: bool):
    """A group of 150 equal keys (more than M = 64), spread over several chunks: a query equal to the group's key
    gets the group's 64 lowest rows as candidates, and a candidate read then reads its 8 lowest entry ids."""
    K, n, top_k = 128, 4000, 8
    cfg = _cfg(K=K, chunk=512, top_k=top_k, m=64 if presearch else 0)
    rd = _reader(cfg, presearch_cpu=presearch)
    keys = _bipolar(n, K, SEED)
    rows = torch.randperm(n, generator=torch.Generator().manual_seed(SEED + 3))[:150].sort().values
    keys[rows] = keys[rows[0]].clone()
    bank = MemoryBank(keys, _bipolar(n, K, SEED + 1), torch.arange(n) * 3 + 7)     # ids ascend with the rows
    with torch.no_grad():
        # a hidden state whose query is the group's key: W_q maps the first unit vector to it
        rd.W_q.weight.zero_()
        rd.W_q.weight[:, 0] = keys[rows[0]]
        h = torch.zeros(1, cfg.hidden_size)
        h[0, 0] = 1.0
    cand = rd.candidates(h, bank)
    assert torch.equal(cand[0], rows[:64])
    _r, info = rd(h, bank, candidates=cand)
    assert torch.equal(info["ids"][0].sort().values, bank.ids[rows[:top_k]])
    # small bank: Mc = len(bank)
    small = _bank(20, K, SEED)
    assert rd.candidates(h, small).shape == (1, 20)
    assert rd.candidates(h, MemoryBank.empty(K)) is None and rd.candidates(h, None) is None
    with pytest.raises(ValueError):
        rd(h, bank, candidates=cand[:, :10])


def test_drift_counts_match_a_brute_force_count():
    """``candidate_drift`` against a brute-force count: candidates cached at one set of queries, read at moved
    queries. Equal queries give 0; ``valid`` restricts the positions."""
    cfg = _cfg(K=128, chunk=256, top_k=8, m=64)
    rd = _reader(cfg, presearch_cpu=True)
    bank = _bank(3000, 128, SEED)
    g = torch.Generator().manual_seed(SEED + 4)
    h0 = torch.randn(2, 40, cfg.hidden_size, generator=g)
    cand = rd.candidates(h0, bank)
    assert rd.candidate_drift(h0, bank, cand) == {"positions": 80, "outside": 0, "ids_differ": 0}
    # move half of the queries a little and the other half a lot
    step = torch.randn(h0.shape, generator=g)
    scale = torch.where(torch.arange(40)[None, :, None] < 20, 0.05, 3.0)
    h1 = h0 + scale * step
    d = rd.candidate_drift(h1, bank, cand, r_diff=True)
    with torch.no_grad():
        _r, full = rd(h1, bank)                     # the Amendment 4 read at the moved queries (ids = rows * 1)
        _r, cached = rd(h1, bank, candidates=cand)
    fresh = full["ids"].reshape(-1, 8)
    c = cand.reshape(-1, 64)
    outside = sum(int(not set(fresh[i].tolist()) <= set(c[i].tolist())) for i in range(80))
    differ = sum(int(set(fresh[i].tolist()) != set(cached["ids"].reshape(-1, 8)[i].tolist())) for i in range(80))
    assert d["positions"] == 80 and d["outside"] == outside and d["ids_differ"] == differ
    assert 0 < outside < 80 and d["max_r_diff"] > 0.0
    valid = torch.zeros(2, 40, dtype=torch.bool)
    valid[:, :20] = True
    dv = rd.candidate_drift(h1, bank, cand, valid)
    vo = sum(int(not set(fresh[i].tolist()) <= set(c[i].tolist())) for i in range(80) if valid.reshape(-1)[i])
    assert dv["positions"] == 40 and dv["outside"] == vo


def test_no_gradient_flows_through_the_candidate_selection():
    """The candidates come without gradient; a read with them has gradient only through the k selected
    similarities and W_o (as the full read)."""
    cfg = _cfg(K=128, chunk=256, top_k=8, m=64)
    rd = _reader(cfg, presearch_cpu=True)
    bank = _bank(1000, 128, SEED)
    h = torch.randn(2, 3, cfg.hidden_size, requires_grad=True)
    cand = rd.candidates(h, bank)
    assert not cand.requires_grad and cand.grad_fn is None
    r, _ = rd(h, bank, candidates=cand)
    assert r.requires_grad


# =========================================================================== arm B

def test_pc_step_with_candidates_equals_the_full_search_step_when_nothing_drifts(data_dir: Path, tmp_path: Path):
    """``tiny`` with the study's read (fp16 pre-search M = 64, forced on CPU): when no read drifts, the PC step
    with candidates is bit-identical to the full-search step (loss, every parameter gradient, final nodes)."""
    model, bank, batcher, t = _setup(data_dir, tmp_path, presearch=True)
    pc = {"inference_iters": 2, "state_lr": 0.05, "step_control": "backtrack"}
    ctx = _ctx(model, bank, t, pc)
    batch = batcher.next_batch()
    full, g_full = _step_grads(model, ctx, batch, memory_candidates=False)
    cand, g_cand = _step_grads(model, ctx, batch, memory_candidates=True, monitor=True)
    mc = cand.extra["memory_candidates"]
    assert set(mc["streams"]) == {"text", "align"}             # physics reads no memory
    assert mc["reads"] == 2 * (2 * 2 + 1) and mc["positions"] > 0
    assert mc["outside"] == 0 and mc["ids_differ"] == 0
    assert "memory_candidates" not in full.extra
    assert torch.equal(full.loss, cand.loss) and full.extra["energy"] == cand.extra["energy"]
    assert set(g_full) == set(g_cand)
    for n in g_full:
        assert torch.equal(g_full[n], g_cand[n]), n
    for s in full.state:
        for a, b in zip(full.state[s].h, cand.state[s].h):
            assert torch.equal(a, b)


def test_the_candidates_come_from_the_forward_values_and_every_later_read_uses_them(data_dir: Path, tmp_path: Path,
                                                                                     monkeypatch):
    """Per step and stream the candidates are computed once (``chained_nodes``, at the forward values), and every
    later read of the step (inference, backtracking checks, weight energy) reads with them; the node errors at
    the forward values stay ~0."""
    model, bank, batcher, t = _setup(data_dir, tmp_path, presearch=True)
    calls = {"candidates": 0, "with": 0, "without": 0}
    real_c, real_f = MemoryReader.candidates, MemoryReader.forward

    def spy_c(self, h, b):
        calls["candidates"] += 1
        return real_c(self, h, b)

    def spy_f(self, h, b, candidates=None):
        if b is not None:                           # physics reads no memory (bank None)
            calls["with" if candidates is not None else "without"] += 1
        return real_f(self, h, b, candidates=candidates)

    monkeypatch.setattr(MemoryReader, "candidates", spy_c)
    monkeypatch.setattr(MemoryReader, "forward", spy_f)
    batch = batcher.next_batch()
    streams = TP.pc_forward(model, batch, None, bank)
    assert calls == {"candidates": 2, "with": 2, "without": 2}     # text + align: forward pass full, chained cached
    for name in ("text", "align"):
        st = streams[name]
        assert st.cand_on and st.cand is not None and st.cand.shape[:2] == st.valid.shape
    assert streams["phys"].cand is None
    nodes = {s: dict(st.nodes) for s, st in streams.items()}
    for term in TP.energy_terms(model, streams, nodes, include_latent=False):
        if term.kind == "node":
            assert float(term.value.detach()) < 1e-8
    calls.update(candidates=0, **{"with": 0, "without": 0})
    pcfg = TP.PCConfig(inference_iters=3, state_lr=0.1, step_control="backtrack")
    TP.pc_gradients(model, streams, pcfg)
    # per stream: per iteration a gradient read and a backtracking check read, then the weight energy's read
    assert calls == {"candidates": 0, "with": 2 * (3 * 2 + 1), "without": 0}


def test_pc_forward_candidates_are_the_float32_top_64_of_the_chained_query(data_dir: Path, tmp_path: Path,
                                                                          monkeypatch):
    """``PCStream.cand`` from ``pc_forward`` comes from the float32 query of the memory-level hidden state of
    ``chained_nodes`` (the query of its full read with ``memory_candidates=False``): on a bank whose 64th place
    for text position (0, 0) flips under an fp16 rounding of that state, the candidates are the exact float32
    top 64 (exact path, CPU), and at every position they are ``candidates()`` of that state."""
    model, _dev_bank, batcher, _t = _setup(data_dir, tmp_path, presearch=False)
    batch = batcher.next_batch()
    rd = model.core.reader
    seen: dict[str, list] = {"candidates": [], "full": []}
    real_c, real_f = MemoryReader.candidates, MemoryReader.forward

    def spy_c(self, h, b):
        seen["candidates"].append(h.detach().clone())
        return real_c(self, h, b)

    def spy_f(self, h, b, candidates=None):
        if b is not None and candidates is None:
            seen["full"].append(h.detach().clone())
        return real_f(self, h, b, candidates=candidates)

    monkeypatch.setattr(MemoryReader, "candidates", spy_c)
    monkeypatch.setattr(MemoryReader, "forward", spy_f)
    # the memory-level state at text position (0, 0) does not depend on the bank (no earlier position, no carry)
    probe_bank = _bank(500, model.cfg.hv_dim, SEED)
    TP.pc_forward(model, batch, None, probe_bank, memory_candidates=False)
    tshape = batch["text"]["bytes"].shape[:1]
    chained = [h for h in seen["full"] if h.shape[0] == tshape[0] and h.dim() == 3][-1]   # chained_nodes' text read
    assert chained.dtype == torch.float32
    bank, row_a, row_b = _rounding_sensitive_bank(rd, chained[0, 0], SEED + 7)
    seen["candidates"].clear()
    streams = TP.pc_forward(model, batch, None, bank)
    h_text = seen["candidates"][0]
    assert h_text.dtype == torch.float32 and torch.equal(h_text[0, 0], chained[0, 0])
    st = streams["text"]
    assert torch.equal(st.cand[0, 0], _exact_top64(rd, chained[0, 0], bank))
    assert row_b in st.cand[0, 0].tolist() and row_a not in st.cand[0, 0].tolist()
    assert torch.equal(st.cand, real_c(rd, h_text, bank))


def test_candidate_steps_are_identical_on_the_compact_and_the_float_bank(data_dir: Path, tmp_path: Path):
    """Amendment 3 with Amendment 5: B's candidate path reads the int8 bank exactly as a float32 copy of it."""
    for presearch in (True, False):
        model, bank, batcher, t = _setup(data_dir, tmp_path, presearch=presearch)
        assert bank.compact
        fbank = MemoryBank._wrap(bank.key_codes.float(), bank.value_codes.float(), bank.ids, compact=False)
        pc = {"inference_iters": 3, "state_lr": 0.2, "step_control": "backtrack"}
        batch = batcher.next_batch()
        a, ga = _step_grads(model, _ctx(model, bank, t, pc), batch, monitor=True)
        b, gb = _step_grads(model, _ctx(model, fbank, t, pc), batch, monitor=True)
        assert torch.equal(a.loss, b.loss) and a.extra["energy"] == b.extra["energy"]
        assert a.extra["memory_candidates"] == b.extra["memory_candidates"]
        for n in ga:
            assert torch.equal(ga[n], gb[n]), (presearch, n)


def test_drift_monitor_runs_on_log_steps_only_and_never_changes_the_step(data_dir: Path, tmp_path: Path):
    model, bank, batcher, t = _setup(data_dir, tmp_path, presearch=False)
    pc = {"inference_iters": 3, "state_lr": 0.2, "step_control": "backtrack"}
    ctx = _ctx(model, bank, t, pc)
    batch = batcher.next_batch()
    plain, g_plain = _step_grads(model, ctx, batch, monitor=False)
    mon, g_mon = _step_grads(model, ctx, batch, monitor=True)
    assert "memory_candidates" not in plain.extra
    rec = mon.extra["memory_candidates"]
    assert rec["monitoring_only"] is True and rec["amendment"] == 5
    assert rec["reads"] == 2 * (3 * 2 + 1)
    assert torch.equal(plain.loss, mon.loss) and plain.extra["energy"] == mon.extra["energy"]
    for n in g_plain:
        assert torch.equal(g_plain[n], g_mon[n]), n
    # default: on log steps only (with_diagnostics)
    model.zero_grad(set_to_none=True)
    off = TP.pc_train_step(ctx, batch, None, False)
    model.zero_grad(set_to_none=True)
    on = TP.pc_train_step(ctx, batch, None, True)
    assert "memory_candidates" not in off.extra and "memory_candidates" in on.extra


def test_trainer_logs_and_manifest_carry_the_drift_monitor(data_dir: Path, tmp_path: Path):
    m, t = _tiny_pc(presearch=False, steps=4, log_every=2)
    run = tmp_path / "dev-pc-cand"
    TP.train(m, t, data_dir, run, verbose=False, pc={"inference_iters": 2, "state_lr": 0.1})
    recs = [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]
    steps = [r for r in recs if "step" in r and "pc" in r]
    assert [r["step"] for r in steps] == [2, 4]
    for r in steps:
        mc = r["pc"]["memory_candidates"]
        assert mc["monitoring_only"] is True and mc["reads"] == 2 * (2 * 2 + 1)
    man = json.loads((run / "manifest.json").read_text())
    mc = man["memory_candidates"]
    assert mc["amendment"] == 5 and mc["m"] == 64 and mc["selection"] == "exact float32 top M"
    assert mc["monitored_log_steps"] == 2 and set(mc["log_steps"]) == {"2", "4"}
    assert mc["positions"] == sum(r["pc"]["memory_candidates"]["positions"] for r in steps)
    # a resume keeps the counts of the log steps up to its checkpoint and replaces the later ones
    part = tmp_path / "dev-pc-cand-part"
    TP.train(m, t, data_dir, part, stop_after=3, verbose=False, pc={"inference_iters": 2, "state_lr": 0.1})
    TP.train(m, t, data_dir, part, resume="", verbose=False, pc={"inference_iters": 2, "state_lr": 0.1})
    pm = json.loads((part / "manifest.json").read_text())["memory_candidates"]
    assert set(pm["log_steps"]) == {"2", "4"} and pm["positions"] == mc["positions"]


def test_micro_batches_compute_the_candidates_of_their_own_rows(data_dir: Path, tmp_path: Path, monkeypatch):
    """K2: each micro-batch computes the candidates of its rows; together they are the whole batch's (rounding of
    the micro-batch shapes aside), and ``pc_micro_step`` reads with them and sums the monitor's counts."""
    model, bank, batcher, t = _setup(data_dir, tmp_path, presearch=True)
    batch = batcher.next_batch()
    full = TP.pc_forward(model, batch, None, bank)
    parts = [TP.pc_forward(model, ch, None, bank) for ch in MB.chunk_rows(batch, 2)]
    for name in ("text", "align"):
        a0, same, n = 0, 0, 0
        for p in parts:
            st = p[name]
            B, T = st.valid.shape                   # an align micro-batch can be one position shorter (no fact)
            ref = full[name].cand[a0:a0 + B, :T]
            assert torch.equal(full[name].valid[a0:a0 + B, :T], st.valid)
            same += int((ref == st.cand).all(dim=-1)[st.valid].sum())
            n += int(st.valid.sum())
            a0 += B
        assert a0 == full[name].valid.shape[0] and n == int(full[name].valid.sum())
        assert same >= 0.99 * n, (name, same, n)
    seen = []
    real_f = MemoryReader.forward

    def spy_f(self, h, b, candidates=None):
        if b is not None:
            seen.append(None if candidates is None else tuple(candidates.shape))
        return real_f(self, h, b, candidates=candidates)

    monkeypatch.setattr(MemoryReader, "forward", spy_f)
    pc = {"inference_iters": 2, "state_lr": 0.1, "step_control": "backtrack"}
    ctx = _ctx(model, bank, t, pc)
    model.zero_grad(set_to_none=True)
    res = MB.pc_micro_step(ctx, batch, None, False, n=2, monitor=True)
    cached = [s for s in seen if s is not None]
    half = {batch["text"]["bytes"].shape[0] // 2, batch["align"]["patches"].shape[0] // 2}
    assert cached and all(s[0] in half for s in cached)                  # the micro-batch's own rows
    assert seen.count(None) == 2 * 2                                     # forward pass only: 2 streams x 2 parts
    rec = res.extra["memory_candidates"]
    assert set(rec["streams"]) == {"text", "align"} and rec["positions"] > 0
    # the "collect" passes are monitored too: 3 n_inf + 2 reads per stream and micro-batch (PREREG.md A5.5)
    assert all(v["reads"] == 2 * (3 * 2 + 2) for v in rec["streams"].values())


def test_evaluation_and_the_other_arms_never_read_with_candidates(data_dir: Path, tmp_path: Path, monkeypatch):
    """Only B's training-time inference reuses candidates: the plain forward pass (B's and every arm's evaluation,
    A and D), the FF trainer (C), the BP trainer and ``pc_forward(memory_candidates=False)`` search the whole
    bank at every read."""
    from ucm.train import train_ff as FF

    seen = []
    real_c, real_f = MemoryReader.candidates, MemoryReader.forward

    def spy_c(self, h, b):
        seen.append("candidates")
        return real_c(self, h, b)

    def spy_f(self, h, b, candidates=None):
        seen.append("with" if candidates is not None else "without")
        return real_f(self, h, b, candidates=candidates)

    monkeypatch.setattr(MemoryReader, "candidates", spy_c)
    monkeypatch.setattr(MemoryReader, "forward", spy_f)
    model, bank, batcher, t = _setup(data_dir, tmp_path, presearch=True)
    batch = batcher.next_batch()
    with torch.no_grad():
        model(batch, memory=bank, with_diagnostics=True)
    TP.pc_forward(model, batch, None, bank, memory_candidates=False)
    m, tt = _tiny_pc(presearch=False, steps=1)
    TB.train(m, tt, data_dir, tmp_path / "dev-bp", verbose=False)
    FF.train(m, tt, data_dir, tmp_path / "dev-ff", verbose=False)
    assert seen and set(seen) == {"without"}


def test_manifest_keeps_the_log_steps_of_a_killed_segment(data_dir: Path, tmp_path: Path):
    """A segment that dies without its final manifest write (power loss, OOM kill: simulated by SystemExit, which
    the trainer's crash handler does not catch) keeps its log steps up to the checkpoint after the resume: they
    are rebuilt from logs/train.jsonl (PREREG.md A5.5)."""
    m, t = _tiny_pc(presearch=False, steps=4, log_every=1, ckpt_every=2)
    pc = TP.PCConfig(inference_iters=2, state_lr=0.1).to_dict()
    run = tmp_path / "dev-pc-kill"

    def killer(ctx, batch, carry, with_diag):
        if ctx.step == 3:
            raise SystemExit("simulated hard kill")
        return TP.pc_train_step(ctx, batch, carry, with_diag)

    with pytest.raises(SystemExit):
        LR.run_rule_training("pc", pc, killer, m, t, data_dir, run, device="cpu", verbose=False)
    man = json.loads((run / "manifest.json").read_text())
    assert man["status"] == "running" and man["memory_candidates"]["log_steps"] == {}
    LR.run_rule_training("pc", pc, TP.pc_train_step, m, t, data_dir, run, device="cpu",
                         resume=str(run / "ckpt" / "last.pt"), verbose=False)
    man = json.loads((run / "manifest.json").read_text())
    mc = man["memory_candidates"]
    recs = [json.loads(x) for x in (run / "logs" / "train.jsonl").read_text().splitlines()]
    logged = [r for r in recs if isinstance(r.get("step"), int) and "pc" in r]
    assert man["status"] == "completed" and [r["step"] for r in logged] == [1, 2, 3, 4]
    assert set(mc["log_steps"]) == {"1", "2", "3", "4"} and mc["monitored_log_steps"] == 4
    assert mc["positions"] == sum(r["pc"]["memory_candidates"]["positions"] for r in logged)
    assert LR.candidate_log_steps(run / "logs" / "train.jsonl", 2) == {k: mc["log_steps"][k] for k in ("1", "2")}


def test_plan_refuses_a_probe_made_before_amendment_5():
    """probe.json records arm B's candidate reuse ("memory_candidates"); a probe without it (made with the code of
    Amendment 4: B timed with a full search at every read) or with another M is refused by plan --local and
    flagged with a WARNING on RunPod (PREREG.md A5.6)."""
    from test_amendment1 import _probe

    from ucm import budget as BU

    times = {"A": 4.3, "B": {4: 31.4, 8: 53.7, 16: 99.0}, "C": 5.0, "D": 5.0}
    good = _probe("NVIDIA GeForce RTX 2060 SUPER", times)
    assert BU.probe_read_mode_issue(good) is None
    a4 = {k: v for k, v in good.items() if k != "memory_candidates"}           # an Amendment 4 probe
    assert BU.probe_read_mode_issue({**a4, "memory_read": {"s1": {"presearch": "fp16", "m": 64,
                                                                  "on_this_device": True, "gemm_mode": "x"}}})
    m32 = {**good, "memory_candidates": {"s1": {"amendment": 5, "m": 32}}}
    for bad, needle in ((a4, "predates PREREG.md Amendment 5"), (m32, "PREREG.md Amendment 5")):
        assert needle in BU.probe_read_mode_issue(bad)
        with pytest.raises(ValueError, match="run the timing probe again"):
            BU.plan([bad], {"RTX 2060": 0.075}, local=True)
        res = BU.plan([{**bad, "gpu_name": "NVIDIA A40"}], {"A40": 0.4})          # RunPod: a warning, not a refusal
        assert "Amendment 5" in res["candidates"][0]["read_mode_warning"]
        assert "WARNING: the probe of 'NVIDIA A40'" in BU.format_plan(res)
    assert BU.plan([good], {"RTX 2060": 0.075}, local=True)["chosen"] is not None


def test_prereg_amendment_5_is_an_addition():
    text = (UNIFIED / "experiments" / "s1" / "PREREG.md").read_text(encoding="utf-8")
    assert "fail" not in text.lower()
    assert text.count("## Amendment 5 (registered before any study run, 2026-12-21)") == 1
    before, a5 = text.split("## Amendment 5 (registered before any study run, 2026-12-21)", 1)
    assert "## Amendment 4 (registered before any study run, 2026-12-19)" in before
    flat = " ".join(a5.split())
    for needle in ("s1 B@inference_iters=8: 53.7082 s/step, peak 6142 MB", "M = 64", "lowest entry id",
                   "Only arm B, and only its training-time inference", "dev/smoke, not study", "monitoring only",
                   "every candidate read of that step", "tests/test_pc_candidates.py",
                   "scripts/pc_candidate_drift.py", "backtracking check read"):
        assert needle in flat, needle
    # additions only: Amendment 4 and everything before it are unchanged
    assert before.rstrip().endswith("No arm, seed, metric or test is ever dropped.")
