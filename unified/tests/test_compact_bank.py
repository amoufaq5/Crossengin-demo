"""PREREG.md Amendment 3: the memory bank's bipolar codes are stored as int8 and rebuilt exactly.

Everything here is dev/smoke, not study: CPU only, tiny presets (or bare readers), dev seeds >= 900, random
banks, the synthetic test data and, when it exists, the small dev data (``small: true``) at ``UCM_DEV_DATA``
(default ``/tmp/claude-0/ucm_data``). The real s1 model never trains here.

What is proven:

* the reader over a compact (int8) bank returns ``torch.equal`` reads, ids, weights, top similarities and
  gradients (W_q, W_o and the input) to a verbatim copy of the float32 ``MemoryBank`` / ``MemoryReader.forward``
  of before Amendment 3 (``OldMemoryBank`` / ``old_forward`` below), for random bipolar banks of sizes around and
  across the scoring chunks, banks with exact similarity ties, and the real small-data training bank;
* a few training steps of each arm A, B, C and D (tiny preset, seed 905) give identical losses, gradients and
  parameters with the old float32 bank and reader and with the compact bank;
* real-valued (``hv_kind="real"``) banks keep the float32 path;
* the RAM-lean host side gives the same numbers as before: a bipolar ``AssociativeMemory`` keeps only its packed
  bit rows and its ``read`` returns the same ids, scores (bit for bit) and order as the old float32 read; the
  codebooks' packed cache returns the same vectors; ``hv.similarity_matrix`` / ``cleanup`` over int8 or packed
  codes equal the old float32 computation; +1/-1 queries (the reasoner's key codes and clean-ups) at K a power
  of 4 are scored block by block with bit-identical scores (they are exact numbers); reasoners sharing one
  packed entity matrix give the same QA traces and learned-parse checks as a reasoner with the float32 matrix of
  before;
* building a bank allocates int8 (about N x K x 2 bytes) and no float32 copy; a memory's RAM per entry holds no
  code copy beyond the packed bits; the probe's padding draws int8 blocks only and is deterministic.
"""

from __future__ import annotations

import copy
import functools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import torch
from torch import nn

from test_train import make_data_dir
from ucm import hv
from ucm import probe as PR
from ucm.memory import AssociativeMemory
from ucm.model import core as C
from ucm.model.config import ModelConfig
from ucm.model.core import MemoryBank, MemoryReader, _no_autocast
from ucm.model.model import UnifiedModel
from ucm.reason import build_memory_from_facts, make_codebooks
from ucm.train import local_rules as LR
from ucm.train import train_bp as TB
from ucm.train import train_ff as FF
from ucm.train import train_hybrid as TH
from ucm.train import train_pc as TP
from ucm.train.data import read_train_facts

UNIFIED = Path(__file__).resolve().parents[1]
SEED = 905                                        # dev seed (>= 900)
DEV_DATA = Path(os.environ.get("UCM_DEV_DATA_FOR_TESTS", "/tmp/claude-0/ucm_data"))


def _dev_data_ok() -> bool:
    try:
        return json.loads((DEV_DATA / "manifest.json").read_text()).get("small") is True
    except (OSError, ValueError):
        return False


# =========================================================================== the reference: the code before A3
# Verbatim copy of ucm/model/core.py's MemoryBank and MemoryReader.forward before Amendment 3 (float32 storage,
# cached float32 unit-norm copies). Only the class names differ; ``old_forward`` is the old method body.

class OldMemoryBank:
    """Fixed snapshot of an ``AssociativeMemory`` for the differentiable reader.

    keys, values: float32 ``[Nm, K]`` (no gradient; stored codes are fixed);
    ids: long ``[Nm]`` -- the AssociativeMemory entry ids, so a read can be
    traced back to its entries. An empty bank has Nm = 0 and the reader
    returns zeros.
    """

    def __init__(self, keys: torch.Tensor, values: torch.Tensor, ids: torch.Tensor):
        """Wrap the three tensors (shapes checked; tensors detached)."""
        keys = torch.as_tensor(keys).detach().to(torch.float32)
        values = torch.as_tensor(values).detach().to(torch.float32)
        ids = torch.as_tensor(ids).detach().to(torch.long)
        if keys.dim() != 2 or values.shape != keys.shape or ids.shape != (keys.shape[0],):
            raise ValueError(f"MemoryBank shapes do not match: keys {tuple(keys.shape)}, "
                             f"values {tuple(values.shape)}, ids {tuple(ids.shape)}")
        self.keys, self.values, self.ids = keys, values, ids
        self._unit: dict[str, tuple[torch.Tensor, torch.Tensor, torch.Tensor]] = {}

    @property
    def dim(self) -> int:
        """Hypervector length K."""
        return int(self.keys.shape[1])

    @classmethod
    def empty(cls, hv_dim: int, device: torch.device | str | None = None) -> "OldMemoryBank":
        """Bank with no entries."""
        z = torch.zeros(0, int(hv_dim), device=device)
        return cls(z, z.clone(), torch.zeros(0, dtype=torch.long, device=device))

    @classmethod
    def from_memory(cls, memory: "AssociativeMemory", include_candidates: bool = False,
                    include_contested: bool = False, min_mean: float | None = None,
                    device: torch.device | str | None = None) -> "OldMemoryBank":
        """Snapshot the entries that ``memory.read`` could return with the
        same flags (uses only public API: ``ids``, ``readable``, ``get``;
        ``min_mean`` filters on ``Entry.mean``). Rows ordered by entry id.
        Rebuild the bank after editing the memory."""
        keys, values, ids = [], [], []
        for entry_id in memory.ids():
            if not memory.readable(entry_id, include_candidates=include_candidates,
                                   include_contested=include_contested):
                continue
            e = memory.get(entry_id)
            if min_mean is not None and e.mean < min_mean:
                continue
            keys.append(e.key)
            values.append(e.value)
            ids.append(int(entry_id))
        if not ids:
            return cls.empty(memory.dim, device=device)
        return cls(torch.stack(keys), torch.stack(values), torch.tensor(ids, dtype=torch.long)).to(
            device if device is not None else "cpu")

    def to(self, device: torch.device | str) -> "OldMemoryBank":
        """Copy on ``device``."""
        return OldMemoryBank(self.keys.to(device), self.values.to(device), self.ids.to(device))

    def unit(self, device: torch.device) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Cached (unit-norm keys, unit-norm values, ids) on ``device`` (no grad)."""
        key = str(device)
        if key not in self._unit:
            k = self.keys.to(device)
            v = self.values.to(device)
            self._unit[key] = (k / k.norm(dim=-1, keepdim=True).clamp_min(1e-8),
                               v / v.norm(dim=-1, keepdim=True).clamp_min(1e-8),
                               self.ids.to(device))
        return self._unit[key]

    def __len__(self) -> int:
        """Number of entries Nm."""
        return int(self.keys.shape[0])


def old_forward(self, h: torch.Tensor, bank: MemoryBank | None) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
    """h ``[..., H]`` -> ``(r [..., H], info)`` with info keys
    "ids" ``[..., k]`` long (bank entry ids, -1 none), "weights"
    ``[..., k]``, "top_sim" ``[...]``."""
    lead = h.shape[:-1]
    dev = h.device
    ids_out = torch.full((*lead, self.k), -1, dtype=torch.long, device=dev)
    w_out = torch.zeros(*lead, self.k, device=dev)
    if bank is None or len(bank) == 0:
        return torch.zeros(*lead, self.H, device=dev), {"ids": ids_out, "weights": w_out,
                                                         "top_sim": torch.zeros(lead, device=dev)}
    if bank.dim != self.K:
        raise ValueError(f"memory bank has K={bank.dim}, model expects hv_dim={self.K}")
    keys_u, vals_u, bank_ids = bank.unit(dev)
    kk = min(self.k, len(bank))
    with _no_autocast(dev.type):
        q = nn.functional.linear(h.float(), self.W_q.weight.float())
        qn = q / q.norm(dim=-1, keepdim=True).clamp_min(1e-8)
        flat = qn.reshape(-1, self.K)
        with torch.no_grad():
            best_s = best_i = None
            fd = flat.detach()
            for s0 in range(0, len(bank), self.chunk):
                sims = fd @ keys_u[s0:s0 + self.chunk].T
                ts, ti = sims.topk(min(kk, sims.shape[1]), dim=-1)
                ti = ti + s0
                if best_s is None:
                    best_s, best_i = ts, ti
                else:
                    cs, ci = torch.cat([best_s, ts], dim=-1), torch.cat([best_i, ti], dim=-1)
                    best_s, order = cs.topk(min(kk, cs.shape[-1]), dim=-1)
                    best_i = torch.gather(ci, -1, order)
        sel_keys = keys_u[best_i]                                  # [n, kk, K]
        sim = (flat[:, None, :] * sel_keys).sum(dim=-1)            # [n, kk] (grad to W_q)
        w = torch.softmax(sim / self.temperature, dim=-1)
        val = (w[..., None] * vals_u[best_i]).sum(dim=-2)          # [n, K]
        r = nn.functional.linear(val, self.W_o.weight.float()).view(*lead, self.H)
    ids_out[..., :kk] = bank_ids[best_i].view(*lead, kk)
    w_out = torch.cat([w.detach().view(*lead, kk), w_out[..., kk:]], dim=-1)
    return r, {"ids": ids_out, "weights": w_out, "top_sim": sim.detach().max(dim=-1).values.view(lead)}


def old_bank_from_stored_bits(memory: AssociativeMemory) -> OldMemoryBank:
    """The float32 bank the code before Amendment 3 built: its RAM cache held ``decode(stored row)`` of the
    packed bits (``_store_codes``), and ``from_memory`` stacked those rows in entry-id order, readable entries
    only. Rebuilt here from the packed bit store, independent of the new int8 cache."""
    keys, values, ids = [], [], []
    for entry_id in memory.ids():
        if not memory.readable(entry_id):
            continue
        slot = memory._entries[entry_id].slot
        keys.append(memory._keys.decode(memory._keys.arr[slot][None, :])[0])
        values.append(memory._values.decode(memory._values.arr[slot][None, :])[0])
        ids.append(int(entry_id))
    return OldMemoryBank(torch.stack(keys), torch.stack(values), torch.tensor(ids, dtype=torch.long))


# =========================================================================== helpers

def _cfg(K: int, chunk: int, top_k: int, preset: str = "tiny") -> ModelConfig:
    return ModelConfig.preset(preset, hv_dim=K, memory_chunk=chunk, memory_top_k=top_k)


def _reader(cfg: ModelConfig, seed: int = SEED) -> MemoryReader:
    torch.manual_seed(seed)
    r = MemoryReader(cfg)
    nn.init.normal_(r.W_o.weight, std=0.05)          # W_o starts at 0; give it values so its gradient is non-trivial
    return r


def _bipolar(n: int, K: int, seed: int) -> torch.Tensor:
    g = torch.Generator().manual_seed(seed)
    return torch.randint(0, 2, (n, K), generator=g).float().mul_(2).sub_(1)


def _read_both(reader: MemoryReader, old_bank: OldMemoryBank, new_bank: MemoryBank, h: torch.Tensor):
    """(r, info, grads) of the old forward on the old bank and of the new forward on the new bank, same weights,
    same input; grads = W_q, W_o and the input h after ``(r * G).sum().backward()``. Runs on ``h``'s device."""
    out = []
    dev = h.device
    for fwd, bank in ((old_forward, old_bank.to(dev)), (MemoryReader.forward, new_bank.to(dev))):
        rd = copy.deepcopy(reader).to(dev)
        x = h.detach().clone().requires_grad_(True)
        r, info = fwd(rd, x, bank)
        G = torch.linspace(-1.0, 1.0, r.numel(), device=dev).view_as(r)
        (r * G).sum().backward()
        out.append((r.detach(), info, {"W_q": rd.W_q.weight.grad, "W_o": rd.W_o.weight.grad, "h": x.grad}))
    return out


