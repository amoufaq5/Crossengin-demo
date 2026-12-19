"""PREREG.md Amendment 4: the fp16 pre-search of the memory reader and the local path without time and budget limits.

Everything here runs on CPU and is synthetic or dev/smoke (tiny preset, dev seeds >= 900, stand-in trainers). The
pre-search runs on CUDA only; the tests force it on CPU (``MemoryReader.presearch_cpu``), where its fp16 GEMM is
emulated by the same fp16 operands multiplied and summed in float32 (``core.presearch_scores``).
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
from torch import nn

from test_amendment1 import FAKE_TOKEN, _probe
from test_hybrid_and_harness import FROZEN, _fake_evaluate, _study_repo
from test_train import make_data_dir
from ucm import budget as BU
from ucm import experiments_s1 as X
from ucm import probe as PR
from ucm.model import core as C
from ucm.model.config import ModelConfig
from ucm.model.core import MemoryBank, MemoryReader
from ucm.train import local_rules as LR

UNIFIED = Path(__file__).resolve().parents[1]
LOCAL = UNIFIED / "scripts" / "local_s1.sh"
RUNPOD = UNIFIED / "scripts" / "runpod_s1.sh"
BENCH = UNIFIED / "scripts" / "bench_memory_read.py"
SEED = 907                                        # dev seed (>= 900)
LOCAL_GPU = "NVIDIA GeForce RTX 2060 SUPER"


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return make_data_dir(tmp_path / "data")


# =========================================================================== helpers

def _cfg(K: int, chunk: int, top_k: int, m: int, kind: str = "bipolar") -> ModelConfig:
    return ModelConfig.preset("tiny", hv_dim=K, memory_chunk=chunk, memory_top_k=top_k, hv_kind=kind,
                              memory_presearch="fp16" if m else "off", memory_presearch_m=m)


def _reader(cfg: ModelConfig, seed: int = SEED) -> MemoryReader:
    torch.manual_seed(seed)
    r = MemoryReader(cfg)
    nn.init.normal_(r.W_o.weight, std=0.05)          # W_o starts at 0; values make r and its gradient non-trivial
    return r


def _bipolar(n: int, K: int, seed: int) -> torch.Tensor:
    g = torch.Generator().manual_seed(seed)
    return torch.randint(0, 2, (n, K), generator=g).float().mul_(2).sub_(1)


def _read(reader: MemoryReader, bank: MemoryBank, h: torch.Tensor, presearch: bool):
    """(r, info, grads) of one read with the pre-search forced on CPU (or not); grads of W_q, W_o and h after
    ``(r * G).sum().backward()``."""
    rd = copy.deepcopy(reader)
    rd.presearch_cpu = presearch
    x = h.detach().clone().requires_grad_(True)
    r, info = rd(x, bank)
    G = torch.linspace(-1.0, 1.0, r.numel()).view_as(r)
    (r * G).sum().backward()
    return r.detach(), info, {"W_q": rd.W_q.weight.grad, "W_o": rd.W_o.weight.grad, "h": x.grad}


def _candidates_hold_exact_topk(reader: MemoryReader, bank: MemoryBank, h: torch.Tensor, exact_ids: torch.Tensor):
    """True when for every query the fp16 top-M candidates contain the exact path's k entries (the precondition of
    the equality the amendment states)."""
    with torch.no_grad():
        q = nn.functional.linear(h.float(), reader.W_q.weight.float()).reshape(-1, reader.K)
        q = q / q.norm(dim=-1, keepdim=True).clamp_min(1e-8)
        m = min(reader.presearch_m, len(bank))
        cand = reader._presearch_select(q, bank.rows(q.device), len(bank), m)
    ids = bank.ids[cand]
    want = exact_ids.reshape(-1, exact_ids.shape[-1])[:, :min(reader.k, len(bank))]      # -1: no entry
    return bool((want[:, :, None] == ids[:, None, :]).any(-1).all())


def _assert_equal_reads(a, b) -> None:
    (r0, i0, g0), (r1, i1, g1) = a, b
    assert torch.equal(r0, r1)
    for k in ("ids", "weights", "top_sim"):
        assert i0[k].dtype == i1[k].dtype and torch.equal(i0[k], i1[k]), k
    for k in g0:
        assert g0[k] is not None and torch.equal(g0[k], g1[k]), k


# =========================================================================== (1) equal to the exact path

@pytest.mark.parametrize("n", [1, 3, 15, 16, 17, 40, 3 * 16 + 7, 300])     # 1, k-1, M-1, M, M+1, many blocks
def test_presearch_equals_the_exact_read_when_its_candidates_hold_the_top_k(n: int, monkeypatch):
    """Small shapes (K = 64, chunk 16, k = 4, M = 16) with pre-search blocks of one chunk, so the top-M merge across
    blocks runs: ids, weights, top similarity, r and every gradient are bit-identical to the exact path."""
    monkeypatch.setattr(C, "PRESEARCH_BLOCK_BYTES", 1)                       # blocks of memory_chunk rows
    cfg = _cfg(64, 16, 4, 16)
    keys, vals = _bipolar(n, 64, 100 + n), _bipolar(n, 64, 200 + n)
    bank = MemoryBank(keys, vals, torch.arange(n) * 3 + 5)
    h = torch.randn(3, 5, cfg.hidden_size, generator=torch.Generator().manual_seed(n))
    rd = _reader(cfg)
    exact, pre = _read(rd, bank, h, False), _read(rd, bank, h, True)
    assert _candidates_hold_exact_topk(rd, bank, h, exact[1]["ids"])
    _assert_equal_reads(exact, pre)


@pytest.mark.parametrize("n", [7, 4097, 3 * 4096 + 7])
def test_presearch_equals_the_exact_read_at_the_study_shapes(n: int):
    """K = 1024, chunk 4,096, k = 8, M = 64 (the s1 read settings, on a bare reader; the s1 model does not run)."""
    cfg = _cfg(1024, 4096, 8, 64)
    keys, vals = _bipolar(n, 1024, 300 + n), _bipolar(n, 1024, 400 + n)
    bank = MemoryBank(keys, vals, torch.arange(n) + 1)
    assert bank.compact
    h = torch.randn(2, 9, cfg.hidden_size, generator=torch.Generator().manual_seed(n))
    rd = _reader(cfg)
    exact, pre = _read(rd, bank, h, False), _read(rd, bank, h, True)
    assert _candidates_hold_exact_topk(rd, bank, h, exact[1]["ids"])
    _assert_equal_reads(exact, pre)


def test_presearch_on_a_real_valued_bank_equals_the_exact_read(monkeypatch):
    """A float32 bank (hv_kind "real"): the fp16 keys are its unit rows rounded to fp16."""
    monkeypatch.setattr(C, "PRESEARCH_BLOCK_BYTES", 1)
    cfg = _cfg(64, 16, 4, 16, kind="real")
    g = torch.Generator().manual_seed(11)
    keys, vals = torch.randn(70, 64, generator=g), torch.randn(70, 64, generator=g)
    bank = MemoryBank(keys, vals, torch.arange(70))
    assert not bank.compact
    h = torch.randn(4, 6, cfg.hidden_size, generator=g)
    rd = _reader(cfg)
    exact, pre = _read(rd, bank, h, False), _read(rd, bank, h, True)
    assert _candidates_hold_exact_topk(rd, bank, h, exact[1]["ids"])
    _assert_equal_reads(exact, pre)


def test_presearch_breaks_exact_ties_toward_the_lower_entry_id():
    """Entries with equal keys have exactly equal similarities. Which of them a read keeps when they straddle the
    k-th place is the unspecified tie order of torch.topk in the exact path; the pre-search path keeps the lower
    entry ids (a group smaller than M here; larger groups across blocks: the tests below). Either way the weights,
    the top similarity and the selected similarities are the same numbers."""
    cfg = _cfg(64, 16, 4, 16)
    n = 50
    keys, vals = _bipolar(n, 64, 7), _bipolar(n, 64, 8)
    group = [3, 9, 20, 33, 41, 47]                                           # six entries with key 3's code
    for j in group:
        keys[j] = keys[3]
    ids = torch.arange(n) * 2 + 10
    bank = MemoryBank(keys, vals, ids)
    rd = _reader(cfg)
    with torch.no_grad():                                                    # query 0 is exactly key 3
        rd.W_q.weight.zero_()
        rd.W_q.weight[:, 0] = keys[3]
    h = torch.randn(1, 3, cfg.hidden_size, generator=torch.Generator().manual_seed(2))
    h[0, 0] = 0.0
    h[0, 0, 0] = 1.0
    exact, pre = _read(rd, bank, h, False), _read(rd, bank, h, True)
    got = pre[1]["ids"][0, 0].tolist()
    assert got == [int(ids[j]) for j in group[:4]]                          # the four lowest ids of the tie group
    assert set(exact[1]["ids"][0, 0].tolist()) <= {int(ids[j]) for j in group}
    for k in ("weights", "top_sim"):
        assert torch.equal(exact[1][k].sort(-1).values, pre[1][k].sort(-1).values), k
    assert float(pre[1]["top_sim"][0, 0]) == pytest.approx(1.0)
    # the same picks however the candidate rows come in (the rescoring sorts them by row first)
    rows = bank.rows(torch.device("cpu"))
    q = nn.functional.linear(h.float(), rd.W_q.weight).reshape(-1, 64)
    q = q / q.norm(dim=-1, keepdim=True)
    assert torch.equal(rd._presearch_select(q, rows, n, 4)[0], torch.tensor(group[:4]))


def _tie_group_select(n: int, K: int, top_k: int, m: int, group_size: int, seed: int, chunk: int,
                      n_queries: int = 1) -> tuple[list[int], list[int]]:
    """(pre-search picks, the top_k lowest rows of the group) for a query equal to the key of a group of
    ``group_size`` equal keys spread over an n-entry bank (rows = entry ids), among ``n_queries`` queries."""
    g = torch.Generator().manual_seed(seed)
    keys = _bipolar(n, K, seed)
    group = sorted(torch.randperm(n, generator=g)[:group_size].tolist())
    keys[group] = keys[group[0]].clone()
    bank = MemoryBank(keys, keys[:1].expand(n, K).contiguous(), torch.arange(n))
    rd = MemoryReader(_cfg(K, chunk, top_k, m))
    rd.presearch_cpu = True
    q = torch.randn(n_queries, K, generator=g)
    q[0] = keys[group[0]]
    q = q / q.norm(dim=-1, keepdim=True)
    sel = rd._presearch_select(q, bank.rows(torch.device("cpu")), n, top_k)[0].sort().values.tolist()
    return sel, group[:top_k]


@pytest.mark.parametrize("m,group_size", [(16, 20), (16, 40), (16, 100), (64, 70), (64, 100), (64, 300)])
def test_presearch_keeps_the_lowest_ids_of_a_tie_group_larger_than_m_across_blocks(m: int, group_size: int,
                                                                                    monkeypatch):
    """A group of equal keys larger than M (and than M - k), spread over many pre-search blocks: the fp16 stage keeps
    the group's lowest rows in every block (``_top_m_lowest_rows``) and in every merge (``_merge_lowest_rows``), so
    the read gets the k lowest entry ids. (Before this was fixed, plain topk in the blocks and in the merge dropped
    low ids of such groups; PREREG A4.2.)"""
    monkeypatch.setattr(C, "PRESEARCH_BLOCK_BYTES", 4 * 512)                  # 512-row blocks for one query
    sel, want = _tie_group_select(40_000 if m == 64 else 400 * 25, 64, 4, m, group_size, seed=m + group_size,
                                  chunk=16)
    assert sel == want
    monkeypatch.setattr(C, "PRESEARCH_BLOCK_BYTES", 256 * 2 ** 20)           # one block of 32,768 rows and a tail
    sel, want = _tie_group_select(40_000, 64, 4, m, group_size, seed=7 * m + group_size, chunk=16)
    assert sel == want


def test_presearch_tie_group_of_94_at_the_study_read_settings():
    """The study read settings (K = 1024, k = 8, M = 64, chunk 4,096, default block sizes: three 32,768-row blocks
    for one query) and a group of 94 equal keys, the size of the small dev bank's largest group: the 8 lowest ids."""
    for seed in (1, 3, 7):
        sel, want = _tie_group_select(70_000, 1024, 8, 64, 94, seed=seed, chunk=4096)
        assert sel == want, seed


