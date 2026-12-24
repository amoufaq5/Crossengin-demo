"""Predictive core: a hierarchy of gated diagonal linear recurrences (owner: MODEL).

Not a transformer. Each of the L levels is a selective state-space style
recurrence ``h_t = a_t * h_{t-1} + b_t * x~_t`` whose gates ``a_t`` and
``b_t`` are computed from the level's input only, so the whole sequence of a
level is computed with a parallel scan (``linear_scan``) during training and
one step at a time (``PredictiveCore.step``) during inference. Both paths
must agree (tests: ``linear_scan`` vs ``linear_scan_sequential``, and
``PredictiveCore.forward`` vs repeated ``step``, and forward over T vs two
chunks of T/2 with the carried state).

Per-level dataflow at time t (identical in ``forward`` and ``step``;
``l = 0..L-1``; widths: D = d_model, H = M*C, K = hv_dim)::

    u^0_t   = x_t                                          [D]  encoded input
    u^l_t   = concat(y^{l-1}_t, err^{l-1}_t)               [H + D or 2H]   (l >= 1)
    probs   = softmax(W_r u^l_t / router_temperature)      [M]
    g_t     = top-k of probs, renormalised to sum 1; 0 elsewhere      [M]
    active  = g_t > 0                                       [M] bool
    a_t     = gate_a(u^l_t) in (0, 1)        b_t = gate_b(u^l_t) >= 0     [H]
    v_t     = b_t * (W_x u^l_t) * (k * g_t expanded to columns)          [H]
    a_t, v_t = 1, 0 on the columns of inactive columns  (state unchanged)
    h^l_t   = a_t * h^l_{t-1} + v_t                         [H]   (scan over t)
    tgt^l_t = x_t (l = 0) or y^{l-1}_t (l >= 1)             [D or H]
    pred^l_t = TD_l(h^l_{t-1})                              top-down / next-latent
    err^l_t = tgt^l_t - pred^l_t                            prediction error
    s^l_t   = clip(rms(err^l_t) / (rms(tgt^l_t) + 1e-6), 0, surprise_max)  detached surprise
    colerr^l_t[c] = same ratio on column group c of tgt (M equal groups)   [M]
    moment^l_t[c] = colerr^l_t[c] > moment_threshold        "moment signal" events
    p^l_t   = PlasticLayer(h^l_t; F^l_{t-1})                [H]   (0 if cfg.plastic is False)
    F^l_t   = update(F^l_{t-1}, m_t = s^l_t * (1 + moment_gain * any(moment^l_t)))
    r^l_t   = MemoryReader(h^l_t, bank)  at l == cfg.mem_level, else 0     [H]
    y^l_t   = LayerNorm(h^l_t + p^l_t + r^l_t)               [H]   emitted state
    readout_t = LayerNorm(W_read concat_l y^l_t)            [D]

Implementation details inside this contract: u is LayerNorm-ed
(``RecurrentLevel.in_norm``) before the router and the gates;
``b_t = sigmoid(gate_b(u)) * (1 - a_t)`` so h is a leaky average that stays
bounded; inactive columns are copied from their last active state after the
scan, so they are bit-identical in ``forward`` as in ``step``. W_slow starts
at 0, so F stays 0 until W_slow has moved (post = 0 at init).

So level l+1 receives level l's state y^l and level l's prediction error
err^l (the error of level l's top-down prediction of the level below it).
Level l+1 predicts level l's next state (pred^{l+1} targets y^l), and level
0 predicts the next encoded input. Nothing in level l depends on level l's
own past except through the diagonal linear recurrence and F, so every level
is scannable. ``moment_gain`` defaults to 0, which makes the moment events
pure logging; a session may raise it (step mode) to boost plastic learning on
moments (see ``ucm.model.model.SessionState``).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import torch
import torch.utils.checkpoint
from torch import nn

from . import config as _config
from .config import CANDIDATES_FALLBACK_M, ModelConfig, candidate_m_of, candidate_read_mode  # noqa: F401
from .config import plastic_checkpoint_mode, plastic_checkpoint_segment  # noqa: F401  (PREREG.md Amendment 6)
from .heads import NextLatentHead

if TYPE_CHECKING:  # pragma: no cover - import for type checkers only
    from ..memory import AssociativeMemory


# --------------------------------------------------------------------------- helpers

#: Chunk length of ``linear_scan``: Hillis-Steele inside chunks, a short
#: sequential carry across chunks (bounds the activations kept for backward).
SCAN_CHUNK = 64


def _no_autocast(device_type: str):
    """Context manager that disables autocast for ``device_type`` ("cpu"/"cuda")."""
    return torch.autocast(device_type=device_type, enabled=False)


def _hillis_steele(a: torch.Tensor, v: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """Inclusive prefix of the affine maps ``h -> a*h + v`` along dim -2.

    a, v ``[..., c, H]`` -> (A, V) with ``h_t = A_t * h_start + V_t``.
    log2(c) doubling steps, no in-place ops (autograd safe).
    """
    c = a.shape[-2]
    off = 1
    while off < c:
        v = torch.cat([v[..., :off, :], a[..., off:, :] * v[..., :-off, :] + v[..., off:, :]], dim=-2)
        a = torch.cat([a[..., :off, :], a[..., off:, :] * a[..., :-off, :]], dim=-2)
        off *= 2
    return a, v


# --------------------------------------------------------------------------- scan

def _scan_dtype(a: torch.Tensor, v: torch.Tensor) -> torch.dtype:
    """float32, or float64 when an input is float64 (half types are upcast)."""
    return torch.float64 if torch.float64 in (a.dtype, v.dtype) else torch.float32


def linear_scan(a: torch.Tensor, v: torch.Tensor, h0: torch.Tensor | None = None,
                chunk: int = SCAN_CHUNK) -> torch.Tensor:
    """Parallel scan of the diagonal linear recurrence ``h_t = a_t * h_{t-1} + v_t``.

    a, v: ``[B, T, H]`` (a in [0, 1]); h0: ``[B, H]`` or None (zeros).
    Returns all states ``[B, T, H]`` (h_0 .. h_{T-1} of this call; h0 is the
    state before the first step). Computed in float32 with autocast disabled
    (half inputs are upcast, the result is float32; float64 inputs stay
    float64 for gradcheck) using a chunked scan:
    Hillis-Steele doubling inside chunks of ``chunk`` steps (all chunks at
    once), then a sequential carry over the T / chunk chunks. Matches
    ``linear_scan_sequential`` to atol 1e-5 (tested up to T = 1000).
    """
    with _no_autocast(a.device.type):
        dt = _scan_dtype(a, v)
        a = a.to(dt)
        v = v.to(dt)
        B, T, H = a.shape
        h0 = a.new_zeros(B, H) if h0 is None else h0.to(dt)
        if T == 0:
            return a.new_zeros(B, 0, H)
        c = max(1, min(int(chunk), T))
        n_chunks = -(-T // c)
        pad = n_chunks * c - T
        if pad:
            a = torch.cat([a, a.new_ones(B, pad, H)], dim=1)
            v = torch.cat([v, v.new_zeros(B, pad, H)], dim=1)
        A, V = _hillis_steele(a.view(B, n_chunks, c, H), v.view(B, n_chunks, c, H))
        carry = h0
        outs = []
        for i in range(n_chunks):
            hi = A[:, i] * carry[:, None, :] + V[:, i]
            outs.append(hi)
            carry = hi[:, -1]
        return torch.cat(outs, dim=1)[:, :T]


def linear_scan_sequential(a: torch.Tensor, v: torch.Tensor, h0: torch.Tensor | None = None) -> torch.Tensor:
    """Reference sequential loop for ``linear_scan`` (same arguments and result)."""
    with _no_autocast(a.device.type):
        dt = _scan_dtype(a, v)
        a = a.to(dt)
        v = v.to(dt)
        B, T, H = a.shape
        h = a.new_zeros(B, H) if h0 is None else h0.to(dt)
        outs = []
        for t in range(T):
            h = a[:, t] * h + v[:, t]
            outs.append(h)
        return torch.stack(outs, dim=1) if outs else a.new_zeros(B, 0, H)


def _hold_inactive(h: torch.Tensor, h0: torch.Tensor, active: torch.Tensor, width: int) -> torch.Tensor:
    """Make inactive columns bit-identical to their last active state.

    The scan gives inactive steps (a = 1, v = 0) the same value only up to
    float re-association; this gathers, per column, the state at the last
    active step (or ``h0``). h ``[B, T, H]``, h0 ``[B, H]``, active
    ``[B, T, M]`` bool, width C -> ``[B, T, H]``.
    """
    B, T, H = h.shape
    t_idx = torch.arange(T, device=h.device)[None, :, None]
    last = torch.where(active, t_idx, torch.full_like(t_idx, -1)).cummax(dim=1).values   # [B,T,M]
    idx = (last + 1).repeat_interleave(width, dim=-1)                                     # [B,T,H]
    full = torch.cat([h0[:, None, :].to(h.dtype), h], dim=1)                              # [B,T+1,H]
    return torch.gather(full, 1, idx)


# --------------------------------------------------------------------------- state

@dataclass
class CoreState:
    """Carried state of ``PredictiveCore`` for B rows.

    h: L tensors ``[B, H]`` -- recurrent state h^l_{t-1} of every level.
    F: L tensors ``[B, M, C, C]`` -- fast weights of every level's plastic
       layer (empty list when ``cfg.plastic`` is False). Not parameters.
    steps: ``[B]`` long -- steps taken since the row was last reset.
    """

    h: list[torch.Tensor]
    F: list[torch.Tensor] = field(default_factory=list)
    steps: torch.Tensor | None = None

    def __post_init__(self) -> None:
        if self.steps is None and self.h:
            self.steps = torch.zeros(self.h[0].shape[0], dtype=torch.long, device=self.h[0].device)

    @classmethod
    def zeros(cls, cfg: ModelConfig, batch_size: int, device: torch.device | str | None = None,
              dtype: torch.dtype = torch.float32) -> "CoreState":
        """All-zero state (h = 0, F = 0, steps = 0) for ``batch_size`` rows."""
        B, H, M, C = int(batch_size), cfg.hidden_size, cfg.n_columns, cfg.column_width
        h = [torch.zeros(B, H, device=device, dtype=dtype) for _ in range(cfg.n_levels)]
        F = [torch.zeros(B, M, C, C, device=device, dtype=dtype) for _ in range(cfg.n_levels)] if cfg.plastic else []
        return cls(h=h, F=F, steps=torch.zeros(B, dtype=torch.long, device=device))

    @property
    def batch_size(self) -> int:
        """Number of rows B."""
        return int(self.h[0].shape[0])

    def _map(self, fn) -> "CoreState":
        return CoreState(h=[fn(t) for t in self.h], F=[fn(t) for t in self.F],
                         steps=None if self.steps is None else fn(self.steps))

    def detach(self) -> "CoreState":
        """Return a copy whose tensors are detached (truncated BPTT boundary)."""
        return self._map(lambda t: t.detach())

    def clone(self) -> "CoreState":
        """Return a deep copy (tensors cloned, graph kept)."""
        return self._map(lambda t: t.clone())

    def to(self, device: torch.device | str) -> "CoreState":
        """Return a copy on ``device``."""
        return self._map(lambda t: t.to(device))

    def reset_rows(self, reset: torch.Tensor) -> "CoreState":
        """Return a copy where rows with ``reset`` [B] True are zeroed (h, F, steps)."""
        r = reset.to(self.h[0].device).bool()

        def zero(t: torch.Tensor) -> torch.Tensor:
            m = r.reshape(-1, *([1] * (t.dim() - 1)))
            return torch.where(m, torch.zeros_like(t), t)

        return self._map(zero)

    def state_dict(self) -> dict:
        """Tensors as a plain dict (for checkpoints; carried TBPTT state)."""
        return {"h": [t.detach().clone() for t in self.h], "F": [t.detach().clone() for t in self.F],
                "steps": None if self.steps is None else self.steps.detach().clone()}

    @classmethod
    def from_state_dict(cls, d: dict) -> "CoreState":
        """Inverse of ``state_dict``."""
        return cls(h=[t.clone() for t in d["h"]], F=[t.clone() for t in d.get("F", [])],
                   steps=None if d.get("steps") is None else d["steps"].clone())


@dataclass
class CoreOutput:
    """Result of ``PredictiveCore.forward`` over T steps (all tensors keep the graph).

    y:            L x ``[B, T, H]``   emitted state per level
    readout:      ``[B, T, D]``        input of every head
    pred:         L x ``[B, T, Dl]``  pred^l_t made from h^l_{t-1} (Dl = D for l=0, else H)
    target:       L x ``[B, T, Dl]``  tgt^l_t (NOT detached; losses detach)
    err:          L x ``[B, T, Dl]``  tgt - pred
    surprise:     ``[B, T, L]``        detached normalised surprise s^l_t
    col_err:      ``[B, T, L, M]``     detached per-column normalised error
    moments:      ``[B, T, L, M]``     bool moment events
    gates:        L x ``[B, T, M]``   renormalised top-k router weights (0 = inactive)
    router_probs: L x ``[B, T, M]``   full softmax router probabilities
    mem_ids:      ``[B, T, k]`` long   memory-bank row ids read (-1 = none)
    mem_weights:  ``[B, T, k]``        softmax read weights (0 when none)
    mem_top_sim:  ``[B, T]``           best cosine similarity of the read (0 when none)
    plastic_norm: ``[B, T, L]``        mean over columns of ||F||_F after the update
    state:        final ``CoreState`` (not detached)
    """

    y: list[torch.Tensor]
    readout: torch.Tensor
    pred: list[torch.Tensor]
    target: list[torch.Tensor]
    err: list[torch.Tensor]
    surprise: torch.Tensor
    col_err: torch.Tensor
    moments: torch.Tensor
    gates: list[torch.Tensor]
    router_probs: list[torch.Tensor]
    mem_ids: torch.Tensor
    mem_weights: torch.Tensor
    mem_top_sim: torch.Tensor
    plastic_norm: torch.Tensor
    state: CoreState


@dataclass
class StepOutput:
    """Result of one ``PredictiveCore.step``: the fields of ``CoreOutput``
    without the T axis (``y`` L x ``[B, H]``, ``readout`` ``[B, D]``,
    ``moments`` ``[B, L, M]`` ...), plus ``next_pred`` L x ``[B, Dl]``:
    the predictions for the NEXT step made from the new state."""

    y: list[torch.Tensor]
    readout: torch.Tensor
    pred: list[torch.Tensor]
    target: list[torch.Tensor]
    err: list[torch.Tensor]
    next_pred: list[torch.Tensor]
    surprise: torch.Tensor
    col_err: torch.Tensor
    moments: torch.Tensor
    gates: list[torch.Tensor]
    router_probs: list[torch.Tensor]
    mem_ids: torch.Tensor
    mem_weights: torch.Tensor
    mem_top_sim: torch.Tensor
    plastic_norm: torch.Tensor


# --------------------------------------------------------------------------- router

class ColumnRouter(nn.Module):
    """Picks the top-k of M columns per step from the level input (context).

    ``probs = softmax(W_r u / router_temperature)``; the k largest are kept and
    renormalised to sum 1 (ties broken by lower column index), the rest are 0.
    Gradient reaches W_r through the kept weights (they scale the column
    drive) and through ``losses.router_balance``.
    """

    def __init__(self, cfg: ModelConfig, in_dim: int):
        """Build W_r (in_dim -> M)."""
        super().__init__()
        self.k = int(cfg.top_k_columns)
        self.temperature = float(cfg.router_temperature)
        self.W_r = nn.Linear(in_dim, cfg.n_columns)

    def forward(self, u: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """u ``[..., in_dim]`` -> ``(gates, probs)``, both ``[..., M]``;
        gates has exactly k non-zero entries per row summing to 1."""
        logits = self.W_r(u)
        with _no_autocast(u.device.type):
            probs = torch.softmax(logits.float() / self.temperature, dim=-1)
            order = torch.argsort(probs, dim=-1, descending=True, stable=True)
            sel = torch.zeros_like(probs, dtype=torch.bool).scatter(-1, order[..., :self.k], True)
            kept = torch.where(sel, probs.clamp_min(1e-12), torch.zeros_like(probs))
            gates = kept / kept.sum(dim=-1, keepdim=True)
        return gates, probs


# --------------------------------------------------------------------------- recurrence level

class RecurrentLevel(nn.Module):
    """One gated diagonal linear recurrence level with a column router.

    Owns: ``router`` (ColumnRouter), projections W_x, gate_a, gate_b
    (in_dim -> H each), the top-down predictor ``td``
    (``heads.NextLatentHead``: H -> target_dim(level)), the plastic layer
    (if enabled) and the output LayerNorm. The memory reader is owned by
    ``PredictiveCore`` (only one level reads memory).

    The input u is first normalised (``in_norm``, LayerNorm). Gates:
    ``a = sigmoid(gate_a(u))`` in (0, 1) (bias initialised so that the C
    units of a column span retention times of about 2 to 64 steps) and
    ``b = sigmoid(gate_b(u)) * (1 - a)`` >= 0, so h is a leaky average of
    the drive and stays bounded.
    """

    def __init__(self, cfg: ModelConfig, level: int):
        """Build level ``level`` with input width ``cfg.level_input_dim(level)``."""
        super().__init__()
        self.level = int(level)
        in_dim = cfg.level_input_dim(level)
        H, M, C = cfg.hidden_size, cfg.n_columns, cfg.column_width
        self.M, self.C, self.k = M, C, int(cfg.top_k_columns)
        self.in_norm = nn.LayerNorm(in_dim)
        self.router = ColumnRouter(cfg, in_dim)
        self.W_x = nn.Linear(in_dim, H)
        self.gate_a = nn.Linear(in_dim, H)
        self.gate_b = nn.Linear(in_dim, H)
        with torch.no_grad():
            tau = torch.logspace(torch.log10(torch.tensor(2.0)), torch.log10(torch.tensor(64.0)), C)
            a0 = 1.0 - 1.0 / tau                                       # retention per unit
            self.gate_a.bias.copy_(torch.log(a0 / (1.0 - a0)).repeat(M))
            self.gate_a.weight.mul_(0.1)
        self.td = NextLatentHead(H, cfg.td_hidden, cfg.target_dim(level))
        self.plastic = PlasticLayer(cfg) if cfg.plastic else None
        self.norm = nn.LayerNorm(H)

    def gates(self, u: torch.Tensor) -> dict[str, torch.Tensor]:
        """Compute ``a`` and ``v`` (after the inactive-column override) plus
        ``gates`` and ``probs`` for inputs u ``[B, T, in_dim]`` (or ``[B, in_dim]``).
        Returns dict with keys "a", "v" ``[..., H]`` and "gates", "probs" ``[..., M]``,
        plus "active" ``[..., M]`` bool. a and v are float32."""
        u = self.in_norm(u)
        gates, probs = self.router(u)
        a_raw, b_raw, drive = self.gate_a(u), self.gate_b(u), self.W_x(u)
        with _no_autocast(u.device.type):
            a = torch.sigmoid(a_raw.float())
            b = torch.sigmoid(b_raw.float()) * (1.0 - a)
            active = gates > 0
            scale = (self.k * gates).repeat_interleave(self.C, dim=-1)
            v = b * drive.float() * scale
            act_h = active.repeat_interleave(self.C, dim=-1)
            a = torch.where(act_h, a, torch.ones_like(a))
            v = torch.where(act_h, v, torch.zeros_like(v))
        return {"a": a, "v": v, "gates": gates, "probs": probs, "active": active}

    def predict(self, h_prev: torch.Tensor) -> torch.Tensor:
        """Top-down / next-latent prediction TD_l(h_prev): ``[..., H] -> [..., target_dim]``."""
        return self.td(h_prev).float()


# --------------------------------------------------------------------------- plastic layer

def _fmatvec(F: torch.Tensor, pre: torch.Tensor) -> torch.Tensor:
    """Per-column fast-weight product ``F @ pre``: F ``[B, M, C, C]``, pre ``[B, M, C]`` -> ``[B, M, C]``."""
    return torch.einsum("bmij,bmj->bmi", F, pre)


def _slow(W: torch.Tensor, pre: torch.Tensor) -> torch.Tensor:
    """Per-column slow-weight product: W ``[M, C, C]``, pre ``[..., M, C]`` -> ``[..., M, C]``."""
    return torch.einsum("mij,...mj->...mi", W, pre)


def _f_update(F: torch.Tensor, post: torch.Tensor, pre: torch.Tensor, m: torch.Tensor,
              active: torch.Tensor, eta: torch.Tensor, lam: torch.Tensor, bound: float) -> torch.Tensor:
    """``clip_F(lam * F + eta * m * outer(post, pre))`` on active columns, F unchanged elsewhere.

    F ``[B, M, C, C]``, post / pre ``[B, M, C]``, m ``[B]``, active ``[B, M]``
    bool; ``clip_F`` rescales each column's F to Frobenius norm <= bound.
    """
    upd = lam * F + (eta * m)[:, None, None, None] * post[..., :, None] * pre[..., None, :]
    norm = upd.flatten(-2).norm(dim=-1)[..., None, None]
    upd = upd * (bound / norm.clamp_min(1e-12)).clamp(max=1.0)
    return torch.where(active[..., None, None], upd, F)


class _PlasticFn(torch.autograd.Function):
    """Fast-weight trajectory without storing it: returns ``F_{t-1} @ pre_t``
    for every t; backward recomputes F to give ``F_{t-1}^T g_t`` to pre.
    F, m, eta, lambda get no gradient (the F update runs on detached values)."""

    @staticmethod
    def forward(ctx, pre, W, F0, m, active, eta, lam, bound):  # noqa: D401 - autograd API
        T = pre.shape[1]
        F = F0
        fps, posts, norms = [], [], []
        for t in range(T):
            p = pre[:, t]
            fp = _fmatvec(F, p)
            post = torch.tanh(_slow(W, p) + fp)
            F = _f_update(F, post, p, m[:, t], active[:, t], eta, lam, bound)
            fps.append(fp)
            posts.append(post)
            norms.append(F.flatten(-2).norm(dim=-1).mean(dim=-1))
        ctx.save_for_backward(pre, F0, m, active, torch.stack(posts, dim=1), eta, lam)
        ctx.bound = bound
        return torch.stack(fps, dim=1), F, torch.stack(norms, dim=1)

    @staticmethod
    def backward(ctx, g_fp, g_FT, g_norm):  # noqa: D401 - autograd API
        if g_fp is None or not ctx.needs_input_grad[0]:
            return (None,) * 8
        pre, F0, m, active, posts, eta, lam = ctx.saved_tensors
        F = F0
        grads = []
        for t in range(pre.shape[1]):
            grads.append(torch.einsum("bmij,bmi->bmj", F, g_fp[:, t]))
            F = _f_update(F, posts[:, t], pre[:, t], m[:, t], active[:, t], eta, lam, ctx.bound)
        return torch.stack(grads, dim=1), None, None, None, None, None, None, None


class PlasticLayer(nn.Module):
    """Per-column fast-weight layer with effective weight ``W_slow + F``.

    For every column c (width C) and step t::

        post_t,c = tanh((W_slow,c + F_{t-1},c) @ pre_t,c)     pre = h^l_t[c]   [C]
        F_t,c    = clip_F(lambda * F_{t-1},c + eta * m_t * outer(post_t,c, pre_t,c))

    ``clip_F`` rescales F so that ``||F||_F <= plastic_bound``. Inactive
    columns keep F unchanged (no decay, no update), like their h. With
    lambda < 1 and no updates F decays to 0, so the weight returns to W_slow.
    ``m_t`` ([B], detached) is the modulator: the normalised surprise of the
    level, times (1 + moment_gain) on a moment. Unless
    ``plastic_grad_through_F`` is True, the F update runs on detached tensors
    (gradient still reaches W_slow and pre through post; F itself is treated
    as a constant, and ``forward`` recomputes the F trajectory in backward
    instead of storing it, so memory stays O(B*M*C*C)). ``eta`` and
    ``lambda`` are buffers, or parameters when ``plastic_learnable`` is True
    (lambda via a sigmoid, eta via a softplus; they only receive gradient
    with ``plastic_grad_through_F``). F is per sequence (it lives in
    ``CoreState``), never a parameter. Sequential over t (a Python loop).
    Runs in float32 with autocast disabled. With ``plastic_grad_through_F``
    and the gradient enabled, ``forward`` runs the loop in segments of
    ``config.PLASTIC_CHECKPOINT_SEGMENT`` steps that are recomputed in backward
    (PREREG.md Amendment 6): same values and gradients, far less memory.
    """

    def __init__(self, cfg: ModelConfig):
        """Build W_slow ``[M, C, C]`` (init 0 so the layer starts as a no-op
        output of 0) and eta / lambda."""
        super().__init__()
        self.M, self.C = cfg.n_columns, cfg.column_width
        self.bound = float(cfg.plastic_bound)
        self.learnable = bool(cfg.plastic_learnable)
        self.grad_through_F = bool(cfg.plastic_grad_through_F)
        self.W_slow = nn.Parameter(torch.zeros(self.M, self.C, self.C))
        eta = torch.tensor(float(cfg.plastic_eta))
        lam = torch.tensor(float(cfg.plastic_lambda))
        if self.learnable:
            self.eta_raw = nn.Parameter(torch.log(torch.expm1(eta.clamp_min(1e-6))))   # softplus^-1
            lam_c = lam.clamp(1e-6, 1.0 - 1e-6)
            self.lambda_raw = nn.Parameter(torch.log(lam_c / (1.0 - lam_c)))           # logit
        else:
            self.register_buffer("eta_value", eta)
            self.register_buffer("lambda_value", lam)

    @property
    def eta(self) -> torch.Tensor:
        """Fast-weight learning rate (0-d float32 tensor)."""
        return nn.functional.softplus(self.eta_raw) if self.learnable else self.eta_value

    @property
    def lam(self) -> torch.Tensor:
        """Per-step retention lambda (0-d float32 tensor)."""
        return torch.sigmoid(self.lambda_raw) if self.learnable else self.lambda_value

    def step(self, pre: torch.Tensor, F: torch.Tensor, m: torch.Tensor,
             active: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """One step. pre ``[B, H]``, F ``[B, M, C, C]``, m ``[B]``, active
        ``[B, M]`` bool -> ``(post [B, H], F_new [B, M, C, C])``."""
        B = pre.shape[0]
        with _no_autocast(pre.device.type):
            p = pre.float().view(B, self.M, self.C)
            W = self.W_slow.float()
            eta, lam = self.eta.float(), self.lam.float()
            m = m.float().detach()
            if self.grad_through_F:
                post = torch.tanh(_slow(W, p) + _fmatvec(F.float(), p))
                F_new = _f_update(F.float(), post, p, m, active, eta, lam, self.bound)
            else:
                Fd = F.detach().float()
                post = torch.tanh(_slow(W, p) + _fmatvec(Fd, p))
                F_new = _f_update(Fd, post.detach(), p.detach(), m, active, eta.detach(), lam.detach(), self.bound)
        return post.reshape(B, -1), F_new

    def _steps(self, pre: torch.Tensor, F: torch.Tensor, m: torch.Tensor,
               active: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """``step`` over the T' steps of ``pre`` ``[B, T', H]`` from F ``[B, M, C, C]`` (m ``[B, T']``, active
        ``[B, T', M]``) -> ``(post [B, T', H], F_T', Fnorm [B, T'])``: the loop of the gradient-through-F path,
        whole (full storage) or one recomputed segment (Amendment 6), with the same ops in the same order."""
        posts, norms = [], []
        for t in range(pre.shape[1]):
            post, F = self.step(pre[:, t], F, m[:, t], active[:, t])
            posts.append(post)
            norms.append(F.flatten(-2).norm(dim=-1).mean(dim=-1))
        return torch.stack(posts, dim=1), F, torch.stack(norms, dim=1)

    def forward(self, pre: torch.Tensor, F0: torch.Tensor, m: torch.Tensor,
                active: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Run ``step`` over T. pre ``[B, T, H]``, F0 ``[B, M, C, C]``, m
        ``[B, T]``, active ``[B, T, M]`` -> ``(post [B, T, H], F_T, Fnorm [B, T])``
        where Fnorm is the mean over columns of ||F_t||_F."""
        B, T, _ = pre.shape
        with _no_autocast(pre.device.type):
            p = pre.float().view(B, T, self.M, self.C)
            W = self.W_slow.float()
            m = m.float().detach()
            if self.grad_through_F:
                F = F0.float()
                S = int(_config.PLASTIC_CHECKPOINT_SEGMENT)     # read at call time (Amendment 6)
                if S <= 0 or not torch.is_grad_enabled():
                    return self._steps(pre, F, m, active)
                # PREREG.md Amendment 6: segments of S steps, each recomputed in backward from its starting F
                posts, norms = [], []
                for s0 in range(0, T, S):
                    sl = slice(s0, min(s0 + S, T))
                    post, F, norm = torch.utils.checkpoint.checkpoint(
                        self._steps, pre[:, sl], F, m[:, sl], active[:, sl],
                        use_reentrant=False, preserve_rng_state=False)    # no random op inside
                    posts.append(post)
                    norms.append(norm)
                return torch.cat(posts, dim=1), F, torch.cat(norms, dim=1)
            fp, F_T, norms = _PlasticFn.apply(p, W.detach(), F0.detach().float(), m, active,
                                              self.eta.detach().float(), self.lam.detach().float(), self.bound)
            post = torch.tanh(_slow(W, p) + fp)
        return post.reshape(B, T, -1), F_T, norms