def _assert_identical(a, b) -> None:
    (r0, i0, g0), (r1, i1, g1) = a, b
    assert torch.equal(r0, r1)
    assert set(i0) == set(i1) == {"ids", "weights", "top_sim"}
    for k in i0:
        assert i0[k].dtype == i1[k].dtype and torch.equal(i0[k], i1[k]), k
    for k in g0:
        assert g0[k] is not None and torch.equal(g0[k], g1[k]), k


# =========================================================================== the reader: bit-identical reads

SMALL = dict(K=64, chunk=16, top_k=4)


@pytest.mark.parametrize("n", [1, 3, 15, 16, 17, 3 * 16 + 7])         # 1, k-1, chunk-1, chunk, chunk+1, 3 chunk+7
def test_compact_reads_equal_the_float32_reads_small_chunks(n: int):
    cfg = _cfg(SMALL["K"], SMALL["chunk"], SMALL["top_k"])
    keys, vals = _bipolar(n, cfg.hv_dim, 1000 + n), _bipolar(n, cfg.hv_dim, 2000 + n)
    ids = torch.arange(n) * 3 + 7
    new = MemoryBank(keys, vals, ids)
    assert new.compact and new.key_codes.dtype == torch.int8 and new.value_codes.dtype == torch.int8
    assert torch.equal(new.keys, keys) and torch.equal(new.values, vals) and torch.equal(new.ids, ids)
    h = torch.randn(3, 5, cfg.hidden_size, generator=torch.Generator().manual_seed(n))
    _assert_identical(*_read_both(_reader(cfg), OldMemoryBank(keys, vals, ids), new, h))


@pytest.mark.parametrize("n", [7, 4095, 4096, 4097, 3 * 4096 + 7])    # k-1 (k = 8) and the study chunk of 4096
def test_compact_reads_equal_the_float32_reads_study_shapes(n: int):
    """K = 1024, chunk 4096, top-k 8: the s1 reader's shapes (on a bare reader; the s1 model does not run)."""
    cfg = _cfg(1024, 4096, 8)
    keys, vals = _bipolar(n, 1024, 3000 + n), _bipolar(n, 1024, 4000 + n)
    ids = torch.arange(n) + 1
    h = torch.randn(2, 6, cfg.hidden_size, generator=torch.Generator().manual_seed(n))
    a, b = _read_both(_reader(cfg), OldMemoryBank(keys, vals, ids), MemoryBank(keys, vals, ids), h)
    _assert_identical(a, b)
    # the rebuilt unit rows are the cached float32 unit rows, element for element (norm 32, entries +-1/32)
    old_k, old_v, _ = OldMemoryBank(keys, vals, ids).unit(torch.device("cpu"))
    rows = MemoryBank(keys, vals, ids).rows(torch.device("cpu"))
    assert rows.ku is None and rows.kc.dtype == torch.int8                   # no float copy is kept
    assert torch.equal(rows.key_rows(0, n), old_k) and torch.equal(rows.values_at(torch.arange(n)), old_v)
    assert torch.equal(rows.kn, torch.full((n, 1), 32.0))


@pytest.mark.parametrize("K,chunk,top_k", [(64, 16, 4), (1024, 4096, 8), (100, 16, 4)])
def test_compact_reads_with_exact_similarity_ties(K: int, chunk: int, top_k: int):
    """Duplicate keys (inside one chunk and across chunk boundaries) give exactly equal similarities; the
    top-k picks among them, its order and the merged ids must match the float32 code. K = 100 has a norm of 10
    (not a power of two), so the division is not exact there either way, and still equal."""
    cfg = _cfg(K, chunk, top_k)
    n = 3 * chunk + 7
    keys = _bipolar(n, K, 77)
    vals = _bipolar(n, K, 78)
    for dst, src in ((1, 0), (2, 0), (chunk, 0), (chunk + 1, 5), (2 * chunk + 3, 5), (n - 1, 0), (chunk - 1, 5)):
        keys[dst] = keys[src]
    keys[3] = -keys[0]                                                       # an exact opposite as well
    ids = torch.arange(n) + 50
    torch.manual_seed(SEED)
    rd = _reader(cfg)
    # queries aimed at the duplicated keys: W_q h lands on (a multiple of) key 0 or key 5 for some positions
    h = torch.randn(2, 4, cfg.hidden_size, generator=torch.Generator().manual_seed(5))
    with torch.no_grad():
        rd.W_q.weight.zero_()
        rd.W_q.weight[:, 0] = keys[0]
        rd.W_q.weight[:, 1] = keys[5]
        h[0, :2] = 0.0
        h[0, 0, 0] = 1.0
        h[0, 1, 1] = 2.0
    a, b = _read_both(rd, OldMemoryBank(keys, vals, ids), MemoryBank(keys, vals, ids), h)
    _assert_identical(a, b)
    ts = a[1]["top_sim"]
    assert float(ts[0, 0]) == pytest.approx(1.0) and float(ts[0, 1]) == pytest.approx(1.0)
    w = a[1]["weights"][0, 0]
    assert torch.equal(w[0], w[1])                                           # a tie really was read