def test_top_m_and_merge_follow_score_then_row_whatever_topk_returns(monkeypatch):
    """The two fp16-stage helpers give the top m of the order (score descending, row ascending) even when
    ``torch.topk`` returns the highest rows of a tie (a stand-in topk that prefers high columns)."""
    sims = torch.tensor([[0.5, 0.9, 0.5, 0.5, 0.1, 0.5, 0.9, 0.5],
                         [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]])
    real_topk = torch.Tensor.topk

    def high_rows_topk(self, k, dim=-1, largest=True, sorted=True):
        # among equal values prefer the higher column: topk of (value, column) with the column as a tiny tie-break
        cols = torch.arange(self.shape[-1], dtype=torch.float64)
        _, i = real_topk(self.double() + cols * 1e-9, k, dim=dim)
        return torch.gather(self, dim, i), i

    monkeypatch.setattr(torch.Tensor, "topk", high_rows_topk)
    ts, ti = C._top_m_lowest_rows(sims, 4)
    assert ti[0].sort().values.tolist() == [0, 1, 2, 6] and ti[1].sort().values.tolist() == [4, 5, 6, 7]
    assert torch.equal(torch.gather(sims, 1, ti), ts)
    s, i = C._merge_lowest_rows(torch.tensor([[0.5, 0.5, 0.9, 0.5]]), torch.tensor([[40, 3, 7, 12]]), 3)
    assert i.tolist() == [[7, 3, 12]] and torch.equal(s, torch.tensor([[0.9, 0.5, 0.5]]))