# --------------------------------------------------------------------------- memory

#: Rows per step when a compact bank is checked or normed (bounds the temporaries: 16384 x K bytes per mask).
BANK_ROW_CHUNK = 16384


def _is_bipolar(t: torch.Tensor, rows: int = BANK_ROW_CHUNK) -> bool:
    """True when every element of ``t`` is exactly +1 or -1 (checked in row
    chunks so the boolean temporaries stay small)."""
    for s0 in range(0, t.shape[0], rows):
        c = t[s0:s0 + rows]
        if not bool(((c == 1) | (c == -1)).all()):
            return False
    return True


def _rows_norm(codes: torch.Tensor, device: torch.device | str, rows: int = BANK_ROW_CHUNK) -> torch.Tensor:
    """``[Nm, 1]`` float32 row norms on ``device``, each computed exactly as the
    float32 bank of before Amendment 3 computed it:
    ``row.float().norm(dim=-1, keepdim=True).clamp_min(1e-8)`` (row chunks, so
    no full float32 copy of the bank exists)."""
    out = torch.empty(codes.shape[0], 1, dtype=torch.float32, device=device)
    for s0 in range(0, codes.shape[0], rows):
        k = codes[s0:s0 + rows].to(device=device, dtype=torch.float32)
        out[s0:s0 + rows] = k.norm(dim=-1, keepdim=True).clamp_min(1e-8)
    return out