@pytest.mark.skipif(not torch.cuda.is_available(), reason="no CUDA GPU here (runs in setup on the owner's GPU)")
@pytest.mark.parametrize("n", [7, 4095, 4097, 3 * 4096 + 7])
def test_compact_reads_equal_the_float32_reads_on_cuda(n: int):
    """The same equality on the GPU (fp32, autocast off as in the reader), including duplicated keys."""
    cfg = _cfg(1024, 4096, 8)
    keys, vals = _bipolar(n, 1024, 5000 + n), _bipolar(n, 1024, 6000 + n)
    keys[n - 1] = keys[0]
    ids = torch.arange(n) + 1
    h = torch.randn(4, 16, cfg.hidden_size, generator=torch.Generator().manual_seed(n)).cuda()
    _assert_identical(*_read_both(_reader(cfg), OldMemoryBank(keys, vals, ids), MemoryBank(keys, vals, ids), h))
    with torch.autocast("cuda", dtype=torch.float16):                      # the trainers' fp16 autocast context
        _assert_identical(*_read_both(_reader(cfg), OldMemoryBank(keys, vals, ids), MemoryBank(keys, vals, ids), h))


def test_compact_bank_read_matches_on_more_queries_and_the_empty_and_none_banks():
    cfg = _cfg(*SMALL.values())
    rd = _reader(cfg)
    for b in (None, MemoryBank.empty(cfg.hv_dim)):
        r, info = rd(torch.randn(2, 3, cfg.hidden_size), b)
        assert torch.equal(r, torch.zeros(2, 3, cfg.hidden_size)) and bool((info["ids"] == -1).all())
    keys = _bipolar(40, cfg.hv_dim, 9)
    h = torch.randn(64, cfg.hidden_size, generator=torch.Generator().manual_seed(9))    # 2-D input too
    _assert_identical(*_read_both(rd, OldMemoryBank(keys, keys, torch.arange(40)),
                                  MemoryBank(keys, keys, torch.arange(40)), h))


# =========================================================================== the real small-data training bank

def _dev_memory(K: int, kind: str = "bipolar") -> AssociativeMemory:
    s1 = ModelConfig.preset("s1")
    cb = make_codebooks(K, seed=s1.hv_seed, kind=kind)
    mem = AssociativeMemory(cb.dim, cb.kind)
    build_memory_from_facts(read_train_facts(DEV_DATA), mem, cb, source_file="eval/facts_train.jsonl")
    return mem


@pytest.mark.skipif(not _dev_data_ok(), reason="the small dev data is not prepared here")
def test_real_small_data_training_bank_is_compact_and_reads_identically():
    """The study's bank kind on the real small dev data: K = 1024 bipolar codebooks with the s1 hv_seed, built
    the way ``train_bp.build_training_bank`` builds it. Every key and value is exactly +1/-1; the compact bank
    holds the same entries, order, ids and codes as the float32 bank of before; reads and gradients are equal."""
    mem = _dev_memory(1024)
    old = old_bank_from_stored_bits(mem)
    new = MemoryBank.from_memory(mem)
    assert bool(((old.keys == 1) | (old.keys == -1)).all()) and bool(((old.values == 1) | (old.values == -1)).all())
    assert new.compact and len(new) == len(old) > 4096                       # crosses a scoring chunk
    assert torch.equal(new.ids, old.ids) and torch.equal(new.keys, old.keys) and torch.equal(new.values, old.values)
    assert torch.equal(old.keys, OldMemoryBank.from_memory(mem).keys)         # the old builder over get(): same
    s1 = ModelConfig.preset("s1")
    built = TB.build_training_bank(DEV_DATA, make_codebooks(1024, seed=s1.hv_seed, kind="bipolar"))
    assert built.compact and torch.equal(built.ids, new.ids) and torch.equal(built.key_codes, new.key_codes)
    assert torch.equal(built.value_codes, new.value_codes)
    cfg = _cfg(1024, s1.memory_chunk, s1.memory_top_k, preset="s1")
    h = torch.randn(2, 8, cfg.hidden_size, generator=torch.Generator().manual_seed(SEED))
    _assert_identical(*_read_both(_reader(cfg), old, new, h))
    # queries equal to stored keys (top similarity exactly 1, plus every duplicate key of the dev bank)
    rd = _reader(cfg)
    with torch.no_grad():
        rd.W_q.weight.zero_()
        rd.W_q.weight[:, :4] = old.keys[[0, 1000, 4095, 4096]].T
    h2 = torch.zeros(1, 4, cfg.hidden_size)
    h2[0, torch.arange(4), torch.arange(4)] = 1.0
    _assert_identical(*_read_both(rd, old, new, h2))
    print(f"\n[dev/smoke, not study] small dev data bank: {len(new)} entries, {len(read_train_facts(DEV_DATA))} "
          f"facts_train, {len(new) / len(read_train_facts(DEV_DATA)):.4f} entries per fact; int8 storage "
          f"{new.nbytes() / 2**20:.2f} MB vs float32 {2 * len(new) * 1024 * 4 / 2**20:.2f} MB")


# =========================================================================== training: every arm, same steps

def _train_cfgs(arm: str):
    t = TB.TrainConfig.preset("tiny", steps=3, text_batch=4, text_seq_patches=6, phys_batch=2, phys_seq_len=4,
                              phys_episode_steps=8, phys_train_episodes=3, align_batch=6, align_max_bytes=48,
                              warmup_steps=1, log_every=1, ckpt_every=100, val_every=0, seed=SEED)
    m = ModelConfig.preset("tiny")
    if arm == "D":
        m = TH.hybrid_model_config(m)
    return m, t


RULE = {"A": "bp", "B": "pc", "C": "ff", "D": "hybrid"}
RULE_CONFIG = {"A": {}, "B": TP.PCConfig().to_dict(), "C": FF.FFConfig().to_dict(), "D": TH.HybridConfig().to_dict()}


def _train(arm: str, model, bank, tcfg, batches) -> dict:
    """The trainers' per-step sequence (as the probe runs it): the arm's step function, clip, AdamW, scheduler,
    carried state; returns every step's loss, loss terms and gradients and the final parameters."""
    from ucm import experiments_s1 as X

    mdl = copy.deepcopy(model)
    ctx = LR.StepContext(model=mdl, bank=bank, device=torch.device("cpu"), amp_on=False, scaler=None, tcfg=tcfg,
                         rule_config=dict(RULE_CONFIG[arm]), step=0)
    opt = TB.make_optimizer(mdl, tcfg)
    sched = TB.make_scheduler(opt, tcfg)
    step_fn = X.step_fn_for(RULE[arm], 1)
    if RULE[arm] == "pc":
        # the reader before Amendment 3 (``old_forward``) has no candidate reads (PREREG.md Amendment 5), so B is
        # compared on its full-search path here; tests/test_pc_candidates.py compares B's candidate path on the
        # compact and the float bank
        step_fn = functools.partial(step_fn, memory_candidates=False)
    carry, rec = None, {"loss": [], "losses": [], "grads": [], "reads": []}
    for step, batch in enumerate(batches):
        ctx.step = step
        opt.zero_grad(set_to_none=True)
        res = step_fn(ctx, batch, carry, True)
        rec["loss"].append(torch.as_tensor(res.loss).detach().clone())
        rec["losses"].append(dict(res.losses))
        rec["grads"].append({k: p.grad.detach().clone() for k, p in mdl.named_parameters() if p.grad is not None})
        torch.nn.utils.clip_grad_norm_(mdl.parameters(), float(tcfg.grad_clip))
        opt.step()
        sched.step()
        carry = {k: v.detach() for k, v in res.state.items()}
    rec["params"] = {k: p.detach().clone() for k, p in mdl.named_parameters()}
    rec["state"] = carry
    return rec