@pytest.mark.skipif(not torch.cuda.is_available(), reason="no CUDA GPU here (runs in setup on the owner's GPU)")
def test_presearch_on_cuda_selects_the_exact_entries():
    """On the GPU (the real fp16 tensor-core product, also inside the trainers' fp16 autocast): the same entries as
    the exact float32 read, and r within float32 rounding; records which fp16 GEMM ran."""
    n = 3 * 4096 + 7
    cfg = _cfg(1024, 4096, 8, 64)
    bank = MemoryBank(_bipolar(n, 1024, 500), _bipolar(n, 1024, 501), torch.arange(n) + 1).to("cuda")
    h = torch.randn(4, 16, cfg.hidden_size, generator=torch.Generator().manual_seed(5)).cuda()
    rd = _reader(cfg).cuda()
    exact = copy.deepcopy(rd)
    exact.presearch = "off"
    assert rd.uses_presearch(torch.device("cuda")) and not exact.uses_presearch(torch.device("cuda"))
    for ctx in (torch.autocast("cuda", enabled=False), torch.autocast("cuda", dtype=torch.float16)):
        with ctx, torch.no_grad():
            r0, i0 = exact(h, bank)
            r1, i1 = rd(h, bank)
        assert torch.equal(i0["ids"].sort(-1).values, i1["ids"].sort(-1).values)
        assert torch.allclose(r0, r1, rtol=0, atol=1e-6)
    assert C.PRESEARCH_GEMM_MODE in ("out_dtype", "fp16_out")


# =========================================================================== (2) gradients

def test_presearch_gradients_flow_to_w_q_w_o_and_the_input():
    cfg = _cfg(64, 16, 4, 16)
    bank = MemoryBank(_bipolar(60, 64, 1), _bipolar(60, 64, 2), torch.arange(60))
    rd = _reader(cfg)
    h0 = torch.randn(2, 4, cfg.hidden_size, generator=torch.Generator().manual_seed(3))
    r, info, g = _read(rd, bank, h0, True)
    for k in ("W_q", "W_o", "h"):
        assert g[k] is not None and bool(torch.isfinite(g[k]).all()) and float(g[k].abs().sum()) > 0, k
    # the stored codes get no gradient and stay int8
    assert bank.key_codes.dtype == torch.int8 and not bank.key_codes.requires_grad
    # a finite-difference check of dr/dW_q along one direction (the selection is locally constant)
    rd2 = copy.deepcopy(rd)
    rd2.presearch_cpu = True
    h = torch.randn(1, 2, cfg.hidden_size, generator=torch.Generator().manual_seed(4), dtype=torch.float32)
    G = torch.linspace(-1, 1, cfg.hidden_size * 2).view(1, 2, -1)
    rd2.zero_grad()
    r, _ = rd2(h, bank)
    (r * G).sum().backward()
    d = torch.randn_like(rd2.W_q.weight) * 1e-3
    with torch.no_grad():
        base = float((rd2(h, bank)[0] * G).sum())
        rd2.W_q.weight += d
        moved = float((rd2(h, bank)[0] * G).sum())
    assert moved - base == pytest.approx(float((rd2.W_q.weight.grad * d).sum()), rel=0.05, abs=1e-6)


# =========================================================================== (3) bounded rescoring

def test_rescoring_query_chunks_stay_within_the_byte_bound(monkeypatch):
    cfg = _cfg(64, 16, 4, 16)
    bank = MemoryBank(_bipolar(200, 64, 5), _bipolar(200, 64, 6), torch.arange(200))
    rd = _reader(cfg)
    h = torch.randn(3, 50, cfg.hidden_size, generator=torch.Generator().manual_seed(6))       # 150 queries
    ref = _read(rd, bank, h, True)
    bound = 16 * 16 * 64 * 4                                                 # 16 queries x M 16 x K 64 x 4 bytes
    monkeypatch.setattr(C, "PRESEARCH_RESCORE_BYTES", bound)
    shapes = []
    real = C._UnitRows.keys_at

    def spy(self, idx):
        out = real(self, idx)
        shapes.append(tuple(out.shape))
        return out

    monkeypatch.setattr(C._UnitRows, "keys_at", spy)
    got = _read(rd, bank, h, True)
    rescoring = [s for s in shapes if len(s) == 3 and s[1] == 16]           # [nq, M, K] gathers
    assert len(rescoring) == 10 and all(s[0] <= 16 for s in rescoring)      # ceil(150 / 16) chunks
    assert all(s[0] * s[1] * s[2] * 4 <= bound for s in rescoring)
    _assert_equal_reads(ref, got)                                           # chunking changes nothing
    # the registered sizes: 256 queries per chunk at M 64, K 1024 (64 MB); score blocks of 256 MB
    monkeypatch.setattr(C, "PRESEARCH_RESCORE_BYTES", 64 * 2 ** 20)
    assert C.presearch_rescore_queries(64, 1024) == 256
    assert C.presearch_block_rows(8192, 4096) == 8192 and C.presearch_block_rows(2048, 4096) == 32768
    assert C.presearch_block_rows(1, 4096) == C.PRESEARCH_MAX_BLOCK_ROWS
    assert C.presearch_block_rows(10 ** 6, 4096) == 4096


# =========================================================================== CPU and "off" keep the exact path

def test_cpu_and_off_keep_the_exact_path(monkeypatch):
    s1 = ModelConfig.preset("s1")
    rd = MemoryReader(s1)
    assert rd.uses_presearch(torch.device("cuda")) and not rd.uses_presearch(torch.device("cpu"))
    off = MemoryReader(ModelConfig.preset("tiny"))
    assert not off.uses_presearch(torch.device("cuda")) and not off.uses_presearch("cpu")
    off.presearch_cpu = True
    assert not off.uses_presearch("cpu")                                     # off stays off
    zero = MemoryReader(ModelConfig.preset("tiny"))
    zero.presearch = "fp16"                                                  # a reader with M = 0 is off
    assert zero.presearch_m == 0 and not zero.uses_presearch(torch.device("cuda"))
    # a read on CPU never touches the pre-search
    monkeypatch.setattr(C._UnitRows, "key_rows16", lambda *a, **k: pytest.fail("pre-search on CPU"))
    monkeypatch.setattr(C, "presearch_scores", lambda *a, **k: pytest.fail("pre-search on CPU"))
    cfg = _cfg(64, 16, 4, 16)
    bank = MemoryBank(_bipolar(40, 64, 9), _bipolar(40, 64, 10), torch.arange(40))
    _reader(cfg)(torch.randn(2, 3, cfg.hidden_size), bank)