class _UnitRows:
    """The reader's view of a bank on one device: unit-norm key and value rows.

    Float banks (and ``hv_kind="real"``) keep the cached unit-norm float32
    copies of before (``MemoryBank.unit``). Compact banks (int8 +1/-1 codes,
    PREREG.md Amendment 3) keep only the int8 codes, the float32 row norms and
    the ids on the device, and rebuild each requested block of unit rows as
    ``codes[rows].to(float32) / norms[rows]``: the same float32 values divided
    by the same float32 norms (clamped the same way) as the cached
    ``k / k.norm(dim=-1, keepdim=True).clamp_min(1e-8)`` rows, so every element
    is bit-identical to them (element-wise IEEE division; for K = 1024 the
    norm is exactly 32 and each element exactly +-1/32)."""

    def __init__(self, ids: torch.Tensor, ku: torch.Tensor | None = None, vu: torch.Tensor | None = None,
                 kc: torch.Tensor | None = None, vc: torch.Tensor | None = None, kn: torch.Tensor | None = None,
                 vn: torch.Tensor | None = None):
        """Either the float unit rows ``ku``/``vu`` or the int8 codes ``kc``/``vc`` with their norms."""
        self.ids, self.ku, self.vu, self.kc, self.vc, self.kn, self.vn = ids, ku, vu, kc, vc, kn, vn
        self.kinv16: torch.Tensor | None = None        # fp16 1/norm of the compact rows (pre-search, Amendment 4)

    @classmethod
    def compact(cls, bank: "MemoryBank", device: torch.device | str) -> "_UnitRows":
        """View of a compact bank on ``device``: int8 codes (moved, not copied when already there), their
        float32 norms (``_rows_norm``) and the ids."""
        kc, vc = bank.key_codes.to(device), bank.value_codes.to(device)
        return cls(bank.ids.to(device), kc=kc, vc=vc, kn=_rows_norm(kc, device), vn=_rows_norm(vc, device))

    def key_rows(self, s0: int, s1: int) -> torch.Tensor:
        """Unit keys of rows ``s0:s1`` (a chunk of the scoring loop)."""
        if self.ku is not None:
            return self.ku[s0:s1]
        return self.kc[s0:s1].to(torch.float32) / self.kn[s0:s1]

    def key_rows16(self, s0: int, s1: int) -> torch.Tensor:
        """fp16 unit keys of rows ``s0:s1`` for the pre-search (PREREG.md Amendment 4): a compact bank's int8
        codes as fp16 +-1 times the fp16 reciprocal of the row norm (for K = 1024 that is exactly +-1/32, which
        fp16 holds exactly), a float bank's unit rows rounded to fp16. Only the candidate selection uses them."""
        if self.ku is not None:
            return self.ku[s0:s1].to(torch.float16)
        if self.kinv16 is None:
            self.kinv16 = (1.0 / self.kn).to(torch.float16)
        return self.kc[s0:s1].to(torch.float16).mul_(self.kinv16[s0:s1])

    def keys_at(self, idx: torch.Tensor) -> torch.Tensor:
        """Unit keys at the (any-shape) row indices ``idx`` -> ``[*idx.shape, K]``."""
        if self.ku is not None:
            return self.ku[idx]
        return self.kc[idx].to(torch.float32) / self.kn[idx]

    def values_at(self, idx: torch.Tensor) -> torch.Tensor:
        """Unit values at the row indices ``idx`` -> ``[*idx.shape, K]``."""
        if self.vu is not None:
            return self.vu[idx]
        return self.vc[idx].to(torch.float32) / self.vn[idx]

    def nbytes(self) -> int:
        """Bytes held on the device by this view (codes or unit copies, norms, ids)."""
        ts = [t for t in (self.ku, self.vu, self.kc, self.vc, self.kn, self.vn, self.ids, self.kinv16)
              if t is not None]
        seen, n = set(), 0
        for t in ts:
            p = t.untyped_storage().data_ptr()
            if p not in seen:
                seen.add(p)
                n += t.untyped_storage().nbytes()
        return n