@pytest.fixture(scope="module")
def train_data(tmp_path_factory) -> Path:
    """The small dev data when it is prepared here (its bank crosses a scoring chunk), else the synthetic data."""
    return DEV_DATA if _dev_data_ok() else make_data_dir(tmp_path_factory.mktemp("a3") / "data")


@pytest.mark.parametrize("arm", ["A", "B", "C", "D"])
def test_training_steps_are_identical_with_the_old_float_bank_and_the_compact_bank(arm: str, train_data: Path,
                                                                                    tmp_path: Path, monkeypatch):
    m, t = _train_cfgs(arm)
    torch.manual_seed(SEED)
    model = UnifiedModel(m)
    cb = make_codebooks(m.hv_dim, seed=m.hv_seed, kind=m.hv_kind)
    new_bank = TB.build_training_bank(train_data, cb)
    mem = AssociativeMemory(cb.dim, cb.kind)
    build_memory_from_facts(read_train_facts(train_data), mem, cb, source_file="eval/facts_train.jsonl")
    old_bank = old_bank_from_stored_bits(mem)
    assert new_bank.compact and len(new_bank) == len(old_bank) > 0
    batcher = TB.build_batcher(m, t, train_data, tmp_path / "cache", cb)
    batches = [batcher.next_batch() for _ in range(3)]
    seen = {"old": 0, "new": 0}
    real_new = MemoryReader.forward

    def count(tag, fn):
        def fwd(self, h, bank):
            seen[tag] += 1
            return fn(self, h, bank)
        return fwd

    monkeypatch.setattr(MemoryReader, "forward", count("old", old_forward))     # the reader before Amendment 3
    ref = _train(arm, model, old_bank, t, batches)
    monkeypatch.setattr(MemoryReader, "forward", count("new", real_new))        # the reader of Amendment 3
    got = _train(arm, model, new_bank, t, batches)
    assert seen["old"] > 0 and seen["new"] == seen["old"]                       # the bank really was read
    for s in range(len(batches)):
        assert torch.equal(ref["loss"][s], got["loss"][s]), (arm, s)
        assert ref["losses"][s] == got["losses"][s], (arm, s)
        assert set(ref["grads"][s]) == set(got["grads"][s])
        for k in ref["grads"][s]:
            assert torch.equal(ref["grads"][s][k], got["grads"][s][k]), (arm, s, k)
    for k in ref["params"]:
        assert torch.equal(ref["params"][k], got["params"][k]), (arm, k)
    for s in ref["state"]:
        for a, b in zip(ref["state"][s].h + ref["state"][s].F, got["state"][s].h + got["state"][s].F):
            assert torch.equal(a, b)
    # the reader's weights learn (W_o from the first step; W_q once W_o is no longer 0), so the read and its
    # gradient really enter the update
    wq = [k for k in ref["grads"][-1] if k.endswith("reader.W_q.weight")]
    wo = [k for k in ref["grads"][0] if k.endswith("reader.W_o.weight")]
    assert wq and wo and float(ref["grads"][0][wo[0]].abs().max()) > 0, (arm, wq, wo)
    assert float(ref["grads"][-1][wq[0]].abs().max()) > 0, arm


# =========================================================================== real-valued banks: the old path

def test_real_valued_bank_keeps_the_float32_path():
    cfg = _cfg(*SMALL.values())
    g = torch.Generator().manual_seed(11)
    keys, vals = torch.randn(40, cfg.hv_dim, generator=g), torch.randn(40, cfg.hv_dim, generator=g)
    bank = MemoryBank(keys, vals, torch.arange(40))
    assert not bank.compact and bank.key_codes.dtype == torch.float32 and bank.keys is bank.key_codes
    rows = bank.rows(torch.device("cpu"))
    ku, vu, _ = bank.unit(torch.device("cpu"))
    assert rows.ku is ku and rows.vu is vu and rows.kc is None                # the cached float32 unit copies
    h = torch.randn(2, 3, cfg.hidden_size, generator=g)
    _assert_identical(*_read_both(_reader(cfg), OldMemoryBank(keys, vals, torch.arange(40)), bank, h))
    # almost bipolar (one 0, or one 0.5) is not compact either
    for bad in (0.0, 0.5):
        k = _bipolar(8, cfg.hv_dim, 3)
        k[2, 5] = bad
        b = MemoryBank(k, _bipolar(8, cfg.hv_dim, 4), torch.arange(8))
        assert not b.compact and torch.equal(b.keys, k)
    # hv_kind "real" memories: float32 RAM cache, float32 bank, same codes as before
    cb = make_codebooks(cfg.hv_dim, seed=0, kind="real")
    mem = AssociativeMemory(cb.dim, cb.kind)
    facts = [{"subject": f"Q{i}", "property": "P31", "object": f"Q{i + 100}"} for i in range(30)]
    build_memory_from_facts(facts, mem, cb)
    assert mem._key_cache.dtype == torch.float32
    rb = MemoryBank.from_memory(mem)
    assert not rb.compact
    ob = OldMemoryBank.from_memory(mem)
    assert torch.equal(rb.keys, ob.keys) and torch.equal(rb.values, ob.values) and torch.equal(rb.ids, ob.ids)


# =========================================================================== the bank API

def test_bank_api_device_moves_flags_and_filters():
    keys, vals = _bipolar(10, 32, 1), _bipolar(10, 32, 2)
    bank = MemoryBank(keys.to(torch.float64), vals, torch.arange(10))          # other float dtypes: as before
    assert bank.compact and len(bank) == 10 and bank.dim == 32 and bank.device == torch.device("cpu")
    moved = bank.to("cpu")
    assert moved.compact and moved.key_codes.dtype == torch.int8 and torch.equal(moved.keys, keys)
    assert bank.nbytes() == 2 * 10 * 32 + 10 * 8
    assert torch.equal(MemoryBank(bank.key_codes, bank.value_codes, bank.ids).keys, keys)   # int8 input
    assert not bank.keys.requires_grad
    e = MemoryBank.empty(32)
    assert len(e) == 0 and not e.compact and e.dim == 32
    with pytest.raises(ValueError):
        MemoryBank(keys, vals[:5], torch.arange(10))
    # from_memory flags (candidates, contested, min_mean) select the same entries as before
    cb = make_codebooks(32, seed=0, kind="bipolar")
    mem = AssociativeMemory(32, "bipolar")
    ids = [mem.write(keys[i], vals[i], state=st) for i, st in
           enumerate(["ungoverned", "candidate", "contested", "quarantined", "ungoverned"])]
    mem.observe(ids[4], -1)
    mem.retract(ids[0])
    for kw in ({}, {"include_candidates": True}, {"include_contested": True}, {"min_mean": 0.5},
               {"include_candidates": True, "include_contested": True, "min_mean": 0.4}):
        nb, ob = MemoryBank.from_memory(mem, **kw), OldMemoryBank.from_memory(mem, **kw)
        assert torch.equal(nb.ids, ob.ids) and torch.equal(nb.keys, ob.keys) and torch.equal(nb.values, ob.values)
        assert nb.compact == (len(nb) > 0)
    del cb


def _old_similarity_matrix(a: torch.Tensor, b: torch.Tensor, eps: float = 1e-8) -> torch.Tensor:
    """Verbatim ``hv.similarity_matrix`` of before Amendment 3."""
    a = a.to(torch.float32)
    b = b.to(torch.float32)
    an = a / a.norm(dim=-1, keepdim=True).clamp_min(eps)
    bn = b / b.norm(dim=-1, keepdim=True).clamp_min(eps)
    return an @ bn.T


def _old_read(mem: AssociativeMemory, query: torch.Tensor, k: int, **flags) -> list[tuple[int, float, list]]:
    """``AssociativeMemory.read`` of before Amendment 3: the pool's float32 key rows (``get``) stacked in pool
    order and scored with the old ``similarity_matrix``; (id, score, value) of the top k, ties by id."""
    import numpy as np

    inc_c, inc_x, min_mean = flags.get("include_candidates", False), flags.get("include_contested", False), \
        flags.get("min_mean")
    pool = [e for e in mem._entries.values() if mem._readable(e, inc_c, inc_x)
            and (min_mean is None or e.mean >= min_mean)]
    if not pool or k <= 0:
        return []
    keys = torch.stack([mem.get(e.id).key for e in pool])
    scores = _old_similarity_matrix(torch.as_tensor(query, dtype=torch.float32).reshape(-1)[None, :], keys)[0]
    scores = scores.numpy()
    order = np.lexsort((np.array([e.id for e in pool]), -scores))[:k]
    return [(int(pool[i].id), float(scores[i]), mem.get(pool[i].id).value.tolist()) for i in order]


