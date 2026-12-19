#!/usr/bin/env python3
"""Memory-read benchmark: exact fp32 scoring vs the fp16 pre-search (PREREG.md Amendment 4). Dev benchmark, not study.

Usage::

    # on the GPU (local_s1.sh bench-read runs this): a synthetic int8 bank of the study size, s1 query counts
    python scripts/bench_memory_read.py --device cuda [--entries 944173] [--queries 8192,2048] \\
        [--kinds random,near] [--m 64] [--dup-group 100,300] [--repeats 3] [--out bench_read.json]

    # mismatch rates per M on CPU (slow; small sizes), synthetic or the small dev data's training bank
    python scripts/bench_memory_read.py --device cpu --entries 50000 --queries 1024 --m 16,32,64,128 --no-timing
    python scripts/bench_memory_read.py --device cpu --dev-bank data_cache/dev --queries 2048 --m 16,32,64,128 \\
        --kinds text,random,near --no-timing

What it does (labelled "dev benchmark, not study" in every line and in the JSON):

* **Bank.** ``--entries`` synthetic random +1/-1 entries of K = ``--k-dim`` (default the study bank's 944,173 x
  1024), built directly on the device in int8 blocks (no float copy), or, with ``--dev-bank DIR``, the training
  bank of the small dev data (``train_bp.build_training_bank`` with the codebooks of hv_seed 0; the data's
  manifest must say ``small: true``). It never reads the study data.
* **Queries** (``--kinds``): ``random`` (Gaussian directions: no structure, the worst case for near-ties in the
  far tail of the scores), ``model`` (a randomly initialised ``W_q`` of the s1 shape 640 -> 1024 applied to
  Gaussian hidden states), ``near`` (a stored key plus Gaussian noise of the same norm: cosine about 0.7 with
  it) and, with ``--dev-bank``, ``text`` (the memory-level hidden states of a randomly initialised core of the
  ``tiny`` width with K = 1024 on real dev text, through its own ``W_q``; the s1 model itself is never run).
* **Reader.** ``ucm.model.core.MemoryReader`` with the s1 read settings (top-k 8, chunk 4,096, temperature 0.1),
  ``W_q`` the identity (the queries above are passed in directly) and a random ``W_o`` (std 0.05) so that r is
  not zero. The exact path is the reader with the pre-search off; the pre-search path the same reader with
  ``memory_presearch`` "fp16" and M from ``--m`` (on CPU the pre-search is forced on and emulated:
  ``ucm.model.core.presearch_scores``).
* **Mismatch** per query kind and M: the share of queries whose top-k id set differs from the exact path's, the
  share whose ids are the same but in another order, the share whose exact top-k is not inside the fp16 top-M
  candidates (a pre-search miss), the largest |r| and weight difference, and for every query whose set differs
  the float64 cosine gap between what the exact path picked and the pre-search did not, and vice versa (a
  differing pick is a near-tie when this gap is at the level of the fp16 or fp32 rounding).
* **Equal-key groups and the tie rule.** The largest group of entries with exactly equal keys in the bank is
  reported against M (``equal_keys``). ``--dup-group 100,300`` plants groups of that many entries with one key,
  spread over the whole bank (so over several pre-search blocks, and larger than M = 64). For every planted group
  and for the bank's largest group, one query equal to the group's key is placed among the queries of each read
  (``--queries``, so the pre-search runs at the study's block sizes), and the pre-search path must read the k
  lowest entry ids of the group (``tie_rule``; Amendment 4: both stages break exact ties toward the lower entry
  id, provided equal keys get bit-equal fp16 scores, which this checks on the GPU). The exact path's picks are
  reported beside them (its tie order is ``torch.topk``'s, unspecified).
* **Timing** (``--no-timing`` skips it): forward + backward of one read of n queries (``--queries``) per path,
  ``--repeats`` times after one warm-up, median seconds and peak CUDA memory. On CPU the timings say nothing
  about the GPU.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import torch  # noqa: E402
from torch import nn  # noqa: E402

from ucm.model import core as C  # noqa: E402
from ucm.model.config import ModelConfig  # noqa: E402

LABEL = "dev benchmark, not study"
STUDY_ENTRIES = 944_173
S1_H = 640
BLOCK_ROWS = 16384


def say(msg: str) -> None:
    print(f"[{LABEL}] {msg}", flush=True)


def reader_config(k_dim: int, m: int, top_k: int = 8, chunk: int = 4096) -> ModelConfig:
    """The reader's config: K = ``k_dim``, H = K (identity W_q), the s1 read settings, pre-search M (0 = off)."""
    return ModelConfig(name="bench-read", hv_dim=k_dim, d_model=64, n_columns=16, column_width=k_dim // 16,
                       memory_top_k=top_k, memory_chunk=chunk, memory_presearch="fp16" if m else "off",
                       memory_presearch_m=int(m))