class MemoryBank:
    """Fixed snapshot of an ``AssociativeMemory`` for the differentiable reader.

    keys, values: ``[Nm, K]`` codes (no gradient; stored codes are fixed);
    ids: long ``[Nm]`` -- the AssociativeMemory entry ids, so a read can be
    traced back to its entries. An empty bank has Nm = 0 and the reader
    returns zeros.

    Storage (PREREG.md Amendment 3): when every key and value is exactly +1
    or -1 (bipolar codes, the study's ``hv_kind``), they are stored as
    **int8** (``compact`` True: 1 byte per element instead of 4); otherwise
    (``hv_kind="real"``, or anything else) as float32 exactly as before.
    ``key_codes`` / ``value_codes`` are the stored tensors; ``keys`` /
    ``values`` give float32 copies (materialised on every access for a
    compact bank: for small uses only). The reader never builds a full float
    copy of a compact bank (``_UnitRows``); its reads, ids, weights and
    gradients are bit-identical to the float32 bank's
    (``tests/test_compact_bank.py``).
    """

    def __init__(self, keys: torch.Tensor, values: torch.Tensor, ids: torch.Tensor):
        """Wrap the three tensors (shapes checked; tensors detached). Codes
        that are all +1/-1 are stored as int8, others as float32."""
        keys = self._as_codes(keys)
        values = self._as_codes(values)
        ids = torch.as_tensor(ids).detach().to(torch.long)
        if keys.dim() != 2 or values.shape != keys.shape or ids.shape != (keys.shape[0],):
            raise ValueError(f"MemoryBank shapes do not match: keys {tuple(keys.shape)}, "
                             f"values {tuple(values.shape)}, ids {tuple(ids.shape)}")
        compact = keys.shape[0] > 0 and _is_bipolar(keys) and _is_bipolar(values)
        if compact:
            keys, values = keys.to(torch.int8), values.to(torch.int8)
        else:
            keys, values = keys.to(torch.float32), values.to(torch.float32)
        self._set(keys, values, ids, compact)

    @staticmethod
    def _as_codes(t: torch.Tensor) -> torch.Tensor:
        """Detached int8 (kept as is) or float32 tensor (other dtypes are
        converted to float32 first, as before, so the +1/-1 test sees the
        float32 values the bank would have held)."""
        t = torch.as_tensor(t).detach()
        return t if t.dtype in (torch.int8, torch.float32) else t.to(torch.float32)

    def _set(self, keys: torch.Tensor, values: torch.Tensor, ids: torch.Tensor, compact: bool) -> None:
        self._k, self._v, self.ids = keys, values, ids
        self.compact = bool(compact)
        self._unit: dict[str, tuple[torch.Tensor, torch.Tensor, torch.Tensor]] = {}
        self._rows: dict[str, _UnitRows] = {}

    @classmethod
    def _wrap(cls, keys: torch.Tensor, values: torch.Tensor, ids: torch.Tensor, compact: bool) -> "MemoryBank":
        """Bank around already checked storage (no copy, no +1/-1 scan)."""
        bank = cls.__new__(cls)
        bank._set(keys, values, ids, compact)
        return bank

    @property
    def key_codes(self) -> torch.Tensor:
        """The stored keys: int8 ``[Nm, K]`` for a compact bank, else float32."""
        return self._k

    @property
    def value_codes(self) -> torch.Tensor:
        """The stored values: int8 ``[Nm, K]`` for a compact bank, else float32."""
        return self._v

    @property
    def keys(self) -> torch.Tensor:
        """float32 keys ``[Nm, K]`` (a fresh copy for a compact bank; small uses only)."""
        return self._k.to(torch.float32) if self.compact else self._k

    @property
    def values(self) -> torch.Tensor:
        """float32 values ``[Nm, K]`` (a fresh copy for a compact bank; small uses only)."""
        return self._v.to(torch.float32) if self.compact else self._v

    @property
    def device(self) -> torch.device:
        """Device of the stored codes."""
        return self._k.device

    @property
    def dim(self) -> int:
        """Hypervector length K."""
        return int(self._k.shape[1])

    def nbytes(self) -> int:
        """Bytes of the stored keys, values and ids."""
        return int(self._k.numel() * self._k.element_size() + self._v.numel() * self._v.element_size()
                   + self.ids.numel() * self.ids.element_size())

    @classmethod
    def empty(cls, hv_dim: int, device: torch.device | str | None = None) -> "MemoryBank":
        """Bank with no entries."""
        z = torch.zeros(0, int(hv_dim), device=device)
        return cls(z, z.clone(), torch.zeros(0, dtype=torch.long, device=device))

    @classmethod
    def from_memory(cls, memory: "AssociativeMemory", include_candidates: bool = False,
                    include_contested: bool = False, min_mean: float | None = None,
                    device: torch.device | str | None = None) -> "MemoryBank":
        """Snapshot the entries that ``memory.read`` could return with the
        same flags (uses only public API: ``ids``, ``readable``, ``mean``,
        ``codes``; ``min_mean`` filters on the entry's mean). Rows ordered by
        entry id. Rebuild the bank after editing the memory.

        RAM (Amendment 3): the codes are copied from the memory's own row
        cache in blocks into one preallocated tensor (int8 for a bipolar
        memory), with no per-entry float32 copies and no float32 stack."""
        ids = [int(entry_id) for entry_id in memory.ids()
               if memory.readable(entry_id, include_candidates=include_candidates,
                                  include_contested=include_contested)
               and (min_mean is None or not memory.mean(entry_id) < min_mean)]
        if not ids:
            return cls.empty(memory.dim, device=device)
        keys, values = memory.codes(ids)
        return cls(keys, values, torch.tensor(ids, dtype=torch.long)).to(
            device if device is not None else "cpu")

    def to(self, device: torch.device | str) -> "MemoryBank":
        """Copy on ``device`` (int8 codes stay int8)."""
        return MemoryBank._wrap(self._k.to(device), self._v.to(device), self.ids.to(device), self.compact)

    def unit(self, device: torch.device) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """(unit-norm keys, unit-norm values, ids) on ``device`` (no grad);
        cached for a float bank. For a compact bank this builds full float32
        copies on every call (never cached; small uses only: the reader uses
        ``rows``)."""
        if self.compact:
            r = _UnitRows.compact(self, device)
            idx = torch.arange(len(self), device=r.ids.device)
            return r.keys_at(idx), r.values_at(idx), r.ids
        key = str(device)
        if key not in self._unit:
            k = self._k.to(device)
            v = self._v.to(device)
            self._unit[key] = (k / k.norm(dim=-1, keepdim=True).clamp_min(1e-8),
                               v / v.norm(dim=-1, keepdim=True).clamp_min(1e-8),
                               self.ids.to(device))
        return self._unit[key]

    def rows(self, device: torch.device) -> _UnitRows:
        """The reader's cached view on ``device`` (``_UnitRows``): for a float
        bank it holds the ``unit`` tensors, for a compact bank only the int8
        codes, the float32 row norms and the ids."""
        key = str(device)
        if key not in self._rows:
            if self.compact:
                self._rows[key] = _UnitRows.compact(self, device)
            else:
                ku, vu, ids = self.unit(device)
                self._rows[key] = _UnitRows(ids, ku=ku, vu=vu)
        return self._rows[key]

    def __len__(self) -> int:
        """Number of entries Nm."""
        return int(self._k.shape[0])