def test_bipolar_memory_keeps_packed_rows_only_and_decodes_exactly(tmp_path: Path):
    """A bipolar AssociativeMemory keeps no RAM copy of its codes besides the packed bit rows (1 bit per element);
    get / read / history / edit / reopen give the float32 codes of before, and ``read`` scores, ids and order
    are equal to the old read's (float32 pool, old similarity) -- including exact ties and the filters."""
    K = 64
    mem = AssociativeMemory(K, "bipolar", path=str(tmp_path / "m"))
    keys, vals = _bipolar(40, K, 21), _bipolar(40, K, 22)
    keys[30:33] = keys[7]                                              # exact score ties with entry 7
    states = ["ungoverned"] * 34 + ["candidate", "contested", "quarantined"] + ["ungoverned"] * 3
    ids = [mem.write(keys[i], vals[i], label=str(i), state=states[i]) for i in range(40)]
    assert not mem._cached and mem._key_cache.numel() == 0 and mem._value_cache.numel() == 0
    assert mem._keys.arr.dtype.itemsize == 1 and mem._keys.arr.shape[1] == K // 8
    for i, eid in enumerate(ids):
        e = mem.get(eid)
        assert e.key.dtype == torch.float32 and torch.equal(e.key, keys[i]) and torch.equal(e.value, vals[i])
    mem.observe(ids[4], -1)
    for i in (7, 9, 30, 12):
        mem.observe(ids[i], +1)
    mem.retract(ids[1])
    g = torch.Generator().manual_seed(SEED)
    queries = [keys[7], keys[7] + 0.3 * torch.randn(K, generator=g), torch.randn(K, generator=g), keys[35]]
    for q in queries:
        for flags in ({}, {"include_candidates": True}, {"include_contested": True}, {"min_mean": 0.6}):
            for k in (1, 3, 40):
                got = [(h.id, h.score, h.value.tolist()) for h in mem.read(q, k=k, **flags)]
                assert got == _old_read(mem, q, k, **flags), (flags, k)
    hits = mem.read(keys[7], k=4)
    assert [h.id for h in hits] == [ids[7], ids[30], ids[31], ids[32]] and len({h.score for h in hits}) == 1
    mem.edit(ids[3], key=keys[9])
    assert torch.equal(mem.get(ids[3]).key, keys[9])
    hist = mem.history(ids[3])
    assert torch.equal(hist[0]["key"], keys[3]) and torch.equal(hist[-1]["key"], keys[9])
    k_codes, v_codes = mem.codes(ids[:5])
    assert k_codes.dtype == torch.int8 and torch.equal(k_codes[4].float(), keys[4])
    assert torch.equal(v_codes.float(), vals[:5])
    mem.delete(ids[5])
    mem.close()
    mem2 = AssociativeMemory(path=str(tmp_path / "m"))
    assert not mem2._cached
    assert torch.equal(mem2.get(ids[8]).key, keys[8]) and torch.equal(mem2.get(ids[3]).key, keys[9])
    assert torch.equal(MemoryBank.from_memory(mem2).keys, OldMemoryBank.from_memory(mem2).keys)
    assert [(h.id, h.score) for h in mem2.read(queries[1], k=6)] == [(i, s) for i, s, _ in _old_read(mem2, queries[1], 6)]
    mem2.close()


def test_in_ram_memory_keeps_entry_metadata_in_its_dict_only(tmp_path: Path):
    """An in-RAM memory (``path=None``) writes no ``entries`` rows (nothing reads them back); its history,
    evidence and retraction logs are kept, and every accessor gives the same metadata as an on-disk memory built
    the same way (whose rows reopen it)."""
    K = 64
    keys, vals = _bipolar(12, K, 31), _bipolar(12, K, 32)
    mems = [AssociativeMemory(K, "bipolar"), AssociativeMemory(K, "bipolar", path=str(tmp_path / "d"))]
    for mem in mems:
        ids = [mem.write(keys[i], vals[i], label=f"e{i}", source_pointer={"fact": ["Q1", "P31", f"Q{i}"], "line": i})
               for i in range(12)]
        mem.observe(ids[2], +1)
        mem.edit(ids[3], label="edited", value=vals[0])
        mem.retract(ids[4])
        mem.delete(ids[5])
    ram, disk = mems
    count = lambda m, t: m._db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]          # noqa: E731
    assert count(ram, "entries") == 0 and count(disk, "entries") == 11
    for t in ("history", "evidence", "retractions"):
        assert count(ram, t) == count(disk, t) > 0, t
    assert ram.ids() == disk.ids()
    for i in ram.ids():
        a, b = ram.get(i), disk.get(i)
        assert a == b and torch.equal(a.key, b.key) and torch.equal(a.value, b.value)
        assert [{k: v for k, v in h.items() if k not in ("key", "value")} for h in ram.history(i)] == \
               [{k: v for k, v in h.items() if k not in ("key", "value")} for h in disk.history(i)]
    disk.close()
    reopened = AssociativeMemory(path=str(tmp_path / "d"))
    assert reopened.ids() == ram.ids() and all(reopened.get(i) == ram.get(i) for i in ram.ids())
    reopened.close()


def test_packed_bits_unpack_exactly():
    """``hv.unpack_bits`` / ``unpack_row`` (the memory's decoders) equal ``hv.from_bits`` for any dim, as float32
    and as int8."""
    for dim in (1, 7, 8, 64, 100, 1024):
        v = _bipolar(33, dim, dim)
        bits = hv.to_bits(v)
        ref = hv.from_bits(bits, dim)
        assert torch.equal(ref, v) and torch.equal(hv.unpack_bits(bits, dim), ref)
        assert torch.equal(hv.unpack_bits(bits, dim, dtype=torch.int8), v.to(torch.int8))
        out = torch.empty(33, dim)
        assert hv.unpack_bits(bits, dim, out=out) is out and torch.equal(out, ref)
        assert all(torch.equal(hv.unpack_row(bits[i], dim), ref[i]) for i in range(33))
    with pytest.raises(ValueError):
        hv.unpack_bits(hv.to_bits(_bipolar(4, 64, 1)), 64, out=torch.empty(64, 4).T)


def test_codebook_packed_cache_and_compact_matrix_are_exact():
    """Bipolar codebooks cache packed bits; ``get`` / ``get_many`` return the vectors ``_random_vector`` draws (as
    before), ``code_matrix`` the same codes as ``PackedCodes``, shared for the same labels; real codebooks are
    unchanged."""
    labels = [f"Q{i}" for i in range(300)] + ["lit:2001", "x" * 50]
    for dim in (1024, 100):
        cb = hv.Codebook("entity", dim, seed=3)
        ref = torch.stack([hv._random_vector(hv._seed_from(hv.codebook_seed_text("entity", 3, 0, lb)), dim,
                                             "bipolar") for lb in labels])
        assert torch.equal(cb.get_many(labels), ref) and cb.get_many(labels).dtype == torch.float32
        assert all(torch.equal(cb.get(lb), ref[i]) for i, lb in enumerate(labels))
        assert all(isinstance(v, bytes) for v in cb._vectors.values())
        m = cb.code_matrix(labels)
        assert isinstance(m, hv.PackedCodes) and m.shape == ref.shape and torch.equal(m.float(), ref)
        assert torch.equal(m.to(torch.int8), ref.to(torch.int8)) and cb.code_matrix(list(labels)) is m
        assert cb.code_matrix(labels[:10]) is not m and torch.equal(cb.code_matrix(labels[:10]).float(), ref[:10])
        x = cb.get(labels[0])
        x.zero_()                                                     # a copy: the cache is untouched
        assert torch.equal(cb.get(labels[0]), ref[0])
    cr = hv.Codebook("entity", 64, seed=3, kind="real")
    ref = torch.stack([hv._random_vector(hv._seed_from(hv.codebook_seed_text("entity", 3, 0, lb)), 64, "real")
                       for lb in labels])
    assert torch.equal(cr.get_many(labels), ref) and cr.code_matrix(labels).dtype == torch.float32
    with pytest.raises(ValueError):
        cr.get_many(labels, dtype=torch.int8)


