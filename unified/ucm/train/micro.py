"""Micro-batching with gradient accumulation: contingency K2 of the S1 study (owner: S1.2 harness).

PREREG.md section 10 (K2) and Amendment 2: an arm that runs out of GPU
memory trains with 2, 4 or 8 micro-batches. The examples per optimizer step
stay the same (the batch is split by rows, every stream into the same number
of equal parts), FF negatives are drawn from the full batch before it is
split, and every row carries its state as before (the carried ``CoreState``
is split and concatenated by rows). The optimizer, clip, scheduler and the
carried state are untouched: one optimizer step per batch, as with one
micro-batch.

**What is exact and why.** Every forward pass of the model is row-wise: a
row's activations depend only on that row's inputs, its carried state and
the parameters (recurrences run along time inside a row; the memory read,
the router and the plastic fast weights F are per row and position; dropout
is 0 in every preset; this module refuses ``dropout > 0``). Rows interact
only in the reductions of the loss terms (``ucm.model.losses``):

* masked means (byte CE, latent MSE, value MSE, the FF terms), the physics
  obs MSE and the binding cosine divide by a count over the *whole* batch;
* ``router_balance`` uses the batch's column fractions ``f`` (a detached
  count) and the batch mean of the router probabilities;
* ``vc_loss`` is a non-linear function of the batch mean and covariance.

``BatchSplit`` makes all of them batch-exact. Pass 1 (no gradient) runs the
forward of every micro-batch and collects, per loss call, the whole-batch
statistics (counts, column selections, and for vc the float64 sums of z and
z z^T). Pass 2 runs each micro-batch again with gradient: every reduction
then divides by the whole-batch count (so the micro-batch losses sum to the
full-batch loss), the balance term uses the whole-batch ``f``, and vc is
evaluated on the whole-batch covariance whose other-micro-batch part is a
detached constant: ``f(S_rest + S_c(z_c))``. Its gradient with respect to
the micro-batch's own z is exactly the full-batch gradient, and its value is
counted once (``f - sg(f) + sg(f) / N``). Summing the micro-batch gradients
therefore gives the full-batch gradient up to float rounding (the order of
the additions differs), for every rule:

* A and D (``bp_accumulate``): the S1.1 loss and its backward; D's plastic
  update is inside the forward and per row, so its online update order and
  the gradient through F are unchanged. One GradScaler scale for all
  micro-batches; unscale, clip and step once.
* C (``ff_micro_step``): ``make_negatives`` on the full batch (same RNG
  draws as with one micro-batch), then the negatives are split with their
  rows; the block losses are the same reductions.
* B (``pc_micro_step``): the inference of every micro-batch runs in lock
  step. Each inference iteration first collects the vc and balance
  statistics of all micro-batches at the current node values, then takes
  every micro-batch's node gradient against them (so the batch coupling of
  vc and bal acts exactly as in the full batch), with the stream normaliser
  ``n_s`` and the head denominators of the whole batch. The backtracking
  step control decides per position on that position's energy (node and
  head terms only; vc and bal are batch statistics and never were part of
  it), which no other row enters, so every accept or reject is the same
  decision as with one micro-batch. The weight gradient is taken the same
  way at the final nodes.

Only float rounding differs (summation order, and the micro-batch's matmul
shapes); a backtracking decision that sits exactly on its threshold could in
principle flip by rounding.

**Diagnostics.** The per-level diagnostics of a log step (PREREG.md 3.5:
next-latent MSE, ``y_std_min``, moment rate, router entropy, column usage;
for C also the FF terms and statistics) are non-linear in the batch (a
minimum over dimensions of a standard deviation across rows, the maximum of
a fraction), so a mean over micro-batches is not the full-batch value. They
are therefore computed by **one gradient-free forward pass of the whole
batch** with the step's carried state and the parameters before the update,
exactly the values of one micro-batch (``full_batch_diagnostics``). That
pass stores no activations for a backward pass, and the timing probe's
steps include it. Only if that pass itself runs out of CUDA memory does the
step fall back to the mean over micro-batches, and then it says so in the
log (``"k2/diagnostics_micro_mean": 1.0``; such values are not comparable
with a full-batch value).
"""

from __future__ import annotations

import contextlib
import functools
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Sequence

from ..model import losses as Lo
from . import local_rules as LR

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    import torch

    from ..model.core import CoreState

#: Allowed numbers of micro-batches (PREREG.md section 10, K2).
MICRO_BATCHES = (1, 2, 4, 8)

#: Rules that support micro-batching (all four arms).
MICRO_RULES = ("bp", "hybrid", "pc", "ff")