def test_presearch_scores_on_cpu_are_the_fp16_operands_summed_in_float32():
    g = torch.Generator().manual_seed(12)
    q = torch.randn(5, 64, generator=g)
    q16 = (q / q.norm(dim=-1, keepdim=True)).half()
    k16 = (_bipolar(30, 64, 13) / 8.0).half()                               # +-1/8 exactly
    got = C.presearch_scores(q16, k16)
    assert got.dtype == torch.float32 and torch.equal(got, q16.float() @ k16.float().T)
    rows = MemoryBank(_bipolar(30, 1024, 14), _bipolar(30, 1024, 15), torch.arange(30)).rows(torch.device("cpu"))
    k = rows.key_rows16(0, 30)
    assert k.dtype == torch.float16 and set(k.unique().tolist()) == {-1 / 32, 1 / 32}   # exact in fp16


def test_fp32_accumulation_scope_restores_the_cuda_matmul_flags():
    m = torch.backends.cuda.matmul
    try:
        before = m.allow_fp16_reduced_precision_reduction
    except (AttributeError, RuntimeError):                                   # pragma: no cover - torch without it
        pytest.skip("this torch has no allow_fp16_reduced_precision_reduction")
    try:
        m.allow_fp16_reduced_precision_reduction = True
        with C.fp32_accumulation():
            assert m.allow_fp16_reduced_precision_reduction in (False, (False, False))
            if hasattr(m, "allow_fp16_accumulation"):
                assert not m.allow_fp16_accumulation
        assert m.allow_fp16_reduced_precision_reduction in (True, (True, True))
    finally:
        m.allow_fp16_reduced_precision_reduction = before


_REAL_MM = torch.mm


def _fake_mm(fail_with_out_dtype: BaseException | None, calls: list):
    real = _REAL_MM

    def mm(a, b, *args, **kw):
        calls.append(sorted(kw))
        if "out_dtype" in kw:
            if fail_with_out_dtype is not None:
                raise fail_with_out_dtype
            return real(a.float(), b.float())
        return real(a, b)
    return mm


def test_gemm_mode_is_decided_by_a_capability_check_and_never_by_out_of_memory(monkeypatch):
    """An out-of-memory error (a RuntimeError subclass) is raised and never switches the pre-search to the fp16
    output fallback; only a refusal of ``out_dtype`` does. The mode is decided once, by an 8 x 8 product."""
    oom = getattr(torch, "OutOfMemoryError", None) or torch.cuda.OutOfMemoryError
    assert issubclass(oom, RuntimeError)
    q16, k16 = torch.randn(4, 8).half(), torch.randn(6, 8).half()
    # out of memory in the capability check: raised, the mode stays undecided
    monkeypatch.setattr(C, "PRESEARCH_GEMM_MODE", None)
    calls: list = []
    monkeypatch.setattr(torch, "mm", _fake_mm(oom("CUDA out of memory. Tried to allocate 2.00 MiB"), calls))
    with pytest.raises(oom):
        C.presearch_gemm_mode("cpu")
    assert C.PRESEARCH_GEMM_MODE is None
    # an out-of-memory RuntimeError by message only: also raised
    monkeypatch.setattr(torch, "mm", _fake_mm(RuntimeError("CUDA error: out of memory"), calls))
    with pytest.raises(RuntimeError, match="out of memory"):
        C.presearch_gemm_mode("cpu")
    assert C.PRESEARCH_GEMM_MODE is None
    # out_dtype works: "out_dtype"; then out of memory in a real block is raised and the mode stays
    calls.clear()
    monkeypatch.setattr(torch, "mm", _fake_mm(None, calls))
    assert C.presearch_gemm_mode("cpu") == "out_dtype" and calls == [["out_dtype"]]
    out = C._presearch_gemm(q16, k16)
    assert out.dtype == torch.float32 and calls[-1] == ["out_dtype"]
    monkeypatch.setattr(torch, "mm", _fake_mm(oom("CUDA out of memory"), calls))
    with pytest.raises(oom):
        C._presearch_gemm(q16, k16)
    assert C.PRESEARCH_GEMM_MODE == "out_dtype"
    # a torch that refuses out_dtype: "fp16_out", decided once; the product then runs without it
    for refusal in (TypeError("mm() got an unexpected keyword argument 'out_dtype'"),
                    NotImplementedError("out_dtype"), RuntimeError("out_dtype is not supported for this dtype")):
        monkeypatch.setattr(C, "PRESEARCH_GEMM_MODE", None)
        calls.clear()
        monkeypatch.setattr(torch, "mm", _fake_mm(refusal, calls))
        assert C.presearch_gemm_mode("cpu") == "fp16_out"
        assert C._presearch_gemm(q16, k16).dtype == torch.float32 and calls == [["out_dtype"], []]
        assert C.presearch_gemm_mode("cpu") == "fp16_out" and len(calls) == 2          # not checked again


def test_read_mode_record_for_manifests_and_probe(monkeypatch):
    s1 = ModelConfig.preset("s1")
    assert C.presearch_read_mode(s1, "cpu") == {"presearch": "fp16", "m": 64, "on_this_device": False,
                                                "gemm_mode": None}
    assert C.presearch_read_mode(ModelConfig.preset("tiny"), "cpu")["presearch"] == "off"
    if not torch.cuda.is_available():
        monkeypatch.setattr(C, "presearch_gemm_mode", lambda d: pytest.fail("no GEMM check without CUDA"))
        assert C.presearch_read_mode(s1, "cuda")["on_this_device"] is False


# =========================================================================== (4) config and FREEZE wiring

def test_presearch_config_fields_presets_and_validation():
    s1, smoke, tiny = ModelConfig.preset("s1"), ModelConfig.preset("smoke"), ModelConfig.preset("tiny")
    assert (s1.memory_presearch, s1.memory_presearch_m) == ("fp16", 64)
    assert (smoke.memory_presearch, smoke.memory_presearch_m) == ("fp16", 64)
    assert (tiny.memory_presearch, tiny.memory_presearch_m) == ("off", 0)
    assert (s1.memory_top_k, s1.memory_chunk, s1.hv_dim) == (8, 4096, 1024)  # the read itself is unchanged
    for bad in (dict(memory_presearch="fp8"), dict(memory_presearch_m=-1), dict(memory_presearch_m=4)):
        with pytest.raises(ValueError, match="memory_presearch"):
            ModelConfig.preset("s1", **bad)
    # the two fields are one pair: a mismatched pair is refused, never quietly read as exact scoring on CUDA
    for bad in (dict(memory_presearch="fp16", memory_presearch_m=0), dict(memory_presearch="off", memory_presearch_m=64),
                dict(memory_presearch="off", memory_presearch_m=8)):
        with pytest.raises(ValueError, match="disagree"):
            ModelConfig.preset("s1", **bad)
        with pytest.raises(ValueError, match="disagree"):
            ModelConfig.preset("tiny", **bad)
    ModelConfig.preset("s1", memory_presearch="off", memory_presearch_m=0)  # exact scoring: allowed
    ModelConfig.preset("s1", memory_presearch_m=8)                           # M = k is allowed
    d = s1.to_dict()
    assert d["memory_presearch"] == "fp16" and ModelConfig.from_dict(d) == s1
    old = {k: v for k, v in d.items() if not k.startswith("memory_presearch")}
    assert ModelConfig.from_dict(old).memory_presearch == "off"              # a config written before: exact reads