def test_similarity_of_compact_matrices_equals_the_float32_similarity():
    """``hv.similarity_matrix`` / ``cleanup`` over int8 codes (or in place over a scratch float32 copy) equal the
    old float32 computation bit for bit (same normalised values, same matmul)."""
    g = torch.Generator().manual_seed(SEED)
    for n, K in ((1, 64), (513, 1024), (5000, 1024), (77, 100)):
        b = _bipolar(n, K, n)
        a = torch.randn(3, K, generator=g)
        ref = _old_similarity_matrix(a, b)
        assert torch.equal(hv.similarity_matrix(a, b.to(torch.int8)), ref)
        assert torch.equal(hv.similarity_matrix(a, hv.PackedCodes(hv.to_bits(b), K)), ref)
        scratch = b.clone()
        assert torch.equal(hv.similarity_matrix(a, scratch, inplace=True), ref)
        assert torch.equal(hv.similarity_matrix(a, b), ref) and torch.equal(b, _bipolar(n, K, n))   # b untouched
        i1, s1 = hv.cleanup(a[0], b.to(torch.int8), k=2)
        s0, i0 = torch.topk(_old_similarity_matrix(a[0][None, :], b)[0], min(2, n))     # the old cleanup
        assert torch.equal(i1, i0) and torch.equal(s1, s0)
        i2, s2 = hv.cleanup(a[0], hv.PackedCodes(hv.to_bits(b), K), k=2)
        assert torch.equal(i2, i0) and torch.equal(s2, s0)
    e = hv.PackedCodes(hv.to_bits(_bipolar(0, 64, 1)).reshape(0, 8), 64)
    assert e.shape == (0, 64) and e.float().shape == (0, 64)
    assert e.appended(_bipolar(1, 64, 2)[0]).shape == (1, 64)


def test_exact_bipolar_scores_condition():
    """Block-wise scoring is used only when the scores are exact numbers: a +1/-1 query and K a power of 4."""
    for K in (1, 4, 16, 64, 256, 1024, 4096):
        q = _bipolar(2, K, K)
        assert hv.exact_bipolar_scores(q) and hv.exact_bipolar_scores(q[0])
        if K > 1:
            q[1, 0] = 0.5
            assert not hv.exact_bipolar_scores(q)
    for K in (2, 8, 100, 128, 512, 2048):                              # sqrt(K) not a power of two
        assert not hv.exact_bipolar_scores(_bipolar(2, K, K))
    assert not hv.exact_bipolar_scores(torch.ones(1, 1024) * 2) and not hv.exact_bipolar_scores(torch.zeros(1, 1024))


@pytest.mark.parametrize("rows", [1, 7, 4096, hv.SCORE_BLOCK_ROWS])
def test_blockwise_scores_of_bipolar_queries_equal_the_float32_scores(rows: int, monkeypatch, tmp_path: Path):
    """Clean-up of +1/-1 queries against a packed matrix, and ``AssociativeMemory.read`` of a +1/-1 query, score
    the rows in blocks (no float32 copy of the whole matrix or pool): the scores, top-k indices, hits and their
    order are bit for bit those of the old single float32 product -- for any block size, ties included, also for
    K that are not powers of 4 (which keep the single product)."""
    monkeypatch.setattr(hv, "SCORE_BLOCK_ROWS", rows)
    for K, n in ((1024, 1), (1024, 3001), (256, 777), (64, 100), (128, 300)):
        b = _bipolar(n, K, n + K)
        if n > 10:
            b[n - 3:] = b[5]                                           # exact ties across blocks
        a = torch.cat([_bipolar(3, K, K + 1), b[5:6]])
        ref = _old_similarity_matrix(a, b)
        assert torch.equal(hv.similarity_matrix(a, hv.PackedCodes(hv.to_bits(b), K)), ref), (K, n)
        i1, s1 = hv.cleanup(a, hv.PackedCodes(hv.to_bits(b), K), k=min(4, n))
        s0, i0 = torch.topk(ref, min(4, n), dim=-1)
        assert torch.equal(i1, i0) and torch.equal(s1, s0)
    for K in (1024, 64, 128):
        mem = AssociativeMemory(K, "bipolar")
        keys, vals = _bipolar(700, K, 41), _bipolar(700, K, 42)
        keys[650:655] = keys[3]
        for i in range(700):
            mem.write(keys[i], vals[i], label=str(i), state="candidate" if i % 9 == 0 else "ungoverned")
        g = torch.Generator().manual_seed(SEED)
        for q in (keys[3], keys[100], _bipolar(1, K, 9)[0], keys[3] + 0.1 * torch.randn(K, generator=g)):
            for flags in ({}, {"include_candidates": True}, {"min_mean": 0.4}):
                got = [(h.id, h.score, h.value.tolist()) for h in mem.read(q, k=8, **flags)]
                assert got == _old_read(mem, q, 8, **flags), (K, flags)