def check_micro_batches(n: Any) -> int:
    """``n`` as an int in ``MICRO_BATCHES``; raises ValueError."""
    if isinstance(n, bool) or not isinstance(n, int):
        if isinstance(n, float) and n.is_integer():
            n = int(n)
        else:
            raise ValueError(f"micro_batches must be one of {MICRO_BATCHES}, got {n!r}")
    if n not in MICRO_BATCHES:
        raise ValueError(f"micro_batches must be one of {MICRO_BATCHES} (PREREG.md section 10, K2), got {n}")
    return int(n)


def check_divisible(tcfg: Any, n: int, dropout: float = 0.0) -> None:
    """Every enabled stream's batch splits into ``n`` equal micro-batches and
    the model has no dropout (needed for exactness); raises ValueError."""
    n = check_micro_batches(n)
    if n == 1:
        return
    if float(dropout) != 0.0:
        raise ValueError(f"micro-batching needs dropout 0 (row-wise forward), got {dropout}")
    for name in ("text_batch", "phys_batch", "align_batch"):
        b = int(getattr(tcfg, name))
        if b > 0 and b % n:
            raise ValueError(f"{name} {b} does not split into {n} equal micro-batches (K2 keeps the examples per "
                             f"step; the s1 batches of 32 rows split into 2, 4 or 8)")


# --------------------------------------------------------------------------- splitting by rows

def _leading_rows(d: Any) -> int | None:
    import torch

    if isinstance(d, torch.Tensor):
        return int(d.shape[0]) if d.dim() >= 1 else None
    if isinstance(d, Mapping):
        for v in d.values():
            r = _leading_rows(v)
            if r is not None:
                return r
    if isinstance(d, list):
        return len(d)
    return None


def chunk_rows(batch: Mapping[str, Any], n: int) -> list[dict[str, Any]]:
    """Split a mixed batch (or a negatives dict) into ``n`` micro-batches of
    consecutive rows, every stream into ``n`` equal parts (rows ``c B/n`` to
    ``(c + 1) B/n - 1`` of each stream in micro-batch c)."""
    from .data import split_batch_rows

    out: list[dict[str, Any]] = [{} for _ in range(n)]
    for stream, d in batch.items():
        B = _leading_rows(d)
        if B is None or B % n:
            raise ValueError(f"stream {stream!r} has {B} rows, which do not split into {n} equal micro-batches")
        k = B // n
        for c in range(n):
            out[c][stream] = split_batch_rows(d, range(c * k, (c + 1) * k))
    return out


def split_state(state: Mapping[str, "CoreState"] | None, n: int) -> list[dict[str, "CoreState"] | None]:
    """The carried state of each micro-batch (rows split like ``chunk_rows``)."""
    if not state:
        return [None] * n
    out: list[dict[str, Any]] = [{} for _ in range(n)]
    for stream, st in state.items():
        B = st.batch_size
        if B % n:
            raise ValueError(f"carried state of {stream!r} has {B} rows, not divisible by {n}")
        k = B // n
        for c in range(n):
            out[c][stream] = st._map(lambda t, c=c: t[c * k:(c + 1) * k])
    return out


def cat_states(parts: Sequence[Mapping[str, "CoreState"]]) -> dict[str, "CoreState"]:
    """Inverse of ``split_state`` (tensors detached)."""
    import torch

    from ..model.core import CoreState

    out: dict[str, Any] = {}
    for stream in parts[0]:
        sts = [p[stream] for p in parts]
        out[stream] = CoreState(h=[torch.cat([s.h[l].detach() for s in sts]) for l in range(len(sts[0].h))],
                                F=[torch.cat([s.F[l].detach() for s in sts]) for l in range(len(sts[0].F))],
                                steps=torch.cat([s.steps for s in sts]))
    return out