# --------------------------------------------------------------------------- memory pre-search (Amendment 4)

#: Bytes of one float32 score block ``[n queries, rows]`` of the fp16 pre-search. Its rows are
#: ``PRESEARCH_BLOCK_BYTES / (4 n)``, at least ``memory_chunk`` and at most ``PRESEARCH_MAX_BLOCK_ROWS``: 8,192
#: rows for the 8,192 text queries of an ``s1`` step, 32,768 for 2,048 queries. Larger blocks than the exact
#: path's 4,096-row chunks mean fewer, larger tensor-core GEMMs and fewer top-M merges.
PRESEARCH_BLOCK_BYTES = 256 * 2 ** 20
PRESEARCH_MAX_BLOCK_ROWS = 32768
#: Bytes of the float32 candidate keys ``[nq, M, K]`` gathered for the exact rescoring of one query chunk: 64 MB
#: is 256 queries at M = 64, K = 1024. The rescoring never holds more than this (plus its product, same size).
PRESEARCH_RESCORE_BYTES = 64 * 2 ** 20
#: ``CANDIDATES_FALLBACK_M`` (PREREG.md Amendment 5) lives in ``ucm.model.config`` with ``candidate_m_of`` and
#: ``candidate_read_mode`` (torch-free, for ``ucm.budget``) and is imported above.


def presearch_block_rows(n_queries: int, chunk: int) -> int:
    """Rows of one pre-search score block for ``n_queries`` queries (``PRESEARCH_BLOCK_BYTES``)."""
    rows = PRESEARCH_BLOCK_BYTES // (4 * max(1, int(n_queries)))
    return int(max(int(chunk), min(PRESEARCH_MAX_BLOCK_ROWS, rows)))