@pytest.mark.skipif(not _dev_data_ok(), reason="the small dev data is not prepared here")
def test_reads_of_the_real_small_data_memory_equal_the_old_reads(monkeypatch):
    """The reasoner's reads of the real small-data fact memory at the study's K = 1024 (key codes of the
    facts' (subject, relation), all +1/-1, scored in blocks of 1000 entries): ids, scores and order equal the
    old single float32 product's."""
    from ucm.reason import key_code

    monkeypatch.setattr(hv, "SCORE_BLOCK_ROWS", 1000)
    s1 = ModelConfig.preset("s1")
    cb = make_codebooks(1024, seed=s1.hv_seed, kind="bipolar")
    facts = read_train_facts(DEV_DATA)
    mem = AssociativeMemory(cb.dim, cb.kind)
    build_memory_from_facts(facts, mem, cb, source_file="eval/facts_train.jsonl")
    assert len(mem) > 3 * 1000
    for f in facts[:: max(1, len(facts) // 25)]:
        q = key_code(cb, f["subject"], f["property"])
        assert hv.exact_bipolar_scores(q)
        got = [(h.id, h.score, h.value.tolist()) for h in mem.read(q, k=8)]
        assert got == _old_read(mem, q, 8)


@pytest.mark.skipif(not _dev_data_ok(), reason="the small dev data is not prepared here")
def test_reasoner_with_the_compact_entity_matrix_answers_as_with_the_float32_one():
    """Reasoners share one packed-bit entity matrix (``hv.PackedCodes``); every QA trace (template parse, read hops, clean-up similarities)
    and the learned-parse slot checks equal those of a reasoner holding the float32 matrix of before."""
    import io

    from ucm.eval import run as R
    from ucm.reason import Reasoner, LabelIndex

    cb = make_codebooks(1024, seed=ModelConfig.preset("s1").hv_seed, kind="bipolar")
    labels = LabelIndex.from_data_dir(DEV_DATA)
    mem, _triples = R.build_memory(cb, DEV_DATA, ["facts_train.jsonl"], labels)
    new, new2 = Reasoner(mem, cb, labels), Reasoner(mem, cb, labels)
    assert isinstance(new._entity_matrix, hv.PackedCodes) and new._entity_matrix is new2._entity_matrix
    old = Reasoner(mem, cb, labels)
    old._entity_matrix = cb.entity.get_many(old._entity_labels)            # the float32 matrix of before
    assert torch.equal(old._entity_matrix, new._entity_matrix.float())
    assert new._entity_matrix.bits.nbytes == len(old._entity_labels) * 1024 // 8           # 1 bit per element
    recs = [json.loads(x) for x in (DEV_DATA / "eval" / "qa_2hop.jsonl").read_text().splitlines()[:40]]
    recs += [json.loads(x) for x in (DEV_DATA / "eval" / "qa_1hop.jsonl").read_text().splitlines()[:20]]
    for r in recs:
        a, b = old.answer(r["question"], parse="template"), new.answer(r["question"], parse="template")
        assert json.dumps(a.trace, sort_keys=True, default=str) == json.dumps(b.trace, sort_keys=True, default=str)
        assert (a.text, a.answers, a.confidence, a.abstained) == (b.text, b.answers, b.confidence, b.abstained)
    g = torch.Generator().manual_seed(SEED)
    for _ in range(5):
        codes = {"s": torch.randn(2, 1024, generator=g), "r1": torch.randn(2, 1024, generator=g)}
        codes["s"][1] = cb.entity.get(old._entity_labels[17]) + 0.5 * torch.randn(1024, generator=g)
        for row in (0, 1):
            pa, pb = old.parse_from_codes(codes, row), new.parse_from_codes(codes, row)
            assert pa == pb
    # an edit that introduces a new entity extends this reasoner's own copy, exactly; the shared one is unchanged
    shared = new2._entity_matrix
    new._ensure_entity("Q999999999", "brand new")
    assert new._entity_matrix is not shared and new2._entity_matrix is shared and len(shared) == len(old._entity_labels)
    assert new._entity_matrix.shape == (len(shared) + 1, 1024)
    assert torch.equal(new._entity_matrix.float()[-1], cb.entity.get("Q999999999"))
    assert torch.equal(new._entity_matrix.float()[:-1], old._entity_matrix)
    del io


# =========================================================================== the align stream: no float32 code cache

def _old_align_next_batch(ld) -> dict:
    """``AlignmentLoader.next_batch`` of the code before (verbatim), with its float32 code cache ``_codes``."""
    import numpy as np

    from ucm.model.encoders import bytes_to_patches
    from ucm.reason import fact_code

    def code(book: str, label: str) -> torch.Tensor:
        key = f"{book}:{label}"
        v = ld._old_codes.get(key)
        if v is None:
            v = (ld.cb.entity if book == "e" else ld.cb.relation).get(label).float()
            ld._old_codes[key] = v
        return v

    u = np.random.default_rng([ld.seed & 0xFFFFFFFF, ld.batches]).random(ld.B)
    exs = [ld._draw(bool(x < ld.question_ratio)) for x in u]
    ld.batches += 1
    patches, n = bytes_to_patches([ex["text"] for ex in exs], ld.P, ld.max_bytes)
    K = ld.cb.dim
    out: dict = {"patches": patches, "n_patches": n}
    out["s_code"] = torch.stack([code("e", ld._entity_label(ex["s"])) for ex in exs])
    for j in range(ld.R):
        out[f"r{j + 1}_code"] = torch.stack([
            code("r", ex["rels"][j] if j < len(ex["rels"]) else ld._no_rel) for ex in exs])
    out["o_code"] = torch.stack([code("e", ld._entity_label(ex["o"])) for ex in exs])
    is_sent = [ex["kind"] == "sentence" for ex in exs]
    out["o_mask"] = torch.tensor(is_sent, dtype=torch.float32)
    fc = torch.zeros(len(exs), K)
    for i, ex in enumerate(exs):
        if is_sent[i]:
            fc[i] = fact_code(ld.cb, ex["s"], ex["rels"][0], ex["o"]).float()
    out["fact_code"] = fc
    out["fact_mask"] = torch.tensor(is_sent, dtype=torch.float32)
    out["kind"] = [ex["kind"] for ex in exs]
    return out


@pytest.mark.parametrize("kind,K", [("bipolar", 1024), ("real", 128)])
def test_align_batches_equal_the_old_cached_batches_without_a_float_code_cache(kind: str, K: int, tmp_path: Path):
    """The align stream keeps no float32 copy of the codes it draws (the codebook's packed bits are the only
    cache; PREREG.md Amendment 3, A3.3) and gives the batches of before: every tensor ``torch.equal``, the same
    dtypes, the same sampling state. Real small dev data with the s1 align settings when present."""
    from ucm.train import data as D

    s1 = ModelConfig.preset("s1")
    data = DEV_DATA if (kind == "bipolar" and _dev_data_ok()) else make_data_dir(tmp_path / "data")
    args = (data, make_codebooks(K, seed=s1.hv_seed, kind=kind), 32 if data == DEV_DATA else 6, s1.patch_bytes,
            256, 901)
    new = D.AlignmentLoader(*args, question_ratio=0.5, relation_slots=s1.binding_relation_slots)
    old = D.AlignmentLoader(*args, question_ratio=0.5, relation_slots=s1.binding_relation_slots)
    old._old_codes = {}
    for _ in range(300 if data == DEV_DATA else 60):
        a, b = _old_align_next_batch(old), new.next_batch()
        assert a.keys() == b.keys()
        for key in a:
            if isinstance(a[key], torch.Tensor):
                assert a[key].dtype == b[key].dtype and torch.equal(a[key], b[key]), key
            else:
                assert a[key] == b[key], key
    assert old.state_dict() == new.state_dict()
    assert old._old_codes                                                   # the old cache grew ...
    assert not any(isinstance(v, dict) and any(isinstance(x, torch.Tensor) for x in v.values())
                   for v in vars(new).values())                             # ... the new loader holds no code tensors


# =========================================================================== RAM and device bytes

_RSS = """
import resource, sys, torch
sys.path.insert(0, {root!r})
def rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
def cur():
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
"""


def _run(code: str) -> dict:
    out = subprocess.run([sys.executable, "-c", _RSS.format(root=str(UNIFIED)) + code], capture_output=True,
                         text=True, cwd=str(UNIFIED), timeout=600)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ru_maxrss in KB is Linux")
def test_building_a_large_bank_allocates_int8_only():
    """200,000 x 1024 entries through ``MemoryBank.from_memory`` (a stand-in memory with the public API over int8
    rows, as AssociativeMemory gives them): the peak host RAM grows by about N x K x 2 bytes (int8 keys and
    values), not by a float32 copy (N x K x 4 per table, x 2 for the old list of rows plus the stack)."""
    res = _run("""
import json
from ucm.model.core import MemoryBank
N, K = 200_000, 1024
g = torch.Generator().manual_seed(1)
store = torch.empty(N, K, dtype=torch.int8).random_(0, 2, generator=g).mul_(2).sub_(1)
class Mem:
    dim = K
    def ids(self): return list(range(1, N + 1))
    def readable(self, i, include_candidates=False, include_contested=False): return True
    def mean(self, i): return 0.7
    def codes(self, ids):
        idx = torch.tensor(ids) - 1
        return store[idx], store[idx]
m = Mem()
before = rss()
bank = MemoryBank.from_memory(m)
after = rss()
print(json.dumps({"delta": after - before, "compact": bank.compact, "dtype": str(bank.key_codes.dtype),
                  "bytes": bank.nbytes()}))
""")
    N, K = 200_000, 1024
    assert res["compact"] and res["dtype"] == "torch.int8" and res["bytes"] == 2 * N * K + 8 * N
    int8_both = 2 * N * K
    float_one = 4 * N * K
    # int8 codes (two tables) plus the stand-in's two int8 gathers and small blocks; a single float32 table alone
    # would add 800 MB
    assert res["delta"] < 2 * int8_both + 64 * 2**20 < float_one + int8_both, res
    print(f"\n[dev/smoke, not study] from_memory of {N} x {K}: peak host RAM +{res['delta'] / 2**20:.0f} MB "
          f"(int8 keys+values {int8_both / 2**20:.0f} MB; one float32 table would be {float_one / 2**20:.0f} MB)")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ru_maxrss in KB is Linux")
def test_associative_memory_and_bank_ram_per_entry_is_compact():
    """A real AssociativeMemory of 60,000 bipolar 1024-entries keeps its codes as packed bits only (2 x 128 bytes
    per entry, doubling capacity) -- no RAM cache rows; writing them grows the RAM by the metadata and packed
    rows, not by K x 4 bytes per code; building the bank adds about N x K x 2 bytes (int8)."""
    res = _run("""
import json
from ucm.memory import AssociativeMemory
from ucm.model.core import MemoryBank
N, K = 60_000, 1024
g = torch.Generator().manual_seed(2)
codes = torch.empty(64, K, dtype=torch.int8).random_(0, 2, generator=g).mul_(2).sub_(1).float()
mem = AssociativeMemory(K, "bipolar")
before_mem = cur()
for i in range(N):
    mem.write(codes[i % 64], codes[(i * 7) % 64])
mem_delta = cur() - before_mem
before = rss()
bank = MemoryBank.from_memory(mem)
after = rss()
print(json.dumps({"delta": after - before, "mem_delta": mem_delta, "cache_rows": mem._key_cache.numel(),
                  "packed_bytes": mem._keys.arr.nbytes + mem._values.arr.nbytes, "n": len(bank),
                  "compact": bank.compact}))
""")
    N, K = 60_000, 1024
    assert res["n"] == N and res["compact"] and res["cache_rows"] == 0
    assert res["packed_bytes"] == 2 * 65536 * K // 8                          # capacity 2^16 rows x 128 bytes
    assert res["mem_delta"] < N * K * 2 // 2, res                             # less than an int8 copy of the codes
    assert res["delta"] < 2 * N * K + 64 * 2**20, res                         # old code: >= 2 x 4 x N x K
    print(f"\n[dev/smoke, not study] AssociativeMemory of {N} bipolar entries: +{res['mem_delta'] / N:.0f} bytes "
          f"per entry (metadata, sqlite, packed rows); bank +{res['delta'] / 2**20:.0f} MB")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ru_maxrss in KB is Linux")
def test_pad_bank_draws_int8_blocks_only_and_is_deterministic():
    res = _run("""
import json
from ucm import probe as PR
from ucm.model.core import MemoryBank
K, target = 1024, 200_000
small = torch.empty(5, K, dtype=torch.int8).random_(0, 2).mul_(2).sub_(1)
bank = MemoryBank(small, small, torch.arange(5) + 10)
before = rss()
big = PR.pad_bank(bank, target)
after = rss()
print(json.dumps({"delta": after - before, "n": len(big), "compact": big.compact,
                  "dtype": str(big.key_codes.dtype), "ids_ok": big.ids.tolist()[:7] == [10, 11, 12, 13, 14, 15, 16],
                  "bipolar": bool(((big.key_codes == 1) | (big.key_codes == -1)).all())}))
""")
    K, target = 1024, 200_000
    assert res["n"] == target and res["compact"] and res["dtype"] == "torch.int8" and res["ids_ok"] and res["bipolar"]
    # the int8 result (2 x 200 MB) plus one block; today's int64 randint alone was 8 x N x K = 1.6 GB per table
    assert res["delta"] < 2 * target * K + 2 * PR.PAD_CHUNK_ROWS * K + 64 * 2**20, res
    # deterministic in the seed, and the block size does not change the draws' order within a table
    b0 = MemoryBank(_bipolar(3, 64, 1), _bipolar(3, 64, 2), torch.arange(3))
    p1, p2 = PR.pad_bank(b0, 300), PR.pad_bank(b0, 300)
    assert torch.equal(p1.key_codes, p2.key_codes) and torch.equal(p1.value_codes, p2.value_codes)
    assert torch.equal(p1.ids, torch.arange(300)) and torch.equal(p1.key_codes[:3], b0.key_codes)
    assert not torch.equal(PR.pad_bank(b0, 300, seed=1).key_codes, p1.key_codes)
    assert not torch.equal(p1.key_codes[3:], p1.value_codes[3:])
    e = PR.pad_bank(MemoryBank.empty(64), 50)
    assert e.compact and len(e) == 50 and torch.equal(e.ids, torch.arange(50))
    assert PR.pad_bank(b0, 2) is b0


def test_study_size_bank_device_bytes():
    """GPU bytes of the study bank, from the measured per-entry bytes of a compact bank on this machine (CPU):
    int8 codes, float32 row norms and long ids per entry, times the study bank size the probe would pad to
    (818,884 facts_train x the dev data's entries per fact)."""
    n, K = 1000, 1024
    bank = MemoryBank(_bipolar(n, K, 5), _bipolar(n, K, 6), torch.arange(n))
    per_entry = PR.bank_device_bytes(bank, torch.device("cpu")) / n
    assert per_entry == 2 * K + 2 * 4 + 8                                   # int8 key + value, two norms, id
    old_per_entry = 2 * 2 * K * 4 + 8                                       # float32 keys/values + unit copies, id
    per_fact = 1.153                                                         # measured on the small dev data
    entries = int(818_884 * per_fact + 0.5)
    print(f"\n[dev/smoke, not study] study bank ~{entries} entries x K={K}: {per_entry * entries / 2**30:.2f} GiB "
          f"on the GPU with int8 codes (was {old_per_entry * entries / 2**30:.2f} GiB as float32 codes plus the "
          f"cached float32 unit copies)")
    assert per_entry * entries < 2.0 * 2**30


# =========================================================================== local mode: the RAM check

def test_local_setup_and_probe_warn_when_linux_has_too_little_ram(tmp_path: Path):
    """Local mode only: MemTotal (a stand-in /proc/meminfo) below the need gives a WARNING that points to
    .wslconfig (LOCAL_WSL.md section 1.6); enough RAM gives one line; RunPod mode prints nothing new."""
    import shutil

    from test_amendment2 import LOCAL, RUNPOD, _bash, _fake_nvidia_smi
    if shutil.which("bash") is None:
        pytest.skip("bash is needed")
    ws = tmp_path / "ws"
    bin_dir = _fake_nvidia_smi(tmp_path / "bin")
    low, high = tmp_path / "meminfo-low", tmp_path / "meminfo-high"
    low.write_text("MemTotal:        8037276 kB\nMemFree:         7000000 kB\n")
    high.write_text("MemTotal:       65000000 kB\nMemFree:        60000000 kB\n")
    env = {"UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": "", "UCM_CUDA_TAG": "", "HOME": str(tmp_path),
           "PATH": f"{bin_dir}:{os.environ['PATH']}", "UCM_WSL_HOST_DRIVE": str(tmp_path), "UCM_SKIP_TESTS": "1",
           "UCM_DISK_NEED_GB": "1"}
    r = _bash([str(LOCAL), "setup", "--usd-per-hour", "0.075"], {**env, "UCM_MEMINFO": str(low)})
    assert r.returncode == 2 and "give --ref" in r.stderr                   # a warning only; setup goes on
    assert "WARNING: this Linux has 7.7 GiB of RAM (MemTotal)" in r.stderr
    assert "C:\\Users\\<you>\\.wslconfig" in r.stderr and "[wsl2]" in r.stderr and "section 1.6" in r.stderr
    r = _bash([str(LOCAL), "setup", "--usd-per-hour", "0.075"], {**env, "UCM_MEMINFO": str(high)})
    assert r.returncode == 2 and "this Linux has" not in r.stderr and "RAM: 62.0 GiB in this Linux" in r.stdout
    for phase in ("setup", "probe"):
        r = _bash([str(LOCAL), phase, "--dry-run", "--ref", "main", "--usd-per-hour", "0.075"], env)
        assert r.returncode == 0 and "would check that this Linux has at least" in r.stdout, phase
    # RunPod mode: no RAM check, output unchanged
    for phase in ("setup", "probe"):
        r = _bash([str(RUNPOD), phase, "--dry-run", "--ref", "main", "--usd-per-hour", "0.4"],
                  {**env, "UCM_MEMINFO": str(low)})
        assert r.returncode == 0 and "RAM" not in r.stdout + r.stderr, phase
    guide = (UNIFIED / "experiments" / "s1" / "LOCAL_WSL.md").read_text(encoding="utf-8")
    assert "### 1.6 RAM for Linux: `.wslconfig`" in guide and "memory=" in guide


# =========================================================================== the amendment text

def test_prereg_amendment_3_is_an_addition():
    text = (UNIFIED / "experiments" / "s1" / "PREREG.md").read_text(encoding="utf-8")
    assert "fail" not in text.lower()
    assert text.count("## Amendment 3 (registered before any study run, 2026-12-17)") == 1
    before, a3 = text.split("## Amendment 3 (registered", 1)
    assert "## Amendment 2 (registered" in before and "### A2.9" in before   # appended after Amendment 2
    flat = " ".join(a3.split())
    for needle in ("int8", "bit for bit", "test_compact_reads_with_exact_similarity_ties",
                   "test_training_steps_are_identical_with_the_old_float_bank_and_the_compact_bank",
                   "every arm (A, B, C, D)", "including all of A2.8", ".wslconfig", "818,884"):
        assert needle in flat, needle
    assert "*Amendment 3 (end of this file):*" in before                    # the pointer next to Amendment 2's