def test_presearch_is_part_of_the_shared_config_hash(tmp_path: Path):
    """The s1 preset's pre-search is a registered change: it enters every run's config and the shared config hash
    that FREEZE.md records (gate G2)."""
    plans = X.build_plans("s1", X.ARMS, list(X.STUDY_SEEDS), tmp_path / "p", FROZEN["arms"], amp=True, study=True)
    assert all(p.config_dict()["model"]["memory_presearch"] == "fp16" for p in plans)
    assert all(p.config_dict()["model"]["memory_presearch_m"] == 64 for p in plans)
    shared = {X.shared_config_sha256(p.config_dict()) for p in plans}
    assert len(shared) == 1
    other = copy.deepcopy(plans[0].config_dict())
    other["model"]["memory_presearch_m"] = 32
    assert X.shared_config_sha256(other) not in shared


LOCAL_FROZEN = {**FROZEN, "gpu": LOCAL_GPU, "usd_per_hour": 0.075, "local_limits": "none"}


def test_freeze_local_limits_valid_only_on_the_local_gpu(tmp_path: Path, monkeypatch):
    assert X.check_frozen_local_limits(LOCAL_FROZEN) is True
    assert X.check_frozen_local_limits(FROZEN) is False                      # missing: the RunPod path
    assert X.check_frozen_local_limits({**LOCAL_FROZEN, "gpu": "nvidia geforce  rtx 2060 super"}) is True
    for bad, match in ((dict(local_limits="unlimited"), "must be"), (dict(local_limits=None), "must be"),
                       (dict(local_limits=True), "must be"), (dict(gpu="NVIDIA GeForce RTX 5090"), "local GPU"),
                       (dict(gpu="NVIDIA A40"), "local GPU")):
        with pytest.raises(LR.HardRuleError, match=match):
            X.check_frozen_local_limits({**LOCAL_FROZEN, **bad})
    # through the study guard: a committed FREEZE.md with the field on a rented GPU is refused before anything runs
    repo, _ = _study_repo(tmp_path, monkeypatch, block={**FROZEN, "local_limits": "none"})
    out = repo / "experiments" / "s1" / "results" / "s"
    with pytest.raises(LR.HardRuleError, match="local GPU path"):
        X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, device="cuda",
                        git={"dirty_outside_out": False, "changes": []})
    assert not out.exists()


def test_local_freeze_passes_the_study_guard(tmp_path: Path, monkeypatch):
    repo, _ = _study_repo(tmp_path, monkeypatch, block=LOCAL_FROZEN)
    out = repo / "experiments" / "s1" / "results" / "s"
    g = X.check_request("s1", X.ARMS, list(X.STUDY_SEEDS), True, out, device="cuda",
                        git={"dirty_outside_out": False, "changes": []})
    assert g["study"] and g["freeze"]["local_limits"] == "none"


def test_hard_rule_refusals_are_unchanged(tmp_path: Path, data_dir: Path):
    """s1 without --study, a study seed with smoke, --study with smoke; the probe with a study seed or --study."""
    for argv, match in ((["--config", "s1", "--seeds", "900"], "only with --study"),
                        (["--config", "smoke", "--seeds", "101"], "study seeds"),
                        (["--config", "smoke", "--seeds", "900", "--study"], "s1 only")):
        args = X.build_parser().parse_args([*argv, "--data", str(data_dir), "--out", str(tmp_path / "dev-x")])
        args.argv = []
        with pytest.raises(LR.HardRuleError, match=match):
            X.run_experiment(args, say=lambda m: None)
    for extra in (["--seeds", "101"], ["--seeds", "900", "--study"]):
        args = X.build_parser().parse_args(["--timing-probe", "--config", "s1", "--data", str(data_dir), "--out",
                                            str(tmp_path / "dev-probe-x"), "--device", "cpu", *extra])
        args.argv = []
        with pytest.raises(LR.HardRuleError):
            X.run_experiment(args, say=lambda m: None)
    assert not (tmp_path / "dev-x").exists() and not (tmp_path / "dev-probe-x").exists()


# =========================================================================== (5) the local harness: no cap, K1, pause

class _Stop(Exception):
    pass


def _study_args(out: Path, data: Path):
    args = X.build_parser().parse_args(["--config", "s1", "--study", "--data", str(data), "--out", str(out),
                                        "--seeds", "101,102,103", "--device", "cuda"])
    args.argv = []
    return args


def _stand_in_study(monkeypatch, freeze: dict) -> None:
    monkeypatch.setattr(X, "check_request", lambda *a, **k: {"label": "study", "study": True,
                                                              "freeze_sha256": "c" * 64, "freeze": freeze})
    monkeypatch.setattr(X, "check_study_inputs", lambda *a, **k: None)
    monkeypatch.setattr(X, "environment", lambda device, amp: {"gpu_name": LOCAL_GPU})


@pytest.mark.parametrize("local", [False, True])
def test_local_study_gets_no_cap_and_no_k1_watch(local: bool, tmp_path: Path, monkeypatch):
    """Every run of a local study is trained without a wall-clock cap and without the K1 watcher; without the field
    the same FREEZE.md (same GPU) gets the cap of section 6 and K1 on A101, as before."""
    seen: dict[str, tuple] = {}

    def fake(plan, data_dir, device, guard, cap_s, freeze_path, say, verbose=True, watch=None):
        seen[plan.name] = (cap_s, watch)
        if plan.name == "D-s103":
            raise _Stop
        return {"status": "trained", "wall_s": 3600.0, "capped": False, "evaluated": True, "train_dir": "."}

    freeze = {**LOCAL_FROZEN} if local else {k: v for k, v in LOCAL_FROZEN.items() if k != "local_limits"}
    _stand_in_study(monkeypatch, freeze)
    monkeypatch.setattr(X, "ensure_trained", fake)
    lines: list[str] = []
    with pytest.raises(_Stop):
        X.run_experiment(_study_args(tmp_path / "study", tmp_path), say=lines.append)
    assert len(seen) == 12
    if local:
        assert all(cap is None and watch is None for cap, watch in seen.values()), seen
        assert any("local path without limits" in ln for ln in lines)
        man = json.loads((tmp_path / "study" / "manifest.json").read_text())
        assert man["limits"]["local_limits"] == "none" and man["limits"]["wall_clock_cap"] is None
        assert man["budget_events"][0]["local_limits"] == "none" and man["k1"] is None
    else:
        assert seen["A-s101"][0] == 72 * 3600.0 and seen["A-s101"][1] is not None
        assert all(watch is None for name, (cap, watch) in seen.items() if name != "A-s101")
        assert all(cap == 3 * 3600.0 for name, (cap, watch) in seen.items() if name != "A-s101")   # 3 x W_A
        assert "limits" not in json.loads((tmp_path / "study" / "manifest.json").read_text())