def presearch_rescore_queries(m: int, k_dim: int) -> int:
    """Queries per rescoring chunk: the float32 ``[nq, m, K]`` gather stays within ``PRESEARCH_RESCORE_BYTES``."""
    return int(max(1, PRESEARCH_RESCORE_BYTES // (4 * max(1, int(m)) * max(1, int(k_dim)))))


@contextlib.contextmanager
def fp32_accumulation():
    """Scoped: cuBLAS fp16 GEMMs accumulate in fp32 (``allow_fp16_reduced_precision_reduction`` and, where the
    torch build has it, ``allow_fp16_accumulation`` set to False), restored afterwards."""
    m = torch.backends.cuda.matmul
    saved = {}
    for name in ("allow_fp16_reduced_precision_reduction", "allow_fp16_accumulation"):
        try:
            saved[name] = getattr(m, name)
            setattr(m, name, False)
        except (AttributeError, RuntimeError, TypeError):
            continue
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(m, name, value)


#: How the CUDA fp16 GEMM produces float32 scores in this process: "out_dtype" (``torch.mm(..., out_dtype=
#: torch.float32)``: fp16 operands, fp32 accumulation, fp32 output), "fp16_out" (fallback for a torch without
#: it: fp32 accumulation with reduced-precision reductions switched off, fp16 output), or None (not decided yet).
#: Decided once per process by ``presearch_gemm_mode`` with a small capability check (an 8 x 8 product), never
#: by catching an error of a real score block, so an out-of-memory error is never taken for "not supported".
PRESEARCH_GEMM_MODE: str | None = None


def _is_out_of_memory(exc: BaseException) -> bool:
    """True for a CUDA (or other device) out-of-memory error, which must never select the GEMM fallback."""
    oom = getattr(torch, "OutOfMemoryError", None) or getattr(torch.cuda, "OutOfMemoryError", None)
    return (oom is not None and isinstance(exc, oom)) or "out of memory" in str(exc).lower()


def presearch_gemm_mode(device: torch.device | str) -> str:
    """The fp16 GEMM mode of the pre-search on ``device`` ("out_dtype" or "fp16_out"; ``PRESEARCH_GEMM_MODE``),
    decided on first use by an 8 x 8 fp16 ``torch.mm(..., out_dtype=torch.float32)`` on ``device``: "out_dtype"
    when it runs, "fp16_out" when the torch build refuses the argument (TypeError, NotImplementedError or a
    RuntimeError that is not an out-of-memory error). An out-of-memory error is raised, never taken as a
    refusal; the mode then stays undecided."""
    global PRESEARCH_GEMM_MODE
    if PRESEARCH_GEMM_MODE is None:
        a = torch.zeros(8, 8, dtype=torch.float16, device=device)
        try:
            with fp32_accumulation():
                torch.mm(a, a, out_dtype=torch.float32)
            PRESEARCH_GEMM_MODE = "out_dtype"
        except (TypeError, NotImplementedError, RuntimeError) as exc:
            if _is_out_of_memory(exc):
                raise
            PRESEARCH_GEMM_MODE = "fp16_out"
    return PRESEARCH_GEMM_MODE


def presearch_read_mode(cfg: "ModelConfig", device: torch.device | str) -> dict[str, Any]:
    """The memory read mode of ``cfg`` on ``device`` for the run manifests and probe.json (Amendment 4):
    {"presearch": "fp16"/"off", "m": M, "on_this_device": bool, "gemm_mode": ``presearch_gemm_mode`` on CUDA
    with the pre-search on, else None}."""
    on = str(cfg.memory_presearch) == "fp16" and int(cfg.memory_presearch_m) > 0
    cuda = torch.device(device).type == "cuda" and torch.cuda.is_available()
    return {"presearch": str(cfg.memory_presearch), "m": int(cfg.memory_presearch_m), "on_this_device": on and cuda,
            "gemm_mode": presearch_gemm_mode(device) if (on and cuda) else None}


def _presearch_gemm(q16: torch.Tensor, k16: torch.Tensor) -> torch.Tensor:
    """The fp16 GEMM of ``presearch_scores`` in the mode ``presearch_gemm_mode`` decided for this device. Any
    error of the real product (out of memory included) is raised unchanged."""
    mode = presearch_gemm_mode(q16.device)
    with fp32_accumulation():
        if mode == "out_dtype":
            return torch.mm(q16, k16.T, out_dtype=torch.float32)
        return torch.mm(q16, k16.T).float()


def presearch_scores(q16: torch.Tensor, k16: torch.Tensor) -> torch.Tensor:
    """float32 ``[n, rows]`` pre-search scores of fp16 queries ``q16 [n, K]`` against fp16 keys ``k16 [rows, K]``.

    CUDA: one tensor-core GEMM with fp32 accumulation; ``torch.mm(q16, k16.T, out_dtype=torch.float32)`` (fp32
    output: the most accurate option) where the torch build has it, else ``torch.mm`` on half with
    reduced-precision reductions switched off (fp32 accumulation, fp16 output). Both inside
    ``fp32_accumulation``. ``presearch_gemm_mode`` decides which one, once per process
    (``PRESEARCH_GEMM_MODE``).

    Other devices (the tests and the development measurement force the pre-search on CPU): the same fp16
    operands multiplied and summed in float32 (``q16.float() @ k16.float().T``). The product of two fp16 numbers
    is exact in float32, so this is the GPU's computation up to the order of the additions."""
    if q16.device.type != "cuda":
        return q16.float() @ k16.float().T
    return _presearch_gemm(q16, k16)


def _top_m_lowest_rows(sims: torch.Tensor, m: int) -> tuple[torch.Tensor, torch.Tensor]:
    """(scores, column indices) ``[n, m]`` of the m highest ``sims [n, b]`` per row, where an exactly tied group
    at the m-th place keeps its lowest columns: ``torch.topk`` (whose order among equal values is unspecified),
    then, only for the rows where more entries than m score at least the m-th kept score (a tied group was cut),
    a stable descending sort of that row, which keeps equal scores in column order. The result is the top m of
    the total order (score descending, column ascending); the order inside the m is not specified."""
    ts, ti = sims.topk(m, dim=-1)
    cut = (sims >= ts[:, -1:]).sum(dim=-1) > m
    if bool(cut.any()):
        r = torch.nonzero(cut).flatten()
        ss, si = sims[r].sort(dim=-1, descending=True, stable=True)
        ts[r], ti[r] = ss[:, :m], si[:, :m]
    return ts, ti


def _merge_lowest_rows(s: torch.Tensor, i: torch.Tensor, m: int) -> tuple[torch.Tensor, torch.Tensor]:
    """The top m of candidate scores ``s [n, c]`` with their (distinct) bank rows ``i [n, c]`` in the total order
    (score descending, row ascending): the candidates are put in row order, then a stable descending sort by
    score keeps equal scores in row order. Returns (scores, rows) ``[n, m]``."""
    i, o = i.sort(dim=-1)
    s = torch.gather(s, -1, o)
    s, o = s.sort(dim=-1, descending=True, stable=True)
    return s[:, :m], torch.gather(i, -1, o[:, :m])


class MemoryReader(nn.Module):
    """Differentiable top-k read of a ``MemoryBank`` at the middle level.

    ``q = W_q h`` ([K]); cosine similarity against every key (computed in
    chunks of ``memory_chunk`` rows; the top-k selection runs without
    gradient, then the k selected similarities are recomputed with
    gradient); ``w = softmax(sim_topk / memory_temperature)``;
    ``r = W_o (sum_i w_i * value_i)`` ([H]). Gradient flows to W_q and W_o,
    not to the stored codes. If the bank has fewer than k entries, only the
    existing ones are read; an empty or missing bank gives r = 0. Values are
    used at unit norm. Runs in float32 with autocast disabled.

    Pre-search (PREREG.md Amendment 4; ``memory_presearch`` "fp16" with
    ``memory_presearch_m`` M > 0, on CUDA only): the candidate selection
    first scores every key with an fp16 tensor-core GEMM (fp16 unit keys and
    queries, fp32 accumulation; ``presearch_scores``) in blocks of
    ``presearch_block_rows`` rows and keeps the top M per query (merged
    across blocks), then scores those M candidates exactly in float32 with
    the same element-wise formula as the selected similarities below
    (``(q[:, None, :] * keys).sum(-1)``, in query chunks of
    ``presearch_rescore_queries``) and keeps the top k. Both stages break
    exactly equal scores toward the lower row, i.e. the lower entry id (the
    bank's ids ascend with its rows): the fp16 stage keeps the top M of the
    order (score descending, row ascending) in every block and in every
    merge (``_top_m_lowest_rows``, ``_merge_lowest_rows``), so a group of
    equal keys larger than M, or one spread over several blocks, is never
    cut at an unspecified member; the rescoring sorts the M candidates by
    row and then stably by score. So among entries with equal keys a read
    always prefers the lower entry ids, provided equal keys get bit-equal
    pre-search scores (as in every CPU-emulation test and measurement; on
    CUDA when the GEMM gives equal rows equal outputs, which
    ``scripts/bench_memory_read.py`` checks on the GPU with planted groups
    larger than M). The exact path
    keeps whichever members ``torch.topk`` returns first, an unspecified
    order. Everything after the
    selection (similarities with gradient, weights, values, r, ids, top_sim
    and the gradients) is computed exactly as without it from the selected
    rows. On CPU, and with the pre-search off, the selection is the exact
    float32 scoring of before, bit for bit (``presearch_cpu`` forces the
    pre-search on CPU for tests and development measurements only).

    Candidate reuse (PREREG.md Amendment 5; arm B's training-time inference
    only, ``ucm.train.train_pc``): ``candidates(h, bank)`` returns the top
    ``candidate_m()`` rows per query (the pre-search top M where a read uses
    the pre-search, else the exact float32 top M; ties to the lower row),
    and ``forward(h, bank, candidates=...)`` then selects the top k among
    only those rows by the exact float32 rescoring above (same tie rule).
    Everything after the selection is unchanged. ``candidate_drift``
    counts the reads whose full-search top k leave the cached candidates.
    Without ``candidates`` (every other read) nothing changes.
    """

    def __init__(self, cfg: ModelConfig):
        """Build W_q (H -> K) and W_o (K -> H, init 0 so reads start as no-ops)."""
        super().__init__()
        H, K = cfg.hidden_size, cfg.hv_dim
        self.K, self.H = K, H
        self.k = int(cfg.memory_top_k)
        self.temperature = float(cfg.memory_temperature)
        self.chunk = int(cfg.memory_chunk)
        self.presearch = str(cfg.memory_presearch)
        self.presearch_m = int(cfg.memory_presearch_m)
        self.presearch_cpu = False          # tests and development measurements only: pre-search on CPU too
        self.W_q = nn.Linear(H, K, bias=False)
        self.W_o = nn.Linear(K, H, bias=False)
        nn.init.zeros_(self.W_o.weight)

    def uses_presearch(self, device: torch.device | str) -> bool:
        """True when a read on ``device`` selects its entries with the fp16 pre-search (Amendment 4)."""
        on = self.presearch == "fp16" and self.presearch_m > 0
        return on and (torch.device(device).type == "cuda" or bool(self.presearch_cpu))

    def candidate_m(self) -> int:
        """Candidates per query position of arm B's training-time reads (PREREG.md Amendment 5): the pre-search
        M (``memory_presearch_m``) when the pre-search is configured, else ``CANDIDATES_FALLBACK_M``; never fewer
        than ``memory_top_k``."""
        on = self.presearch == "fp16" and self.presearch_m > 0
        return max(self.k, self.presearch_m if on else CANDIDATES_FALLBACK_M)       # = candidate_m_of(cfg)

    def _presearch_top_m(self, fd: torch.Tensor, rows: _UnitRows, nm: int, m: int) -> torch.Tensor:
        """Stage 1 of the pre-search (Amendment 4): bank rows ``[n, m]`` of the fp16 top m per query of ``fd
        [n, K]`` in the order (score descending, row ascending), merged over blocks of ``presearch_block_rows``
        rows. The order inside the m is not specified. Runs without gradient."""
        n = fd.shape[0]
        if n == 0:
            return torch.zeros(0, m, dtype=torch.long, device=fd.device)
        q16 = fd.to(torch.float16)
        block = presearch_block_rows(n, self.chunk)
        best_s = best_i = None
        for s0 in range(0, nm, block):
            sims = presearch_scores(q16, rows.key_rows16(s0, s0 + block))
            # the block's top M in the order (score descending, row ascending): a tied group is never cut at an
            # unspecified member, however large it is
            ts, ti = _top_m_lowest_rows(sims, min(m, sims.shape[1]))
            del sims
            ti = ti + s0
            if best_s is None:
                best_s, best_i = ts, ti
            else:
                best_s, best_i = _merge_lowest_rows(torch.cat([best_s, ts], dim=-1),
                                                    torch.cat([best_i, ti], dim=-1), m)
        return best_i

    def _exact_top_m(self, fd: torch.Tensor, rows: _UnitRows, nm: int, m: int) -> torch.Tensor:
        """Bank rows ``[n, m]`` of the top m per query of ``fd [n, K]`` by the exact path's float32 scores
        (``fd @ key_rows.T`` in chunks of ``memory_chunk`` rows), in the order (score descending, row ascending)
        in every chunk and merge (``_top_m_lowest_rows``, ``_merge_lowest_rows``): the candidate selection of
        arm B's training-time reads on CPU or with the pre-search off (Amendment 5). Runs without gradient."""
        n = fd.shape[0]
        if n == 0:
            return torch.zeros(0, m, dtype=torch.long, device=fd.device)
        best_s = best_i = None
        for s0 in range(0, nm, self.chunk):
            sims = fd @ rows.key_rows(s0, s0 + self.chunk).T
            ts, ti = _top_m_lowest_rows(sims, min(m, sims.shape[1]))
            del sims
            ti = ti + s0
            if best_s is None:
                best_s, best_i = ts, ti
            else:
                best_s, best_i = _merge_lowest_rows(torch.cat([best_s, ts], dim=-1),
                                                    torch.cat([best_i, ti], dim=-1), m)
        return best_i

    def _rescore_top_k(self, fd: torch.Tensor, rows: _UnitRows, cand: torch.Tensor, kk: int) -> torch.Tensor:
        """Stage 2 of the pre-search (Amendment 4), also the selection of a read with cached candidates
        (Amendment 5): the candidate rows ``cand [n, m]`` of each query of ``fd [n, K]`` scored exactly in
        float32 with the element-wise formula of the selected similarities, in query chunks of
        ``presearch_rescore_queries``; returns the rows ``[n, kk]`` of the kk best, exactly equal scores ordered
        by row (the lower entry id). Runs without gradient."""
        n = fd.shape[0]
        out = torch.empty(n, kk, dtype=torch.long, device=fd.device)
        if n == 0:
            return out
        per = presearch_rescore_queries(cand.shape[1], fd.shape[1])
        for a in range(0, n, per):
            c = cand[a:a + per].sort(dim=-1).values                    # [nq, M], ascending row index
            exact = (fd[a:a + per, None, :] * rows.keys_at(c)).sum(dim=-1)      # [nq, M] float32
            # descending score; a stable sort keeps exactly equal scores in row order, so among the candidates a
            # tie goes to the lower row (the lower entry id); the fp16 stage above keeps the lowest rows of a tied
            # group too, so the candidates of a group of equal keys are its lowest rows
            order = exact.sort(dim=-1, descending=True, stable=True).indices[:, :kk]
            out[a:a + per] = torch.gather(c, -1, order)
        return out

    def _presearch_select(self, fd: torch.Tensor, rows: _UnitRows, nm: int, kk: int) -> torch.Tensor:
        """Row indices ``[n, kk]`` of the top-kk entries per query of ``fd [n, K]`` (detached unit queries):
        the fp16 pre-search keeps the top ``M = min(memory_presearch_m, nm)`` rows, then the exact float32
        rescoring of those M picks the top kk (class docstring). Runs without gradient."""
        m = min(self.presearch_m, nm)
        if fd.shape[0] == 0:
            return torch.zeros(0, kk, dtype=torch.long, device=fd.device)
        return self._rescore_top_k(fd, rows, self._presearch_top_m(fd, rows, nm, m), kk)

    def _unit_queries(self, h: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """(q, unit q) ``[..., K]`` float32 of ``h`` (autocast must be off): the reader's query computation."""
        q = nn.functional.linear(h.float(), self.W_q.weight.float())
        return q, q / q.norm(dim=-1, keepdim=True).clamp_min(1e-8)

    def candidates(self, h: torch.Tensor, bank: MemoryBank | None) -> torch.Tensor | None:
        """Candidate bank rows ``[..., Mc]`` (long, ascending per query; ``Mc = min(candidate_m(), len(bank))``)
        of the queries of ``h [..., H]`` for later reads that reuse them (PREREG.md Amendment 5, arm B's
        training-time inference only): the fp16 pre-search top M (Amendment 4 stage 1) where a read on this
        device uses the pre-search, else the exact float32 top M (``_exact_top_m``); ties to the lower row in
        both. Computed without gradient and with autocast off, from the same unit queries as ``forward``.
        None for a missing or empty bank."""
        if bank is None or len(bank) == 0:
            return None
        if bank.dim != self.K:
            raise ValueError(f"memory bank has K={bank.dim}, model expects hv_dim={self.K}")
        lead = h.shape[:-1]
        dev = h.device
        rows = bank.rows(dev)
        mc = min(self.candidate_m(), len(bank))
        with torch.no_grad(), _no_autocast(dev.type):
            _q, qn = self._unit_queries(h.detach())
            fd = qn.reshape(-1, self.K)
            if self.uses_presearch(dev):
                cand = self._presearch_top_m(fd, rows, len(bank), mc)
            else:
                cand = self._exact_top_m(fd, rows, len(bank), mc)
            return cand.sort(dim=-1).values.view(*lead, mc)

    def _check_candidates(self, candidates: torch.Tensor, lead: torch.Size, bank: MemoryBank, kk: int) -> None:
        """Shape and type of cached candidates for a read of queries ``lead`` (ValueError otherwise)."""
        mc = min(self.candidate_m(), len(bank))
        if candidates.dtype != torch.long or tuple(candidates.shape) != (*lead, mc) or mc < kk:
            raise ValueError(f"memory candidates must be long [{', '.join(map(str, (*lead, mc)))}] "
                             f"(got {candidates.dtype} {tuple(candidates.shape)})")

    def forward(self, h: torch.Tensor, bank: MemoryBank | None,
                candidates: torch.Tensor | None = None) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        """h ``[..., H]`` -> ``(r [..., H], info)`` with info keys
        "ids" ``[..., k]`` long (bank entry ids, -1 none), "weights"
        ``[..., k]``, "top_sim" ``[...]``.

        ``candidates`` (``candidates()`` of an earlier read in the same arm-B training step; PREREG.md
        Amendment 5): the selection scores only these rows of each query, exactly in float32 (the rescoring
        of Amendment 4, ties to the lower entry id), and keeps the top k; everything after the selection is
        unchanged. None (the default, and every read outside B's training-time inference) searches the
        whole bank as before."""
        lead = h.shape[:-1]
        dev = h.device
        ids_out = torch.full((*lead, self.k), -1, dtype=torch.long, device=dev)
        w_out = torch.zeros(*lead, self.k, device=dev)
        if bank is None or len(bank) == 0:
            return torch.zeros(*lead, self.H, device=dev), {"ids": ids_out, "weights": w_out,
                                                             "top_sim": torch.zeros(lead, device=dev)}
        if bank.dim != self.K:
            raise ValueError(f"memory bank has K={bank.dim}, model expects hv_dim={self.K}")
        rows = bank.rows(dev)
        bank_ids = rows.ids
        kk = min(self.k, len(bank))
        if candidates is not None:
            self._check_candidates(candidates, lead, bank, kk)
        with _no_autocast(dev.type):
            q, qn = self._unit_queries(h)
            flat = qn.reshape(-1, self.K)
            with torch.no_grad():
                best_s = best_i = None
                fd = flat.detach()
                if candidates is not None:
                    best_i = self._rescore_top_k(fd, rows, candidates.reshape(-1, candidates.shape[-1]), kk)
                elif self.uses_presearch(dev):
                    best_i = self._presearch_select(fd, rows, len(bank), kk)       # Amendment 4 (CUDA)
                else:
                    for s0 in range(0, len(bank), self.chunk):
                        sims = fd @ rows.key_rows(s0, s0 + self.chunk).T
                        ts, ti = sims.topk(min(kk, sims.shape[1]), dim=-1)
                        ti = ti + s0
                        if best_s is None:
                            best_s, best_i = ts, ti
                        else:
                            cs, ci = torch.cat([best_s, ts], dim=-1), torch.cat([best_i, ti], dim=-1)
                            best_s, order = cs.topk(min(kk, cs.shape[-1]), dim=-1)
                            best_i = torch.gather(ci, -1, order)
            r, sim, w = self._read_selected(flat, rows, best_i, lead)
        ids_out[..., :kk] = bank_ids[best_i].view(*lead, kk)
        w_out = torch.cat([w.detach().view(*lead, kk), w_out[..., kk:]], dim=-1)
        return r, {"ids": ids_out, "weights": w_out, "top_sim": sim.detach().max(dim=-1).values.view(lead)}

    def _read_selected(self, flat: torch.Tensor, rows: _UnitRows, best_i: torch.Tensor,
                       lead: torch.Size) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """(r ``[*lead, H]``, sim ``[n, kk]``, w ``[n, kk]``) of the selected rows ``best_i`` for the unit
        queries ``flat [n, K]`` (with gradient to W_q through ``flat`` and to W_o; autocast must be off)."""
        sel_keys = rows.keys_at(best_i)                            # [n, kk, K]
        sim = (flat[:, None, :] * sel_keys).sum(dim=-1)            # [n, kk] (grad to W_q)
        w = torch.softmax(sim / self.temperature, dim=-1)
        val = (w[..., None] * rows.values_at(best_i)).sum(dim=-2)  # [n, K]
        r = nn.functional.linear(val, self.W_o.weight.float()).view(*lead, self.H)
        return r, sim, w

    def candidate_drift(self, h: torch.Tensor, bank: MemoryBank | None, candidates: torch.Tensor | None,
                        valid: torch.Tensor | None = None, r_diff: bool = False) -> dict[str, Any]:
        """Drift of a read with cached ``candidates`` at the queries of ``h`` (PREREG.md Amendment 5; monitoring
        and development measurement only: no gradient, no RNG, nothing stored). The fresh selection is a full
        search with the same tie rule: ``candidates(h)`` of these queries, rescored to the top k
        (``_rescore_top_k``; on CUDA with the pre-search this is the Amendment 4 read). Counted over the query
        positions where ``valid`` (``[...]`` bool; all when None):

        "positions"; "outside": positions whose fresh top k hold an entry outside their cached candidates;
        "ids_differ": positions where the cached read selects another set of entries than the fresh one (on
        the exact path the same positions as "outside", apart from exact ties); with ``r_diff``,
        "max_r_diff": the largest ``|r|`` difference between the cached and the fresh read (0 when none).
        """
        out: dict[str, Any] = {"positions": 0, "outside": 0, "ids_differ": 0}
        if r_diff:
            out["max_r_diff"] = 0.0
        if candidates is None or bank is None or len(bank) == 0:
            return out
        lead = h.shape[:-1]
        dev = h.device
        rows = bank.rows(dev)
        kk = min(self.k, len(bank))
        self._check_candidates(candidates, lead, bank, kk)
        with torch.no_grad(), _no_autocast(dev.type):
            _q, qn = self._unit_queries(h.detach())
            fd = qn.reshape(-1, self.K)
            cand = candidates.reshape(-1, candidates.shape[-1])
            keep = torch.ones(fd.shape[0], dtype=torch.bool, device=dev) if valid is None \
                else valid.reshape(-1).to(device=dev, dtype=torch.bool)
            idx = torch.nonzero(keep).flatten()
            if idx.numel() == 0:
                return out
            fd, cand = fd[idx], cand[idx]
            cached = self._rescore_top_k(fd, rows, cand, kk)
            fresh_c = self.candidates(h.detach().reshape(-1, h.shape[-1])[idx], bank)
            fresh = self._rescore_top_k(fd, rows, fresh_c, kk)
            outside = torch.zeros(fd.shape[0], dtype=torch.bool, device=dev)
            per = max(1, presearch_rescore_queries(cand.shape[1], kk))
            for a in range(0, fd.shape[0], per):
                hit = (fresh[a:a + per, :, None] == cand[a:a + per, None, :]).any(dim=-1)   # [nq, kk]
                outside[a:a + per] = ~hit.all(dim=-1)
            differ = (cached.sort(dim=-1).values != fresh.sort(dim=-1).values).any(dim=-1)
            out.update(positions=int(fd.shape[0]), outside=int(outside.sum()), ids_differ=int(differ.sum()))
            if r_diff:
                n = (fd.shape[0],)
                ra, _s, _w = self._read_selected(fd, rows, cached, torch.Size(n))
                rb, _s, _w = self._read_selected(fd, rows, fresh, torch.Size(n))
                out["max_r_diff"] = float((ra - rb).abs().max()) if ra.numel() else 0.0
        return out


# --------------------------------------------------------------------------- core

class PredictiveCore(nn.Module):
    """L ``RecurrentLevel``s, one ``MemoryReader`` at ``cfg.mem_level`` and
    the readout (LayerNorm(W_read concat_l y^l) -> D). See the module
    docstring for the exact dataflow."""

    def __init__(self, cfg: ModelConfig):
        """Build the levels, the memory reader and the readout."""
        super().__init__()
        cfg.validate()
        self.cfg = cfg
        self.levels = nn.ModuleList([RecurrentLevel(cfg, l) for l in range(cfg.n_levels)])
        self.reader = MemoryReader(cfg)
        self.drop = nn.Dropout(cfg.dropout)
        self.W_read = nn.Linear(cfg.n_levels * cfg.hidden_size, cfg.d_model)
        self.read_norm = nn.LayerNorm(cfg.d_model)

    def init_state(self, batch_size: int, device: torch.device | str | None = None) -> CoreState:
        """``CoreState.zeros`` for this config."""
        return CoreState.zeros(self.cfg, batch_size, device=device)

    # ---------------------------------------------------------------- shared pieces
    def _surprise(self, err: torch.Tensor, tgt: torch.Tensor, moment_gain: float):
        """Detached surprise statistics of one level.

        err, tgt ``[..., Dl]`` -> (s ``[...]`` clipped to surprise_max,
        col_err ``[..., M]``, moments ``[..., M]`` bool, modulator m ``[...]``).
        All dimensionless ratios of RMS error to RMS target.
        """
        cfg = self.cfg
        M = cfg.n_columns
        with torch.no_grad(), _no_autocast(err.device.type):
            e = err.detach().float()
            g = tgt.detach().float()
            rms = lambda z: z.pow(2).mean(dim=-1).sqrt()  # noqa: E731
            s = (rms(e) / (rms(g) + 1e-6)).clamp(0.0, cfg.surprise_max)
            eg = e.view(*e.shape[:-1], M, -1)
            gg = g.view(*g.shape[:-1], M, -1)
            col = rms(eg) / (rms(gg) + 1e-6)
            mom = col > cfg.moment_threshold
            m = s * (1.0 + float(moment_gain) * mom.any(dim=-1).float())
        return s, col, mom, m

    def _readout(self, ys: list[torch.Tensor]) -> torch.Tensor:
        """``LayerNorm(W_read concat_l y^l)``: L x ``[..., H]`` -> ``[..., D]``."""
        return self.read_norm(self.W_read(self.drop(torch.cat(ys, dim=-1))))

    # ---------------------------------------------------------------- parallel
    def forward(self, x: torch.Tensor, state: CoreState | None = None, memory: MemoryBank | None = None,
                moment_gain: float = 0.0) -> CoreOutput:
        """Parallel (training) mode over a whole chunk.

        x: encoded inputs ``[B, T, D]``; state: carried state (None = zeros);
        memory: bank for the reader (None = no read). Levels are computed
        bottom-up, each over all T with ``linear_scan`` (fp32), then the
        top-down predictions, errors, plastic loop and memory read of that
        level. Equal (atol 1e-4, fp32, eval mode) to calling ``step`` T times.
        """
        cfg = self.cfg
        B, T, _ = x.shape
        if T < 1:
            raise ValueError("PredictiveCore.forward needs T >= 1")
        dev = x.device
        if state is None:
            state = self.init_state(B, dev)
        ys, preds, tgts, errs, gates, probs = [], [], [], [], [], []
        surprises, cols, moms, pnorms, hT, FT = [], [], [], [], [], []
        mem_ids = torch.full((B, T, cfg.memory_top_k), -1, dtype=torch.long, device=dev)
        mem_w = torch.zeros(B, T, cfg.memory_top_k, device=dev)
        mem_sim = torch.zeros(B, T, device=dev)
        u = x
        for l, level in enumerate(self.levels):
            tgt = x if l == 0 else ys[l - 1]
            g = level.gates(u)
            h0 = state.h[l].float()
            h = linear_scan(g["a"], g["v"], h0)
            h = _hold_inactive(h, h0, g["active"], cfg.column_width)
            h_prev = torch.cat([h0[:, None, :], h[:, :-1]], dim=1)
            pred = level.predict(h_prev)
            err = tgt.float() - pred
            s, col, mom, m = self._surprise(err, tgt, moment_gain)
            z = h
            if level.plastic is not None:
                post, F_new, pn = level.plastic(h, state.F[l], m, g["active"])
                z = z + post
                FT.append(F_new)
            else:
                pn = torch.zeros(B, T, device=dev)
            if l == cfg.mem_level:
                r, info = self.reader(h, memory)
                z = z + r
                mem_ids, mem_w, mem_sim = info["ids"], info["weights"], info["top_sim"]
            y = level.norm(z).float()
            ys.append(y)
            preds.append(pred)
            tgts.append(tgt)
            errs.append(err)
            gates.append(g["gates"])
            probs.append(g["probs"])
            surprises.append(s)
            cols.append(col)
            moms.append(mom)
            pnorms.append(pn)
            hT.append(h[:, -1])
            u = torch.cat([y, err], dim=-1)
        readout = self._readout(ys)
        new_state = CoreState(h=hT, F=FT, steps=state.steps.to(dev) + T)
        return CoreOutput(
            y=ys, readout=readout, pred=preds, target=tgts, err=errs,
            surprise=torch.stack(surprises, dim=2), col_err=torch.stack(cols, dim=2),
            moments=torch.stack(moms, dim=2), gates=gates, router_probs=probs,
            mem_ids=mem_ids, mem_weights=mem_w, mem_top_sim=mem_sim,
            plastic_norm=torch.stack(pnorms, dim=2), state=new_state)

    # ---------------------------------------------------------------- sequential
    def step(self, state: CoreState, x: torch.Tensor, memory: MemoryBank | None = None,
             moment_gain: float = 0.0) -> tuple[CoreState, StepOutput]:
        """Sequential (inference) mode: one step. x ``[B, D]`` -> (new state, output)."""
        cfg = self.cfg
        B = x.shape[0]
        dev = x.device
        ys, preds, tgts, errs, nexts, gates, probs = [], [], [], [], [], [], []
        surprises, cols, moms, pnorms, hN, FN = [], [], [], [], [], []
        mem_ids = torch.full((B, cfg.memory_top_k), -1, dtype=torch.long, device=dev)
        mem_w = torch.zeros(B, cfg.memory_top_k, device=dev)
        mem_sim = torch.zeros(B, device=dev)
        u = x
        for l, level in enumerate(self.levels):
            tgt = x if l == 0 else ys[l - 1]
            g = level.gates(u)
            h_prev = state.h[l].float()
            with _no_autocast(dev.type):
                h = g["a"] * h_prev + g["v"]
            pred = level.predict(h_prev)
            err = tgt.float() - pred
            s, col, mom, m = self._surprise(err, tgt, moment_gain)
            z = h
            if level.plastic is not None:
                post, F_new = level.plastic.step(h, state.F[l], m, g["active"])
                z = z + post
                FN.append(F_new)
                pnorms.append(F_new.flatten(-2).norm(dim=-1).mean(dim=-1))
            else:
                pnorms.append(torch.zeros(B, device=dev))
            if l == cfg.mem_level:
                r, info = self.reader(h, memory)
                z = z + r
                mem_ids, mem_w, mem_sim = info["ids"], info["weights"], info["top_sim"]
            y = level.norm(z).float()
            ys.append(y)
            preds.append(pred)
            tgts.append(tgt)
            errs.append(err)
            nexts.append(level.predict(h))
            gates.append(g["gates"])
            probs.append(g["probs"])
            surprises.append(s)
            cols.append(col)
            moms.append(mom)
            hN.append(h)
            u = torch.cat([y, err], dim=-1)
        readout = self._readout(ys)
        steps = state.steps if state.steps is not None else torch.zeros(B, dtype=torch.long, device=dev)
        new_state = CoreState(h=hN, F=FN, steps=steps.to(dev) + 1)
        out = StepOutput(
            y=ys, readout=readout, pred=preds, target=tgts, err=errs, next_pred=nexts,
            surprise=torch.stack(surprises, dim=1), col_err=torch.stack(cols, dim=1),
            moments=torch.stack(moms, dim=1), gates=gates, router_probs=probs,
            mem_ids=mem_ids, mem_weights=mem_w, mem_top_sim=mem_sim,
            plastic_norm=torch.stack(pnorms, dim=1))
        return new_state, out