def make_reader(k_dim: int, m: int, device: torch.device, seed: int, top_k: int = 8) -> C.MemoryReader:
    torch.manual_seed(seed)
    r = C.MemoryReader(reader_config(k_dim, m, top_k))
    with torch.no_grad():
        r.W_q.weight.copy_(torch.eye(k_dim))
        nn.init.normal_(r.W_o.weight, std=0.05)
    r.presearch_cpu = device.type != "cuda"
    return r.to(device)


def synthetic_bank(n: int, k_dim: int, device: torch.device, seed: int, dup_frac: float = 0.0,
                   dup_groups: list[int] | None = None) -> C.MemoryBank:
    """``n`` random +1/-1 entries as an int8 compact bank built on ``device`` in blocks (no float copy). With
    ``dup_frac`` > 0 that share of the rows get the key of another row (a pool of half as many rows), so about
    1.5 x ``dup_frac`` of the rows share their key with another row, in groups of about 3, with their own random
    values: entries with equal keys, as in the real banks (one fact subject and relation with several objects).
    ``dup_groups`` (sizes) plants, after that, one group per size whose rows (random, over the whole bank, distinct
    across groups) all get the key of the group's first row."""
    g = torch.Generator(device=device).manual_seed(seed)
    keys = torch.empty(n, k_dim, dtype=torch.int8, device=device)
    vals = torch.empty(n, k_dim, dtype=torch.int8, device=device)
    for t in (keys, vals):
        for s0 in range(0, n, BLOCK_ROWS):
            blk = t[s0:s0 + BLOCK_ROWS]
            blk.copy_(torch.randint(0, 2, blk.shape, generator=g, device=device, dtype=torch.int8))
            blk.mul_(2).sub_(1)
    n_dup = int(float(dup_frac) * n)
    if n_dup > 0:
        gc = torch.Generator().manual_seed(seed + 1)
        perm = torch.randperm(n, generator=gc)
        dst, pool = perm[:n_dup], perm[n_dup:n_dup + max(1, n_dup // 2)]
        src = pool[torch.randint(0, len(pool), (n_dup,), generator=gc)]
        for a in range(0, n_dup, BLOCK_ROWS):
            keys[dst[a:a + BLOCK_ROWS].to(device)] = keys[src[a:a + BLOCK_ROWS].to(device)]
    sizes = [int(x) for x in (dup_groups or []) if int(x) > 1]
    if sizes:
        if sum(sizes) > n:
            raise SystemExit(f"--dup-group {sizes}: more rows than the bank's {n}")
        perm = torch.randperm(n, generator=torch.Generator().manual_seed(seed + 2))
        a = 0
        for g in sizes:
            rows = perm[a:a + g].sort().values.to(device)
            keys[rows] = keys[rows[0]].clone()
            a += g
    return C.MemoryBank._wrap(keys, vals, torch.arange(n, device=device), compact=True)


def equal_key_groups(bank: C.MemoryBank, top: int = 3) -> list[dict[str, Any]]:
    """The ``top`` largest groups of entries with exactly equal keys: [{"size", "rows" (ascending)}], largest first.
    Rows are grouped by two exact integer hashes of their +1/-1 codes (random weights, int64 sums in blocks) and
    every reported group is then checked row by row against its first row's key, so a hash collision can only
    shrink a group to its true members, never merge different keys."""
    codes = bank.key_codes
    if codes.dtype.is_floating_point and not bool((codes.abs() == 1).all()):
        _, inv, counts = torch.unique(codes, dim=0, return_inverse=True, return_counts=True)   # a real-valued bank
    else:
        g = torch.Generator().manual_seed(12345)
        w = torch.randint(1, 2 ** 20, (codes.shape[1], 2), generator=g, dtype=torch.int64).to(codes.device)
        h = torch.empty(len(bank), dtype=torch.int64, device=codes.device)
        for s0 in range(0, len(bank), BLOCK_ROWS):
            c = codes[s0:s0 + BLOCK_ROWS].to(torch.int64)
            hh = torch.stack([(c * w[:, 0]).sum(-1), (c * w[:, 1]).sum(-1)], dim=-1)      # each |.| < 2^30
            h[s0:s0 + BLOCK_ROWS] = hh[:, 0] * (2 ** 32) + hh[:, 1]
        _, inv, counts = torch.unique(h, return_inverse=True, return_counts=True)
    out = []
    for u in torch.argsort(counts, descending=True)[:top].tolist():
        if int(counts[u]) < 2:
            break
        rows = torch.nonzero(inv == u).flatten()
        rows = rows[(codes[rows] == codes[rows[0]]).all(dim=-1)]
        out.append({"size": int(rows.numel()), "rows": rows.tolist()})
    return sorted(out, key=lambda d: -d["size"])


def tie_rule(bank: C.MemoryBank, groups: list[dict[str, Any]], n: int, m: int, seed: int) -> list[dict[str, Any]]:
    """For each group of equal keys ({"size", "rows", "source"}): one query equal to the group's key, placed among
    ``n`` random queries (the read's shapes are the study's), read with the pre-search (M = ``m``) and exactly. The
    pre-search must read the k lowest entry ids of the group (Amendment 4); the exact path's picks are reported
    beside (``torch.topk``'s tie order). Returns one record per group."""
    dev = bank.device
    k = 8
    q = torch.randn(max(n, len(groups)), bank.dim, generator=torch.Generator().manual_seed(seed)).to(dev)
    for j, grp in enumerate(groups):
        q[j] = bank.key_codes[grp["rows"][0]].float()
    _, i_pre = read(make_reader(bank.dim, m, dev, seed), q, bank)
    _, i_ex = read(make_reader(bank.dim, 0, dev, seed), q, bank)
    recs = []
    for j, grp in enumerate(groups):
        want = sorted(int(bank.ids[r]) for r in grp["rows"])[:k]
        got = sorted(i_pre["ids"][j].tolist())
        ex = sorted(i_ex["ids"][j].tolist())
        recs.append({"source": grp["source"], "group_size": grp["size"], "m": m, "queries": int(q.shape[0]),
                     "lowest_ids": want, "presearch_ids": got, "exact_ids": ex,
                     "ok": got == want, "exact_lowest": ex == want})
    return recs


def dev_bank(data_dir: Path, device: torch.device) -> C.MemoryBank:
    """The small dev data's training bank (refuses data whose manifest does not say small: true)."""
    from ucm.reason import make_codebooks
    from ucm.train import train_bp as TB

    man = json.loads((Path(data_dir) / "manifest.json").read_text(encoding="utf-8"))
    if man.get("small") is not True:
        raise SystemExit(f"{data_dir}: --dev-bank takes the small dev data only (manifest small: true); this "
                         f"benchmark never reads the study data")
    cb = make_codebooks(1024, seed=ModelConfig().hv_seed, kind="bipolar")
    return TB.build_training_bank(data_dir, cb).to(device)


def text_queries(data_dir: Path, n: int, seed: int) -> torch.Tensor:
    """Memory-level queries ``W_q h`` of a randomly initialised core of the tiny width with K = 1024 on real dev
    text (``n`` positions; the s1 model is never run)."""
    from ucm.model.model import UnifiedModel
    from ucm.train.data import ByteStreamLoader

    torch.manual_seed(seed)
    model = UnifiedModel(ModelConfig.preset("tiny", hv_dim=1024)).eval()
    rows, T = 8, max(8, math.ceil(n / 8))
    loader = ByteStreamLoader(data_dir, "train", rows, T, model.cfg.patch_bytes, seed)
    seen: list[torch.Tensor] = []
    hook = model.core.reader.register_forward_pre_hook(lambda mod, args: seen.append(args[0].detach()))
    try:
        with torch.no_grad():
            model.text_nll(loader.next_batch()["bytes"])
    finally:
        hook.remove()
    h = seen[0].reshape(-1, seen[0].shape[-1])[:n]
    with torch.no_grad():
        return nn.functional.linear(h.float(), model.core.reader.W_q.weight.float())


def make_queries(kind: str, n: int, bank: C.MemoryBank, device: torch.device, seed: int,
                 data_dir: Path | None = None) -> torch.Tensor:
    g = torch.Generator(device="cpu").manual_seed(seed)
    K = bank.dim
    if kind == "random":
        q = torch.randn(n, K, generator=g)
    elif kind == "model":
        torch.manual_seed(seed)
        w_q = nn.Linear(S1_H, K, bias=False)                      # default init of the reader's W_q (s1 shape)
        with torch.no_grad():
            q = w_q(torch.randn(n, S1_H, generator=g))
    elif kind == "near":
        idx = torch.randint(0, len(bank), (n,), generator=g)
        keys = bank.key_codes[idx.to(bank.device)].float().cpu()
        keys = keys / keys.norm(dim=-1, keepdim=True)
        noise = torch.randn(n, K, generator=g)
        q = keys + noise / noise.norm(dim=-1, keepdim=True)        # cosine about 0.71 with the stored key
    elif kind == "text":
        if data_dir is None:
            raise SystemExit("query kind 'text' needs --dev-bank")
        q = text_queries(data_dir, n, seed)
    else:
        raise SystemExit(f"unknown query kind {kind!r}")
    return q.to(device)


def read(reader: C.MemoryReader, q: torch.Tensor, bank: C.MemoryBank):
    with torch.no_grad():
        return reader(q, bank)


def cos64(q: torch.Tensor, bank: C.MemoryBank, idx: torch.Tensor, per: int = 128) -> torch.Tensor:
    """float64 cosine of each query with the bank rows ``idx [n, j]`` (in query chunks of ``per``)."""
    out = torch.empty(idx.shape, dtype=torch.float64, device=q.device)
    for a in range(0, q.shape[0], per):
        keys = bank.key_codes[idx[a:a + per]].double()
        keys = keys / keys.norm(dim=-1, keepdim=True)
        qa = q[a:a + per].double()
        out[a:a + per] = ((qa / qa.norm(dim=-1, keepdim=True))[:, None, :] * keys).sum(-1)
    return out


def _rows(bank: C.MemoryBank, ids: torch.Tensor) -> torch.Tensor:
    """Bank rows of the entry ids ``ids`` (the ids are sorted ascending, as ``MemoryBank.from_memory`` builds)."""
    return torch.searchsorted(bank.ids, ids.contiguous())


def mismatch(q: torch.Tensor, bank: C.MemoryBank, m: int, seed: int, exact: tuple) -> dict[str, Any]:
    """Mismatch of the pre-search path (M = ``m``) against the exact path's read ``exact`` (r, info).

    Exact ties: entries with equal keys have exactly equal similarities; which of them the exact path reads when
    they straddle the k-th place is decided by ``torch.topk``'s tie order (unspecified; another on CPU and GPU),
    the pre-search path takes the lower entry id. A query whose id set differs only among entries of exactly
    equal float64 cosine is counted as ``tie_only``; the others as ``beyond_ties``."""
    dev = q.device
    r0, i0 = exact
    rd = make_reader(bank.dim, m, dev, seed)
    r1, i1 = read(rd, q, bank)
    id0, id1 = i0["ids"], i1["ids"]
    set_diff = (id0.sort(dim=-1).values != id1.sort(dim=-1).values).any(dim=-1)
    same_ids = (id0 == id1).all(dim=-1)
    order_diff = ~same_ids & ~set_diff
    rows0, rows1 = _rows(bank, id0), _rows(bank, id1)
    c0 = cos64(q, bank, rows0).sort(dim=-1, descending=True).values
    c1 = cos64(q, bank, rows1).sort(dim=-1, descending=True).values
    beyond = set_diff & (c0 != c1).any(dim=-1)
    tie_only = set_diff & ~beyond
    # pre-search miss: the M fp16 candidates do not hold entries with the exact top-k's cosines
    with torch.no_grad():
        qn = q / q.norm(dim=-1, keepdim=True).clamp_min(1e-8)
        cand = rd._presearch_select(qn, bank.rows(dev), len(bank), min(m, len(bank)))
    cc = cos64(q, bank, cand).sort(dim=-1, descending=True).values[:, :c0.shape[1]]
    miss = (cc != c0).any(dim=-1)
    gaps = []
    for j in torch.nonzero(beyond).flatten().tolist():
        a = [x for x in rows0[j].tolist() if x not in set(rows1[j].tolist())]      # exact picked, pre-search not
        b = [x for x in rows1[j].tolist() if x not in set(rows0[j].tolist())]      # pre-search picked, exact not
        ca = cos64(q[j:j + 1], bank, torch.tensor([a], device=dev))[0]
        cb = cos64(q[j:j + 1], bank, torch.tensor([b], device=dev))[0]
        gaps.append(float(ca.max() - cb.min()))
    dr = (r0 - r1).abs().reshape(r0.shape[0], -1).max(dim=-1).values
    return {"m": m, "queries": int(q.shape[0]), "set_differs": float(set_diff.float().mean()),
            "set_differs_n": int(set_diff.sum()), "tie_only_n": int(tie_only.sum()),
            "beyond_ties": float(beyond.float().mean()), "beyond_ties_n": int(beyond.sum()),
            "order_only_differs": float(order_diff.float().mean()), "order_only_differs_n": int(order_diff.sum()),
            "presearch_miss": float(miss.float().mean()), "presearch_miss_n": int(miss.sum()),
            "max_abs_r_diff": float(dr.max()),
            "max_abs_r_diff_same_ids": float(dr[same_ids].max()) if bool(same_ids.any()) else None,
            "max_abs_r_diff_same_set": float(dr[~set_diff].max()) if bool((~set_diff).any()) else None,
            "max_abs_weight_diff_same_set": float((i0["weights"].sort(-1).values - i1["weights"].sort(-1).values)
                                                  .abs()[~set_diff].max()) if bool((~set_diff).any()) else None,
            "max_cos64_gap_beyond_ties": max(gaps) if gaps else None,
            "min_cos64_gap_beyond_ties": min(gaps) if gaps else None}


def kth_spacing(q: torch.Tensor, bank: C.MemoryBank, exact: tuple, k: int) -> float | None:
    """Median float64 gap between the k-th and the (k+1)-th best entries (exact top-(k+1) by an exact read)."""
    rd = make_reader(bank.dim, 0, q.device, 0, top_k=k + 1)
    _, info = read(rd, q, bank)
    ids = info["ids"]
    if ids.shape[1] < k + 1:
        return None
    c = cos64(q, bank, _rows(bank, ids)).sort(dim=-1, descending=True).values
    return float((c[:, k - 1] - c[:, k]).median())


def time_read(reader: C.MemoryReader, q: torch.Tensor, bank: C.MemoryBank, repeats: int) -> dict[str, Any]:
    """Median seconds of forward + backward of one read, and the peak CUDA memory of it."""
    dev = q.device
    G = torch.randn(q.shape[0], reader.H, generator=torch.Generator().manual_seed(1)).to(dev)
    times = []
    peak = None
    for i in range(repeats + 1):
        reader.zero_grad(set_to_none=True)
        x = q.detach().clone().requires_grad_(True)
        if dev.type == "cuda":
            torch.cuda.synchronize(dev)
            torch.cuda.reset_peak_memory_stats(dev)
            base = torch.cuda.memory_allocated(dev)
        t0 = time.perf_counter()
        r, _ = reader(x, bank)
        (r * G).sum().backward()
        if dev.type == "cuda":
            torch.cuda.synchronize(dev)
            peak = (torch.cuda.max_memory_allocated(dev) - base) / 2 ** 20
        if i:                                               # the first call is a warm-up
            times.append(time.perf_counter() - t0)
    return {"s_median": statistics.median(times), "s_all": times, "peak_extra_mb": peak}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=f"memory-read benchmark, exact vs fp16 pre-search ({LABEL})")
    p.add_argument("--device", default="cuda", choices=("cuda", "cpu"))
    p.add_argument("--entries", type=int, default=STUDY_ENTRIES, help="synthetic bank entries (default: study size)")
    p.add_argument("--k-dim", type=int, default=1024)
    p.add_argument("--dup-frac", type=float, default=0.0,
                   help="synthetic bank: share of rows that copy another row's key (entries with equal keys)")
    p.add_argument("--dup-group", default="",
                   help="synthetic bank: plant groups of equal keys of these sizes (comma list, e.g. 100,300: larger "
                        "than M, spread over the bank) and check the tie rule on them")
    p.add_argument("--dev-bank", default=None, help="small dev data directory: use its training bank instead")
    p.add_argument("--queries", default="8192,2048", help="query counts per read (s1: 8192 text, 2048 align)")
    p.add_argument("--kinds", default="random,near", help="query kinds: random, model, near, text (--dev-bank)")
    p.add_argument("--m", default="64", help="pre-search M values (comma list), e.g. 16,32,64,128")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--seed", type=int, default=900)
    p.add_argument("--no-timing", action="store_true", help="mismatch only")
    p.add_argument("--no-mismatch", action="store_true", help="timing only")
    p.add_argument("--out", default=None, help="write the results as JSON here")
    args = p.parse_args(argv)
    dev = torch.device(args.device)
    if dev.type == "cuda" and not torch.cuda.is_available():
        raise SystemExit("--device cuda: CUDA is not available")
    ms = [int(x) for x in args.m.split(",") if x.strip()]
    ns = [int(x) for x in args.queries.split(",") if x.strip()]
    kinds = [x.strip() for x in args.kinds.split(",") if x.strip()]
    dup_groups = [int(x) for x in args.dup_group.split(",") if x.strip()]
    if dup_groups and args.dev_bank:
        raise SystemExit("--dup-group plants groups in the synthetic bank; it does not go with --dev-bank")
    t0 = time.perf_counter()
    if args.dev_bank:
        bank = dev_bank(Path(args.dev_bank), dev)
        bank_desc = f"small dev data training bank ({args.dev_bank})"
    else:
        bank = synthetic_bank(args.entries, args.k_dim, dev, args.seed, args.dup_frac, dup_groups)
        bank_desc = "synthetic random +1/-1 entries (int8)" + (
            f", {args.dup_frac:g} of the rows copy another row's key" if args.dup_frac else "") + (
            f", planted groups of equal keys of {', '.join(map(str, dup_groups))} entries" if dup_groups else "")
    say(f"bank: {len(bank)} entries x K={bank.dim}, {bank_desc}, {bank.nbytes() / 2 ** 20:.0f} MB on {dev} "
        f"(built in {time.perf_counter() - t0:.1f} s)")
    gpu = torch.cuda.get_device_name(dev) if dev.type == "cuda" else None
    res: dict[str, Any] = {"label": LABEL, "device": str(dev), "gpu_name": gpu, "torch": torch.__version__,
                           "cuda": torch.version.cuda, "bank_entries": len(bank), "k_dim": bank.dim,
                           "bank": bank_desc, "dup_frac": args.dup_frac if not args.dev_bank else None,
                           "top_k": 8, "chunk": 4096, "m_values": ms, "seed": args.seed,
                           "presearch_block_bytes": C.PRESEARCH_BLOCK_BYTES,
                           "presearch_rescore_bytes": C.PRESEARCH_RESCORE_BYTES,
                           "emulated_presearch_on_cpu": dev.type != "cuda", "mismatch": [], "timing": [],
                           "dup_groups": dup_groups, "tie_rule": []}
    # the largest groups of equal keys against M, and the tie rule on them (and on every planted group)
    found = equal_key_groups(bank, top=1 + len(dup_groups))
    largest = found[0]["size"] if found else 1
    res["equal_keys"] = {"largest_group": largest, "largest_groups": [g["size"] for g in found],
                         "m_values": ms, "larger_than": [m for m in ms if largest > m]}
    say(f"equal keys: largest group of entries with one key has {largest} entries"
        + (f" (larger than M={', '.join(map(str, res['equal_keys']['larger_than']))})"
           if res["equal_keys"]["larger_than"] else "") + f"; groups: {res['equal_keys']['largest_groups']}")
    groups = [{**g, "source": "largest in the bank" if i == 0 else "planted or found"}
              for i, g in enumerate(found) if g["size"] >= 2]
    if groups and not args.no_mismatch:
        for n in ns:
            for m in ms:
                for rec in tie_rule(bank, groups, n, m, args.seed + 7):
                    res["tie_rule"].append(rec)
                    say(f"tie rule n={rec['queries']} M={m}: group of {rec['group_size']} equal keys "
                        f"({rec['source']}): pre-search read the {len(rec['lowest_ids'])} lowest entry ids: "
                        f"{'yes' if rec['ok'] else 'NO'}; exact path read them: "
                        f"{'yes' if rec['exact_lowest'] else 'no (torch.topk tie order)'}")
        res["tie_rule_ok"] = all(r["ok"] for r in res["tie_rule"])
        say(f"tie rule (lower entry id among equal keys, Amendment 4): "
            f"{'held in every check' if res['tie_rule_ok'] else 'VIOLATED: report this to the owner'} "
            f"({len(res['tie_rule'])} checks)")
    for kind in kinds:
        for n in ns:
            q = make_queries(kind, n, bank, dev, args.seed + n, Path(args.dev_bank) if args.dev_bank else None)
            n = int(q.shape[0])
            if not args.no_mismatch:
                exact = read(make_reader(bank.dim, 0, dev, args.seed), q, bank)
                spacing = kth_spacing(q, bank, exact, 8)
                for m in ms:
                    mm = {"kind": kind, **mismatch(q, bank, m, args.seed, exact), "median_cos64_gap_k_k1": spacing}
                    res["mismatch"].append(mm)
                    gap = mm["max_cos64_gap_beyond_ties"]
                    rs = mm["max_abs_r_diff_same_set"]
                    say(f"mismatch {kind} n={n} M={m}: top-8 id set differs {100 * mm['set_differs']:.3f}% "
                        f"({mm['set_differs_n']}: {mm['tie_only_n']} only among exactly tied entries, "
                        f"{mm['beyond_ties_n']} beyond ties = {100 * mm['beyond_ties']:.3f}%), same set in another "
                        f"order {100 * mm['order_only_differs']:.3f}%, pre-search miss "
                        f"{100 * mm['presearch_miss']:.3f}%; max |r| diff {mm['max_abs_r_diff']:.3g} (same set: "
                        + ("-" if rs is None else f"{rs:.3g}") + ")"
                        + ("" if gap is None else f"; float64 cosine gap beyond ties <= {gap:.3g}")
                        + ("" if spacing is None else f" (median gap 8th-9th: {spacing:.3g})"))
            if not args.no_timing:
                for m in [0] + ms:
                    rd = make_reader(bank.dim, m, dev, args.seed)
                    t = time_read(rd, q, bank, args.repeats)
                    res["timing"].append({"kind": kind, "queries": n, "m": m,
                                          "path": "exact" if m == 0 else "presearch", **t})
                    pk = "" if t["peak_extra_mb"] is None else f", peak +{t['peak_extra_mb']:.0f} MB"
                    say(f"timing {kind} n={n} {'exact fp32' if m == 0 else f'pre-search M={m}'}: "
                        f"{t['s_median']:.4f} s per read (forward + backward){pk}")
                ex = next(t["s_median"] for t in res["timing"] if t["kind"] == kind and t["queries"] == n
                          and t["m"] == 0)
                for t in res["timing"]:
                    if t["kind"] == kind and t["queries"] == n and t["m"]:
                        t["speedup"] = ex / t["s_median"]
                        say(f"speed-up {kind} n={n} M={t['m']}: x{t['speedup']:.2f}")
    res["gemm_mode"] = C.PRESEARCH_GEMM_MODE if dev.type == "cuda" else "cpu emulation (fp16 operands, fp32 sums)"
    say(f"fp16 GEMM: {res['gemm_mode']}")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(res, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        say(f"written {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