def _slow_trainer(calls: list, per_step_s: float, steps: int, sleep_s: float = 0.004):
    """A stand-in trainer that honours SIGINT like the real ones (dev/smoke, not study): one log record per step
    with a synthetic elapsed_s, ``steps`` steps unless interrupted."""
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
                while step < steps and not flag["stop"]:
                    step += 1
                    f.write(json.dumps({"step": step, "elapsed_s": step * per_step_s}) + "\n")
                    f.flush()
                    _time.sleep(sleep_s)
        finally:
            signal.signal(signal.SIGINT, old)
        status = "interrupted" if flag["stop"] else "completed"
        (d / "ckpt" / "last.pt").write_bytes(b"w")
        (d / "config.json").write_text(json.dumps(plan.config_dict()))
        (d / "manifest.json").write_text(json.dumps({"status": status, "final": {"step": step},
                                                     "data": {"manifest_sha256": "f" * 64}, "batch_sha256": "d"}))
        return {"status": status, "out": str(d)}
    return trainer


def _stop_at_b101(evals: list):
    inner = _fake_evaluate(evals)

    def evaluate(plan, *a, **k):
        if plan.name == "B-s101":
            raise _Stop
        return inner(plan, *a, **k)
    return evaluate


@pytest.mark.parametrize("local", [False, True])
def test_local_study_is_never_stopped_for_time(local: bool, tmp_path: Path, monkeypatch):
    """The real ensure_trained with a stand-in trainer (dev/smoke, not study) and the 72 h cap shrunk to 0.3 s:
    without the field A101 is capped; with it A101 trains all its steps."""
    calls: list = []
    freeze = {**LOCAL_FROZEN} if local else {k: v for k, v in LOCAL_FROZEN.items() if k != "local_limits"}
    _stand_in_study(monkeypatch, freeze)
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _slow_trainer(calls, per_step_s=0.001, steps=300))
    monkeypatch.setattr(X, "evaluate_run", _stop_at_b101([]))
    monkeypatch.setattr(X, "CAP_HOURS", 0.3 / 3600)
    monkeypatch.setattr(X, "K1_STEP_DEFAULT", 10 ** 9)                       # K1 is the next test
    with pytest.raises(_Stop):
        X.run_experiment(_study_args(tmp_path / "study", tmp_path), say=lambda m: None)
    st = json.loads((tmp_path / "study" / "runs" / "A-s101" / "harness.json").read_text())
    if local:
        assert st["status"] == "trained" and not st["capped"] and st["segments"][-1]["step"] == 300
    else:
        assert st["status"] == "capped" and st["capped"] and st["segments"][-1]["step"] < 300


@pytest.mark.parametrize("local", [False, True])
def test_local_study_never_runs_k1(local: bool, tmp_path: Path, monkeypatch, capsys):
    """A101 at 15 s per step (synthetic elapsed: 20,000 steps project 83 h): without the field K1 (time) stops it
    at the check step with exit code 4; with it no K1 check runs and A101 trains on."""
    calls: list = []
    freeze = {**LOCAL_FROZEN} if local else {k: v for k, v in LOCAL_FROZEN.items() if k != "local_limits"}
    _stand_in_study(monkeypatch, freeze)
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _slow_trainer(calls, per_step_s=15.0, steps=150))
    monkeypatch.setattr(X, "evaluate_run", _stop_at_b101([]))
    monkeypatch.setattr(X, "K1_STEP_DEFAULT", 30)
    monkeypatch.setattr(X, "K1_POLL_S", 0.02)
    out = tmp_path / "study"
    if local:
        with pytest.raises(_Stop):
            X.run_experiment(_study_args(out, tmp_path), say=print)
        man = json.loads((out / "manifest.json").read_text())
        assert man["k1"] is None and not any(e["event"] == "k1" for e in man["budget_events"])
        st = json.loads((out / "runs" / "A-s101" / "harness.json").read_text())
        assert st["status"] == "trained" and st["segments"][-1]["step"] == 150
        assert "K1 check" not in capsys.readouterr().out
    else:
        assert X.run_experiment(_study_args(out, tmp_path), say=print) == 4
        man = json.loads((out / "manifest.json").read_text())
        assert man["k1"]["triggered"] and man["k1"]["time"]["triggered"] and calls == ["A-s101"]


@pytest.mark.parametrize("local", [False, True])
def test_local_study_never_pauses_for_budget(local: bool, tmp_path: Path, monkeypatch):
    """A projection far over 60 USD: without the field the harness pauses before A101 (exit code 3); with it it logs
    the electricity spend and the time left and trains."""
    calls: list = []
    proj = {**FROZEN["projection"], "s_per_step": {a: 100.0 for a in X.ARMS}}
    base = {**LOCAL_FROZEN, "usd_per_hour": 1000.0, "projection": proj}
    freeze = base if local else {k: v for k, v in base.items() if k != "local_limits"}
    _stand_in_study(monkeypatch, freeze)
    for rule in X.TRAINERS:
        monkeypatch.setitem(X.TRAINERS, rule, _slow_trainer(calls, per_step_s=0.001, steps=5))
    monkeypatch.setattr(X, "evaluate_run", _stop_at_b101([]))
    lines: list[str] = []
    out = tmp_path / "study"
    if local:
        args = _study_args(out, tmp_path)
        args.budget_usd = 5.0                                                # no effect on the local path
        with pytest.raises(_Stop):
            X.run_experiment(args, say=lines.append)
        assert calls == ["A-s101", "B-s101"]
        assert sum("electricity: spent" in ln and "no budget or time limit" in ln for ln in lines) == 2
        assert any("--budget-usd and --accept-overrun have no effect" in ln for ln in lines)
        man = json.loads((out / "manifest.json").read_text())
        assert man["budget_pause"] is None and not any(e["event"] == "pause" for e in man["budget_events"])
        assert [e["event"] for e in man["budget_events"]] == ["registered", "invocation"]
    else:
        assert X.run_experiment(_study_args(out, tmp_path), say=lines.append) == 3 and calls == []
        assert json.loads((out / "manifest.json").read_text())["budget_pause"]["before_run"] == "A-s101"