def cat_moments(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per stream, the micro-batches' moment tensors concatenated by rows.
    An align micro-batch without a fact row has no extra fact step; its
    moments are padded with False there (an invalid step, never counted)."""
    import torch

    out = {}
    for k in parts[0]:
        ts = [p[k] for p in parts]
        T = max(int(t.shape[1]) for t in ts)
        ts = [t if t.shape[1] == T else torch.cat([t, t.new_zeros((t.shape[0], T - t.shape[1], *t.shape[2:]))], 1)
              for t in ts]
        out[k] = torch.cat(ts)
    return out


#: Diagnostics key that marks a log step whose diagnostics fell back to the mean over micro-batches.
DIAG_MICRO_MEAN = "k2/diagnostics_micro_mean"


def _is_out_of_memory(exc: BaseException) -> bool:
    import torch

    oom = getattr(torch.cuda, "OutOfMemoryError", None)
    return (oom is not None and isinstance(exc, oom)) or (isinstance(exc, RuntimeError)
                                                          and "out of memory" in str(exc).lower())


def full_batch_diagnostics(full: Callable[[], Any], per_chunk: Callable[[], Sequence[Any]],
                           combine: Callable[[Sequence[Any]], Any]) -> tuple[Any, bool]:
    """The diagnostics of a micro-batched log step (module docstring):
    ``full()`` (one gradient-free forward of the whole batch, the values of
    one micro-batch). Only when it raises CUDA out-of-memory:
    ``combine(per_chunk())`` (the mean over micro-batches). Returns (value,
    fell_back)."""
    import gc

    import torch

    try:
        return full(), False
    except Exception as exc:  # noqa: BLE001 - only out-of-memory falls back; anything else propagates
        if not _is_out_of_memory(exc):
            raise
    # outside the except block, so the traceback no longer holds the pass's tensors
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    return combine(per_chunk()), True


def mean_floats(parts: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    """Mean over the micro-batches of every float key (descriptive diagnostics)."""
    keys: dict[str, list[float]] = {}
    for p in parts:
        for k, v in p.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                keys.setdefault(k, []).append(float(v))
    return {k: sum(v) / len(v) for k, v in keys.items()}


# --------------------------------------------------------------------------- whole-batch reductions

class SplitMismatch(RuntimeError):
    """The micro-batches made different sequences of loss calls (a bug, never expected)."""


class BatchSplit:
    """Whole-batch reductions of the loss terms across ``n`` micro-batches
    (module docstring). Use ``chunk("collect")`` around the gradient-free
    pass of every micro-batch (in order), then ``chunk("apply")`` around the
    pass with gradient of each micro-batch. Calls are matched by their order
    inside one micro-batch's pass."""

    def __init__(self, n_chunks: int):
        self.n = int(n_chunks)
        self.stats: list[dict[str, Any]] = []
        self.collected = 0
        self.mode: str | None = None
        self.i = 0

    @contextlib.contextmanager
    def chunk(self, mode: str) -> Iterator["BatchSplit"]:
        if mode not in ("collect", "apply"):
            raise ValueError(mode)
        if Lo._SPLIT is not None:
            raise RuntimeError("nested micro-batch reductions")
        if mode == "apply" and self.collected != self.n:
            raise SplitMismatch(f"apply before every micro-batch was collected ({self.collected}/{self.n})")
        self.mode, self.i = mode, 0
        Lo._SPLIT = self
        try:
            yield self
        finally:
            Lo._SPLIT = None
        if self.i != len(self.stats):
            raise SplitMismatch(f"micro-batch made {self.i} loss calls, expected {len(self.stats)}")
        if mode == "collect":
            self.collected += 1

    def _slot(self, kind: str) -> dict[str, Any]:
        k = self.i
        self.i += 1
        if self.mode == "collect" and self.collected == 0:
            self.stats.append({"kind": kind})
        if k >= len(self.stats) or self.stats[k]["kind"] != kind:
            raise SplitMismatch(f"loss call {k} is {kind!r}, expected "
                                f"{self.stats[k]['kind'] if k < len(self.stats) else 'none'}")
        return self.stats[k]

    @staticmethod
    def _zero(like: "torch.Tensor") -> "torch.Tensor":
        import torch

        return torch.zeros((), device=like.device)

    # -- the reductions (same signatures as in ucm.model.losses)
    def masked_mean(self, x: "torch.Tensor", valid: "torch.Tensor | None") -> "torch.Tensor":
        st = self._slot("mean")
        if valid is None:
            den, w = float(x.numel()), None
        else:
            v = valid.to(x.device).bool()
            w = v.to(x.dtype).reshape(*v.shape, *([1] * (x.dim() - v.dim())))
            den = float(v.sum()) * (math.prod(x.shape[2:]) if x.dim() > 2 else 1)
        if self.mode == "collect":
            st["den"] = st.get("den", 0.0) + den
            return self._zero(x)
        D = st["den"]
        if D == 0.0:
            return Lo._zero(x)
        num = x.sum() if w is None else (x * w).sum()
        return num / D

    def phys_obs_mse(self, pred: "torch.Tensor", true: "torch.Tensor", mask: "torch.Tensor",
                     scale: tuple, valid: "torch.Tensor | None") -> "torch.Tensor":
        import torch

        st = self._slot("phys")
        B, T, N = pred.shape[:3]
        w = mask.to(pred.device).bool()[:, None, :].expand(B, T, N)
        if valid is not None:
            w = w & valid.to(pred.device).bool()[:, :, None]
        wf = w.float()
        if self.mode == "collect":
            st["den"] = st.get("den", 0.0) + float(wf.sum())
            return self._zero(pred)
        D = st["den"]
        if D == 0.0:
            return Lo._zero(pred)
        with Lo._no_autocast(pred):
            s = torch.as_tensor(scale, dtype=torch.float32, device=pred.device)
            se = (((pred.float() - true.float()) / s) ** 2).mean(dim=-1)
            return (se * wf).sum() / D

    def binding_cosine(self, pred: Mapping[str, "torch.Tensor"], target: Mapping[str, "torch.Tensor"],
                       weight: Mapping[str, "torch.Tensor"] | None) -> "torch.Tensor":
        import torch

        st = self._slot("bind")
        weight = weight or {}
        slots = [s for s in pred if s in target]
        if not slots:
            raise ValueError("binding_cosine: no slot present in both pred and target")
        if self.mode == "collect":
            ws = st.setdefault("w", {})
            for s in slots:
                w = weight.get(s)
                ws[s] = ws.get(s, 0.0) + (float(pred[s].shape[0]) if w is None else float(w.float().sum()))
            return self._zero(pred[slots[0]])
        terms = []
        for s in slots:
            p = pred[s]
            W = st["w"][s]
            if W == 0.0:
                continue
            with Lo._no_autocast(p):
                cos = torch.nn.functional.cosine_similarity(p.float(), target[s].to(p.device).float(), dim=-1,
                                                            eps=1e-8)
                w = weight.get(s)
                w = torch.ones_like(cos) if w is None else w.to(p.device).float()
                terms.append(((1.0 - cos) * w).sum() / W)
        if not terms:
            return Lo._zero(pred[slots[-1]])
        return torch.stack(terms).mean()

    def router_balance(self, probs: "torch.Tensor", gates: "torch.Tensor",
                       valid: "torch.Tensor | None") -> "torch.Tensor":
        import torch

        st = self._slot("bal")
        with Lo._no_autocast(probs):
            M = probs.shape[-1]
            p = probs.float().reshape(-1, M)
            sel = (gates > 0).float().reshape(-1, M)
            if valid is not None:
                v = valid.to(probs.device).bool().reshape(-1)
                p, sel = p[v], sel[v]
            if self.mode == "collect":
                st["sel"] = st.get("sel", 0) + sel.sum(dim=0).double()
                st["n"] = st.get("n", 0) + int(p.shape[0])
                return self._zero(probs)
            n, S = st["n"], st["sel"]
            if n == 0 or float(S.sum()) == 0.0:
                return Lo._zero(probs)
            f = (S / S.sum()).float()
            return M * (f * (p.sum(dim=0) / n)).sum()

    def vc_loss(self, z: "torch.Tensor", gamma: float, cov_weight: float, eps: float) -> "torch.Tensor":
        import torch

        st = self._slot("vc")
        n_c, d = z.shape
        if self.mode == "collect":
            zd = z.detach().double()
            st["n"] = st.get("n", 0) + int(n_c)
            st["s1"] = st.get("s1", 0) + zd.sum(dim=0)
            st["s2"] = st.get("s2", 0) + zd.T @ zd
            return self._zero(z)
        n = st["n"]
        if n < 2:
            return Lo._zero(z)
        if "m0" not in st:
            m0 = st["s1"] / n
            st["m0"] = m0
            st["c1"] = st["s1"] - n * m0                                  # ~0: sums centred on the batch mean
            st["c2"] = st["s2"] - n * torch.outer(m0, m0)
        with Lo._no_autocast(z):
            zc = z.float() - st["m0"].float()
            zd = z.detach().double() - st["m0"]
            rest1 = (st["c1"] - zd.sum(dim=0)).float()                     # the other micro-batches (constants)
            rest2 = (st["c2"] - zd.T @ zd).float()
            S1 = rest1 + zc.sum(dim=0)
            S2 = rest2 + zc.T @ zc
            mu = S1 / n
            cov = (S2 - n * torch.outer(mu, mu)) / (n - 1)
            var = torch.diagonal(cov).clamp_min(0.0)
            std_term = torch.relu(gamma - torch.sqrt(var + eps)).mean()
            off = cov - torch.diag(torch.diagonal(cov))
            f = std_term + cov_weight * (off ** 2).sum() / d
            return f - f.detach() + f.detach() / self.n


# --------------------------------------------------------------------------- arms A and D (backprop)

@dataclass
class MicroOut:
    """Summed result of one micro-batched step: loss (detached float32
    tensor, the full-batch loss), losses (detached tensors), diagnostics
    (of the whole batch: ``full_batch_diagnostics``), state (detached, rows concatenated),
    moments, extra (rule record)."""

    loss: Any
    losses: dict[str, Any]
    diagnostics: dict[str, float]
    state: dict[str, Any]
    moments: dict[str, Any]
    extra: dict[str, Any] = field(default_factory=dict)


def _autocast(device: Any, amp_on: bool) -> Any:
    from .train_bp import _autocast as ac

    return ac(device, amp_on)


def _sum_into(acc: dict[str, Any], parts: Mapping[str, Any]) -> None:
    for k, v in parts.items():
        v = v.detach() if hasattr(v, "detach") else v
        acc[k] = v if k not in acc else acc[k] + v


def bp_accumulate(model: Any, batch: Mapping[str, Any], carry: Mapping[str, Any] | None, bank: Any, device: Any,
                  amp_on: bool, scaler: Any, n: int, with_diagnostics: bool) -> MicroOut:
    """The backprop update of arms A and D over ``n`` micro-batches (module
    docstring): leaves the full-batch gradient in ``param.grad`` (scaled by
    ``scaler`` when given). A non-finite micro-batch loss stops the
    backward passes; the returned loss is then non-finite."""
    import torch

    chunks, carries = chunk_rows(batch, n), split_state(carry, n)
    split = BatchSplit(n)
    with torch.no_grad():
        for ch, cr in zip(chunks, carries):
            with split.chunk("collect"), _autocast(device, amp_on):
                model(ch, state=cr, memory=bank, with_diagnostics=False)
    total = None
    losses: dict[str, Any] = {}
    states, moments = [], []
    finite = True
    for ch, cr in zip(chunks, carries):
        with split.chunk("apply"), _autocast(device, amp_on):
            res = model(ch, state=cr, memory=bank, with_diagnostics=False)
        loss = res.loss
        if finite and bool(torch.isfinite(loss.detach())):
            if scaler is not None:
                scaler.scale(loss).backward()
            else:
                loss.backward()
        else:
            finite = False
        total = loss.detach() if total is None else total + loss.detach()
        _sum_into(losses, res.losses)
        states.append({k: v.detach() for k, v in res.state.items()})
        moments.append(res.moments)
        del res, loss
    diag: dict[str, float] = {}
    if with_diagnostics:
        def full() -> dict[str, float]:
            with torch.no_grad(), _autocast(device, amp_on):
                return dict(model(batch, state=carry, memory=bank, with_diagnostics=True).diagnostics)

        def per_chunk() -> list[dict[str, float]]:
            parts = []
            with torch.no_grad():
                for ch, cr in zip(chunks, carries):
                    with _autocast(device, amp_on):
                        parts.append(dict(model(ch, state=cr, memory=bank, with_diagnostics=True).diagnostics))
            return parts

        diag, fell_back = full_batch_diagnostics(full, per_chunk, mean_floats)
        if fell_back:
            diag[DIAG_MICRO_MEAN] = 1.0
    return MicroOut(loss=total, losses=losses, diagnostics=diag, state=cat_states(states) if states[0] else {},
                    moments=cat_moments(moments))


def bp_micro_step(ctx: LR.StepContext, batch: dict[str, Any], carry: dict[str, Any] | None,
                  with_diagnostics: bool, n: int = 2) -> LR.StepResult:
    """``train_hybrid.bp_step`` over ``n`` micro-batches (arms A and D)."""
    out = bp_accumulate(ctx.model, batch, carry, ctx.bank, ctx.device, ctx.amp_on, ctx.scaler, n, with_diagnostics)
    return LR.StepResult(loss=out.loss, losses={k: float(v) for k, v in out.losses.items()},
                         diagnostics=out.diagnostics, state=out.state, moments=out.moments)


# --------------------------------------------------------------------------- arm C (Forward-Forward)

def ff_micro_step(ctx: LR.StepContext, batch: dict[str, Any], carry: dict[str, Any] | None,
                  with_diagnostics: bool, n: int = 2) -> LR.StepResult:
    """``train_ff.ff_step`` over ``n`` micro-batches: the negatives of the
    full batch (``make_negatives`` with the step's own RNG, before
    splitting), split with their rows; whole-batch reductions (``BatchSplit``)."""
    import torch

    from . import train_ff as FF

    fcfg = FF.FFConfig.from_dict(dict(ctx.rule_config))
    model = ctx.model
    negs = FF.make_negatives(batch, fcfg, int(ctx.tcfg.seed), int(ctx.step), patch_bytes=model.cfg.patch_bytes)
    chunks, nchunks, carries = chunk_rows(batch, n), chunk_rows(negs, n), split_state(carry, n)
    split = BatchSplit(n)
    with torch.no_grad():
        for ch, ng, cr in zip(chunks, nchunks, carries):
            with split.chunk("collect"), _autocast(ctx.device, ctx.amp_on):
                FF.ff_forward(model, ch, ng, fcfg, state=cr, memory=ctx.bank, with_diagnostics=False)
    total = None
    losses: dict[str, Any] = {}
    blocks: dict[str, Any] = {}
    states, moments = [], []
    finite = True
    for ch, ng, cr in zip(chunks, nchunks, carries):
        with split.chunk("apply"), _autocast(ctx.device, ctx.amp_on):
            res = FF.ff_forward(model, ch, ng, fcfg, state=cr, memory=ctx.bank, with_diagnostics=False)
        loss = res.loss
        if finite and bool(torch.isfinite(loss.detach())):
            if ctx.scaler is not None:
                ctx.scaler.scale(loss).backward()
            else:
                loss.backward()
        else:
            finite = False
        total = loss.detach() if total is None else total + loss.detach()
        _sum_into(losses, res.losses)
        _sum_into(blocks, res.block_losses)
        states.append(res.state)
        moments.append(res.moments)
        del res, loss
    diag: dict[str, float] = {}
    extra: dict[str, Any] = {}
    if with_diagnostics:
        def full() -> tuple[dict[str, float], dict[str, float]]:
            with torch.no_grad(), _autocast(ctx.device, ctx.amp_on):
                r = FF.ff_forward(model, batch, negs, fcfg, state=carry, memory=ctx.bank, with_diagnostics=True)
            return dict(r.diagnostics), dict(r.ff)

        def per_chunk() -> list[tuple[dict[str, float], dict[str, float]]]:
            out = []
            with torch.no_grad():
                for ch, ng, cr in zip(chunks, nchunks, carries):
                    with _autocast(ctx.device, ctx.amp_on):
                        r = FF.ff_forward(model, ch, ng, fcfg, state=cr, memory=ctx.bank, with_diagnostics=True)
                    out.append((dict(r.diagnostics), dict(r.ff)))
            return out

        def combine(parts: Sequence[tuple[dict, dict]]) -> tuple[dict[str, float], dict[str, float]]:
            return mean_floats([d for d, _ in parts]), mean_floats([f for _, f in parts])

        (diag, ffm), fell_back = full_batch_diagnostics(full, per_chunk, combine)
        if fell_back:
            diag[DIAG_MICRO_MEAN] = 1.0
        extra = {"terms": {k: v for k, v in ffm.items() if k.startswith("ff/")},
                 "blocks": {k: float(v) for k, v in blocks.items()},
                 "stats": {k: v for k, v in ffm.items() if not k.startswith("ff/")}}
    return LR.StepResult(loss=total, losses={k: float(v) for k, v in losses.items()}, diagnostics=diag,
                         state=cat_states(states) if states[0] else {}, moments=cat_moments(moments), extra=extra)


# --------------------------------------------------------------------------- arm B (predictive coding)

def set_global_pc_norms(parts: Sequence[Mapping[str, Any]]) -> None:
    """Give every micro-batch's ``PCStream`` the whole-batch normaliser
    ``n_s`` (text B*T, physics the valid steps, align B) and the whole-batch
    head denominators used by the per-position energies (in place)."""
    for name in parts[0]:
        sts = [p[name] for p in parts]
        if name == "phys":
            norm = float(max(1, sum(int(s.valid.sum()) for s in sts)))
            glob = {"phys_w": sum(float((s.data["mask"][:, None, :] & s.valid[:, :, None]).sum()) for s in sts),
                    "valid": sum(float(s.valid.float().sum()) for s in sts)}
        else:
            norm = float(sum(s.norm for s in sts))
            glob = {}
            if name == "align":
                glob = {"rows": float(sum(int(s.valid.shape[0]) for s in sts)),
                        "bind_w": {"o": sum(float(s.data["o_mask"].sum()) for s in sts)}
                        if sts[0].data.get("o_mask") is not None else {}}
        for s in sts:
            s.norm = norm
            s.glob = glob


def _copy_terms(terms: Sequence[Any]) -> list[Any]:
    from .train_pc import EnergyTerm

    return [EnergyTerm(t.owner, t.stream, t.kind, t.key, t.value.detach(), t.weight, t.level) for t in terms]


def pc_infer_micro(model: Any, parts: Sequence[Mapping[str, Any]], iters: int, state_lr: float,
                   step_control: str = "backtrack") -> tuple[list[dict], list[float], list[list] | None, dict]:
    """``train_pc.infer_nodes`` for micro-batches in lock step (module
    docstring). Returns (final nodes per micro-batch, energy trace of the
    whole batch, first terms per micro-batch or None, info)."""
    import torch

    from . import train_pc as TP

    if step_control not in TP.STEP_CONTROLS:
        raise ValueError(f"step_control must be one of {TP.STEP_CONTROLS}")
    control = step_control == "backtrack"
    n = len(parts)
    leaves = [{s: {k: v.detach().clone().requires_grad_(True) for k, v in st.nodes.items()} for s, st in p.items()}
              for p in parts]
    flats = [[(s, k, v) for s, d in lv.items() for k, v in d.items()] for lv in leaves]
    gams = [{s: torch.full(st.valid.shape, float(state_lr), dtype=torch.float32, device=st.valid.device)
             for s, st in p.items()} for p in parts]
    trace: list[float] = []
    first: list[list] | None = None
    rejected = 0
    for i in range(int(iters)):
        split = BatchSplit(n)
        with torch.no_grad():
            for c in range(n):
                with split.chunk("collect"):
                    TP.energy_terms(model, parts[c], leaves[c], include_latent=False)
        e_sum = 0.0
        firsts = []
        for c in range(n):
            pos_e: dict[str, Any] | None = {} if control else None
            with split.chunk("apply"):
                terms = TP.energy_terms(model, parts[c], leaves[c], include_latent=False, pos_energy=pos_e)
            E = TP.total_energy(terms)
            if i == 0:
                firsts.append(_copy_terms(terms))
            e_sum += float(E.detach())
            grads = torch.autograd.grad(E, [v for _s, _k, v in flats[c]], allow_unused=True)
            del terms, E
            with torch.no_grad():
                old = {s: {k: v.detach().clone() for k, v in d.items()} for s, d in leaves[c].items()} if control \
                    else None
                for (s, _k, v), g in zip(flats[c], grads):
                    if g is not None:
                        v.sub_(g * (gams[c][s] * parts[c][s].norm)[..., None])
                if control:
                    # per-position energies: node and head terms of that position only (no batch statistic)
                    new_e: dict[str, Any] = {}
                    TP.energy_terms(model, parts[c], leaves[c], include_latent=False, pos_energy=new_e)
                    for s in parts[c]:
                        rose = new_e[s] > pos_e[s] + 1e-6 * (1.0 + pos_e[s].abs())
                        if bool(rose.any()):
                            rejected += int(rose.sum())
                            gams[c][s] = torch.where(rose, gams[c][s] * 0.5, gams[c][s])
                            for k, v in leaves[c][s].items():
                                v.copy_(torch.where(rose[..., None], old[s][k], v))
        trace.append(e_sum)
        if i == 0:
            first = firsts
    nodes = [{s: {k: v.detach() for k, v in d.items()} for s, d in lv.items()} for lv in leaves]
    with torch.no_grad():
        gm = torch.cat([gams[c][s][st.valid] for c in range(n) for s, st in parts[c].items()])
    info = {"rejected": rejected, "gamma_mean": float(gm.mean()) if gm.numel() else float(state_lr)}
    return nodes, trace, first, info


def pc_gradients_micro(model: Any, parts: Sequence[Mapping[str, Any]], pcfg: Any) -> dict[str, Any]:
    """``train_pc.pc_gradients`` over micro-batches: lock-step inference,
    then the local weight gradients of every micro-batch against the
    whole-batch statistics at the final nodes. Returns {"energy",
    "weight_energy", "losses", "loss", "stats"}."""
    import torch

    from . import train_pc as TP

    cfg = model.cfg
    n = len(parts)
    nodes, trace, first, info = pc_infer_micro(model, parts, pcfg.inference_iters, pcfg.state_lr,
                                               pcfg.step_control)
    split = BatchSplit(n)
    with torch.no_grad():
        for c in range(n):
            with split.chunk("collect"):
                TP.energy_terms(model, parts[c], nodes[c], include_latent=True)
    weight_e, inf_e = 0.0, 0.0
    node_energy: dict[str, float] = {}
    bases = []
    for c in range(n):
        with split.chunk("apply"):
            terms = TP.energy_terms(model, parts[c], nodes[c], include_latent=True)
        E = TP.total_energy(terms)
        weight_e += float(E.detach())
        inf_e += sum(float(t.energy.detach()) for t in terms if t.kind != "latent")
        for t in terms:
            if t.kind == "node":
                node_energy[t.key] = node_energy.get(t.key, 0.0) + float(t.value.detach())
        if first is None:
            bases.append(_copy_terms([t for t in terms if t.kind != "latent"]))
        E.backward()
        del terms, E
    trace.append(inf_e)
    lsplit = BatchSplit(n)
    with torch.no_grad():
        for c in range(n):
            with lsplit.chunk("collect"):
                TP._forward_latent(parts[c])
        lat = []
        for c in range(n):
            with lsplit.chunk("apply"):
                lat.append(TP._forward_latent(parts[c]))
    base = first if first is not None else bases
    losses: dict[str, Any] = {}
    for c in range(n):
        _sum_into(losses, TP.s11_losses(base[c], cfg.n_levels, latent=lat[c]))
    loss = Lo.total_loss(losses, cfg)
    stats: dict[str, Any] = {"rejected_steps": info["rejected"], "gamma_mean": info["gamma_mean"],
                             "node_energy": dict(sorted(node_energy.items()))}
    with torch.no_grad():
        sq: dict[str, dict[str, list[float]]] = {}
        for c in range(n):
            for s, st in parts[c].items():
                for k, v0 in st.nodes.items():
                    d = (nodes[c][s][k] - v0)[st.valid]
                    acc = sq.setdefault(k, {}).setdefault(s, [0.0, 0])
                    acc[0] += float(d.double().pow(2).sum())
                    acc[1] += int(d.numel())
        stats["node_shift_rms"] = {k: math.sqrt(sum((a / m if m else 0.0) for a, m in by_s.values()) / len(by_s))
                                   for k, by_s in sorted(sq.items())}
    return {"energy": trace, "weight_energy": weight_e, "losses": losses, "loss": loss, "stats": stats}


def pc_micro_step(ctx: LR.StepContext, batch: dict[str, Any], carry: dict[str, Any] | None,
                  with_diagnostics: bool, n: int = 2, memory_candidates: bool = True,
                  monitor: bool | None = None) -> LR.StepResult:
    """``train_pc.pc_train_step`` over ``n`` micro-batches (module docstring).
    Memory candidates (PREREG.md Amendment 5): each micro-batch's
    ``pc_forward`` computes the candidates of its own rows (a query
    position's candidates depend on that position only, so together they
    are the whole batch's); the drift monitor (log steps) checks every
    candidate read of every micro-batch, and its counts are summed. That
    includes the "collect" passes, which repeat the query of the read that
    follows them, so a micro-batch has ``3 n_inf + 2`` monitored reads per
    memory stream (single batch: ``2 n_inf + 1``) and the fractions are not
    directly comparable to a single batch's; the joined per-read list holds
    each micro-batch's reads in its call order, one micro-batch after the
    other (PREREG.md A5.5)."""
    import torch

    from . import train_pc as TP
    from .train_bp import _autocast as ac

    model = ctx.model
    pcfg = TP.PCConfig.from_dict(ctx.rule_config)
    chunks, carries = chunk_rows(batch, n), split_state(carry, n)
    parts = [TP.pc_forward(model, ch, cr, ctx.bank, ctx.amp_on, memory_candidates=memory_candidates)
             for ch, cr in zip(chunks, carries)]
    set_global_pc_norms(parts)
    mons = [TP.monitor_streams(p) for p in parts] if (with_diagnostics if monitor is None else monitor) else []
    for p in parts:
        for st in p.values():
            for k, v in st.nodes.items():
                if not bool(torch.isfinite(v).all()):
                    raise FloatingPointError(f"non-finite forward value in node {st.name}/{k}")
    res = pc_gradients_micro(model, parts, pcfg)
    if not all(math.isfinite(e) for e in res["energy"]) or not math.isfinite(res["weight_energy"]):
        raise FloatingPointError(f"non-finite PC energy (trace {res['energy']})")
    diag: dict[str, float] = {}
    if with_diagnostics:
        def full() -> dict[str, float]:
            with torch.no_grad(), ac(ctx.device, ctx.amp_on):
                return dict(model(batch, state=carry, memory=ctx.bank, with_diagnostics=True).diagnostics)

        def per_chunk() -> list[dict[str, float]]:
            dparts = []
            with torch.no_grad():
                for ch, cr in zip(chunks, carries):
                    with ac(ctx.device, ctx.amp_on):
                        dparts.append(dict(model(ch, state=cr, memory=ctx.bank, with_diagnostics=True).diagnostics))
            return dparts

        diag, fell_back = full_batch_diagnostics(full, per_chunk, mean_floats)
        if fell_back:
            diag[DIAG_MICRO_MEAN] = 1.0
    states = [{k: st.out.state for k, st in p.items() if k in ("text", "phys")} for p in parts]
    moments = cat_moments([{k: st.out.moments.detach() for k, st in p.items()} for p in parts])
    extra = {"energy": res["energy"], "energy_init": res["energy"][0], "energy_final": res["energy"][-1],
             "weight_energy": res["weight_energy"], **res["stats"], **pcfg.to_dict()}
    if any(mons):
        joined: dict[str, Any] = {}
        for mp in mons:
            for name, mon in mp.items():
                joined.setdefault(name, TP.CandidateDriftMonitor()).reads.extend(mon.reads)
        extra["memory_candidates"] = TP.drift_record(joined)
    return LR.StepResult(loss=res["loss"].detach(), losses={k: float(v) for k, v in res["losses"].items()},
                         diagnostics=diag, state=cat_states(states) if states[0] else {}, moments=moments,
                         extra=extra)


# --------------------------------------------------------------------------- step functions

_MICRO_FNS: dict[str, Callable[..., Any]] = {"bp": bp_micro_step, "hybrid": bp_micro_step, "pc": pc_micro_step,
                                             "ff": ff_micro_step}


def micro_step_fn(rule: str, n: int, plain: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """The step function of ``rule`` over ``n`` micro-batches; ``plain`` (the
    rule's own step function) when ``n`` is 1."""
    n = check_micro_batches(n)
    if rule not in _MICRO_FNS:
        raise ValueError(f"no micro-batched step for rule {rule!r}")
    if n == 1:
        if plain is None:
            raise ValueError("micro_step_fn(rule, 1) needs the plain step function")
        return plain
    return functools.partial(_MICRO_FNS[rule], n=n)