# =========================================================================== plan, status, scripts

S1_TIMES = {"A": 5.0, "B": {4: 40.0, 8: 70.0, 16: 130.0}, "C": 9.0, "D": 6.0}       # synthetic, not measured


def test_plan_local_keeps_20000_steps_and_prints_hours_not_k1():
    pr = _probe(LOCAL_GPU, S1_TIMES, ov=0.05)
    res = BU.plan([pr], {"RTX 2060": 0.075}, local=True)
    c = res["chosen"]
    assert c["steps"] == 20000 and c["fits"] and not c["reduced"] and c["tuning"]["grid"] == "full"
    assert res["fragment"]["local_limits"] == "none" and res["fragment"]["steps"] == 20000
    d = c["durations"]
    assert d["run_hours"]["A"] == pytest.approx(20000 * (5.0 + 0.25) / 3600)
    assert d["run_hours"]["B"] == pytest.approx(20000 * (130.0 + 0.25) / 3600)   # n_inf 16 before tuning
    assert d["study_hours"] == pytest.approx(sum(3 * v for v in d["run_hours"].values()) + 12.0)
    text = BU.format_plan(res)
    assert "no time or budget limit" in text and "whole study:" in text and "days" in text
    assert "WARNING: A101 projects" not in text and "fire at step" not in text and "> 72 h" not in text
    assert "fits" in text and "local_limits" in text
    # the same probe without --local: today's plan; at 0.075 USD/h the 60 USD budget does not fit even at 10,000
    # steps (no GPU type chosen), at 0.01 USD/h it does, without the local field
    assert BU.plan([pr], {"RTX 2060": 0.075})["chosen"] is None
    old = BU.plan([pr], {"RTX 2060": 0.01})
    assert "local_limits" not in old["fragment"] and "no time or budget limit" not in BU.format_plan(old)
    # after tuning: B at its selected n_inf; a probe of another GPU is refused with --local
    res = BU.plan([pr], {"RTX 2060": 0.075}, local=True, tuning_done=True, b_inference_iters=8)
    assert res["chosen"]["durations"]["run_hours"]["B"] == pytest.approx(20000 * 70.25 / 3600)
    with pytest.raises(ValueError, match="RTX 2060 Super"):
        BU.plan([_probe("NVIDIA GeForce RTX 5090", S1_TIMES)], {"RTX 5090": 0.7}, local=True)


def test_plan_refuses_a_local_probe_made_before_amendment_4_and_warns_on_runpod():
    """probe.json records the memory read mode it timed; a probe without it (made before Amendment 4: the exact
    float32 scoring) or with another mode than the s1 preset's is refused by plan --local and flagged on RunPod."""
    good = _probe(LOCAL_GPU, S1_TIMES, ov=0.05)
    assert BU.probe_read_mode_issue(good) is None
    old = {k: v for k, v in good.items() if k != "memory_read"}
    off = {**good, "memory_read": {"s1": {"presearch": "off", "m": 0, "on_this_device": False, "gemm_mode": None}}}
    m32 = {**good, "memory_read": {"s1": {"presearch": "fp16", "m": 32, "on_this_device": True,
                                          "gemm_mode": "out_dtype"}}}
    cpu = {**good, "memory_read": {"s1": {"presearch": "fp16", "m": 64, "on_this_device": False,
                                          "gemm_mode": None}}}
    for bad, needle in ((old, "predates PREREG.md Amendment 4"), (off, "registers 'fp16' with M 64"),
                        (m32, "registers 'fp16' with M 64"), (cpu, "did not run the fp16 pre-search")):
        assert needle in BU.probe_read_mode_issue(bad)
        with pytest.raises(ValueError, match="run the timing probe again"):
            BU.plan([bad], {"RTX 2060": 0.075}, local=True)
        res = BU.plan([{**bad, "gpu_name": "NVIDIA A40"}], {"A40": 0.4})          # RunPod: a warning, not a refusal
        assert res["candidates"][0]["read_mode_warning"]
        assert "WARNING: the probe of 'NVIDIA A40'" in BU.format_plan(res)
    res = BU.plan([{**good, "gpu_name": "NVIDIA A40"}], {"A40": 0.4})
    assert res["candidates"][0]["read_mode_warning"] is None and "WARNING: the probe" not in BU.format_plan(res)


def test_status_report_on_the_local_path_has_no_budget_line(tmp_path: Path, capsys):
    led = tmp_path / "ledger.jsonl"
    BU.ledger_append(led, "add", "manual", usd=1.25)
    freeze = tmp_path / "FREEZE.md"
    freeze.write_text("# F\n\n```freeze-json\n" + json.dumps(LOCAL_FROZEN) + "\n```\n")
    assert BU.main(["ledger", "--file", str(led), "report", "--freeze", str(freeze)]) == 0
    out = capsys.readouterr().out
    assert "no time or budget limit" in out and "days" in out and "of 60" not in out and "over budget" not in out
    runpod = tmp_path / "FREEZE-runpod.md"
    runpod.write_text("# F\n\n```freeze-json\n" + json.dumps({**FROZEN, "usd_per_hour": 1000.0}) + "\n```\n")
    assert BU.main(["ledger", "--file", str(led), "report", "--freeze", str(runpod)]) == 5   # today's warning
    assert "over budget" in capsys.readouterr().out


def _bash(args: list[str], env: dict):
    full = {**os.environ, **env}
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "UCM_LOCAL", "UCM_WORKSPACE", "UCM_HOST_WORD"):
        if k not in env:
            full.pop(k, None)
    return subprocess.run(["bash", *args], capture_output=True, text=True, env=full, timeout=300)


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is needed")


@needs_bash
def test_local_script_plans_with_local_and_runs_bench_read(tmp_path: Path):
    ws = tmp_path / "ws"
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_CUDA_TAG": "", "HOME": str(tmp_path)}
    for phase in ("plan", "probe", "tune"):
        r = _bash([str(LOCAL), phase, "--dry-run", "--usd-per-hour", "0.075"], env)
        assert r.returncode == 0, (phase, r.stderr)
        plans = [ln for ln in r.stdout.splitlines() if "ucm.budget plan" in ln]
        assert plans and all("--local" in ln for ln in plans), (phase, plans)
        assert "72 h" not in r.stdout and "K1" not in r.stdout, phase
    r = _bash([str(LOCAL), "bench-read", "--dry-run", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 0, r.stderr
    assert "bench_memory_read.py --device cuda --entries 944173" in r.stdout and "dev benchmark, not study" in r.stdout
    assert r.stdout.index("would check with") < r.stdout.index("bench_memory_read.py")      # after the GPU check
    assert "data_cache" not in [ln for ln in r.stdout.splitlines() if "bench_memory_read.py" in ln][0]
    r = _bash([str(LOCAL), "study", "--dry-run", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 0 and "--budget-usd" not in r.stdout and "--accept-overrun" not in r.stdout
    assert "no time cap, no K1, no budget pause" in r.stdout
    # RunPod mode: its plan has no --local
    r = _bash([str(RUNPOD), "plan", "--dry-run", "--usd-per-hour", "0.4", "--price", "A40=0.4"],
              {**env, "UCM_WORKSPACE": str(tmp_path / "pod")})
    assert r.returncode == 0 and "--local" not in r.stdout
    assert not ws.exists()


def _smi(d: Path, header: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    smi = d / "nvidia-smi"
    smi.write_text("#!/usr/bin/env bash\n"
                   "case \"$*\" in *query-gpu*) echo 'NVIDIA GeForce RTX 2060 SUPER' ;;\n"
                   f"  *) echo '{header}' ;; esac\n")
    smi.chmod(0o755)
    return d


@needs_bash
@pytest.mark.parametrize("header,ok", [
    ("| NVIDIA-SMI 576.02   Driver Version: 576.02   CUDA Version: 12.9 |", True),
    ("| NVIDIA-SMI 620.85.01              KMD Version: 621.47        CUDA UMD Version: 13.5     |", True),
    ("| NVIDIA-SMI 560.10              KMD Version: 561.00        CUDA UMD Version: 12.6     |", False),
])
def test_driver_check_reads_old_and_new_nvidia_smi_headers(header: str, ok: bool, tmp_path: Path):
    bin_dir = _smi(tmp_path / "bin", header)
    env = {"UCM_WORKSPACE": str(tmp_path / "ws"), "GITHUB_TOKEN": "", "UCM_CUDA_TAG": "", "HOME": str(tmp_path),
           "PATH": f"{bin_dir}:{os.environ['PATH']}", "UCM_WSL_HOST_DRIVE": str(tmp_path), "UCM_DISK_NEED_GB": "1"}
    r = _bash([str(LOCAL), "setup", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 2
    if ok:
        assert "give --ref" in r.stderr and "could not read the driver" not in r.stderr
    else:
        assert "supports CUDA 12.6" in r.stderr


# =========================================================================== probe progress, bench script

def test_probe_prints_progress_every_10_steps(tmp_path: Path, data_dir: Path):
    lines: list[str] = []
    t = PR.time_variant("tiny", "A", {}, 900, data_dir, tmp_path / "cache", "cpu", False, 23, 3, None,
                        progress=lines.append, what="tiny A")
    assert t["steps_measured"] == 20
    assert [ln.split("step ")[1].split(",")[0] for ln in lines] == ["10/23", "20/23", "23/23"]
    assert all(ln.startswith(f"[{PR.PROBE_LABEL}] tiny A: step ") and "s elapsed" in ln and "s/step so far" in ln
               for ln in lines)


def test_bench_script_runs_at_a_small_size_and_never_reads_study_data(tmp_path: Path):
    out = tmp_path / "bench.json"
    import sys

    r = subprocess.run([sys.executable, str(BENCH), "--device", "cpu", "--entries", "3000", "--k-dim", "256",
                        "--queries", "40", "--kinds", "random,near", "--m", "8,16", "--repeats", "1",
                        "--dup-frac", "0.3", "--dup-group", "30,70", "--out", str(out)], capture_output=True,
                       text=True, timeout=600)
    assert r.returncode == 0, r.stderr
    assert all(ln.startswith("[dev benchmark, not study]") for ln in r.stdout.splitlines() if ln.strip())
    res = json.loads(out.read_text())
    assert res["label"] == "dev benchmark, not study" and res["bank_entries"] == 3000
    assert res["emulated_presearch_on_cpu"]
    assert {(m["kind"], m["m"]) for m in res["mismatch"]} == {(k, m) for k in ("random", "near") for m in (8, 16)}
    for m in res["mismatch"]:
        assert m["beyond_ties_n"] + m["tie_only_n"] == m["set_differs_n"]
        if m["max_abs_r_diff_same_set"] is not None:
            assert m["max_abs_r_diff_same_set"] < 1e-5                       # the same entries: rounding only
    assert {t["path"] for t in res["timing"]} == {"exact", "presearch"}
    # planted groups of equal keys larger than M: the largest group is reported against M, and the pre-search read
    # the lowest entry ids of every group in every check
    assert res["dup_groups"] == [30, 70] and res["equal_keys"]["largest_group"] >= 70
    assert res["equal_keys"]["larger_than"] == [8, 16]
    assert res["tie_rule_ok"] is True and len(res["tie_rule"]) >= 2 * 2
    assert {r["group_size"] for r in res["tie_rule"]} >= {70} and all(r["ok"] for r in res["tie_rule"])
    assert "held in every check" in r.stdout
    # the dev bank option refuses data that is not the small dev data
    big = tmp_path / "study-like"
    big.mkdir()
    (big / "manifest.json").write_text(json.dumps({"small": False}))
    r = subprocess.run([sys.executable, str(BENCH), "--device", "cpu", "--dev-bank", str(big), "--no-timing"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode != 0 and "small dev data only" in r.stderr


# =========================================================================== the amendment text

def test_prereg_amendment_4_is_an_addition():
    path = UNIFIED / "experiments" / "s1" / "PREREG.md"
    text = path.read_text(encoding="utf-8")
    assert "fail" not in text.lower()
    assert text.count("## Amendment 4 (registered before any study run, 2026-12-19)") == 1
    before, a4 = text.split("## Amendment 4 (registered before any study run, 2026-12-19)", 1)
    assert "## Amendment 3" in before
    flat = " ".join(a4.split())
    for needle in ('"local_limits": "none"', "no wall-clock cap", "no contingency K1", "no budget pause",
                   "M = 64", "lower entry id", "5.6458 s/step", "44.1902 s/step", "76.4083 s/step",
                   "bench-read", "REPORT.md", "fp32 accumulation",
                   # the corrected tie rule, the refused setting pairs, the recorded read mode (review of A4)
                   "however large it is", "provided equal keys get bit-equal pre-search scores",
                   "refuses any other pair", '"memory_read"', "never switches the product to fp16 output"):
        assert needle in flat, needle
    try:
        head = subprocess.run(["git", "-C", str(UNIFIED), "show", "HEAD:./experiments/s1/PREREG.md"],
                              capture_output=True, text=True, timeout=30)
    except OSError:                                                          # pragma: no cover - no git
        return
    if head.returncode == 0 and head.stdout:
        assert text.startswith(head.stdout)                                  # additions only
