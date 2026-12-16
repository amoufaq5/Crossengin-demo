"""Forward-Forward trainer, arm C of the S1 learning-rule study (owner: S1.2 arm C).

Usage::

    python -m ucm.train.train_ff --config smoke --data /path/to/ucm_data --out runs/dev-ff-smoke \\
        [--steps 300] [--device cpu|cuda] [--seed 900] [--resume [PATH]] [--amp] \\
        [--log-every 10] [--ckpt-every 100] [--theta 2.0] [--rho 0.5]

Same architecture (``UnifiedModel``), loaders, optimizer, schedule,
checkpoints, run directory, resume, branch, interrupt and crash handling as
``ucm.train.train_bp``: the loop is ``local_rules.run_rule_training`` (the
``train_bp`` loop with a rule step). Only the update of the parameters
differs: it follows the Forward-Forward rule of
``experiments/s1/PREREG.md`` section 2 ("C: Forward-Forward").

Blocks (gradient never crosses a block boundary or a time step)::

    block "l0"      : all encoders, the modality embedding and core level 0
    block "l<l>"    : core level l (router, gates, W_x, TD_l, plastic W_slow,
                      output LayerNorm), plus the memory reader at mem_level
    block "readout" : W_read, read_norm and every head (bytes, physics
                      decoder, value, binding)

Per level l and step t (positive and negative rows in one batched pass)::

    u^0_t  = x_t (encoder output, gradient to block l0)
    u^l_t  = concat(sg(y^{l-1}_t), sg(err^{l-1}_t))          (l >= 1; detached)
    a, v   = level.gates(u_t)                                 (with gradient)
    h_prev = sg(h^l_{t-1})   from a no-grad scan of the same recurrence
    h_t    = a_t * h_prev + v_t                               (one step, in-step gradient only)
    z_t    = h_t + plastic(h_t; sg(F)) + read(h_t)            pre-LayerNorm activity
    y_t    = LayerNorm(z_t)                                   passed up detached
    G^l_t  = mean over the C units of the k active columns of z_t^2   (goodness, float32)

Level loss (block l), per stream, then averaged over the streams present::

    softplus(theta - G) averaged over positive steps
  + softplus(G - theta) averaged over negative steps
  + lambda_lat * MSE(TD_l(h_prev), sg(tgt^l))                 (h_prev is a constant)
  + lambda_vc  * vc(y^l) / (L + 1)   (+ lambda_vc * vc(x) / (L + 1) in block l0)
  + lambda_bal * router_balance_l

The vc, latent and balance weights equal the gradient each term gets in the
S1.1 objective (vc there is the mean over x and the L levels). The readout
block's loss is the S1.1 supervised loss of the heads (byte CE, physics obs
MSE, value MSE, binding cosine, S1.1 ``lambda_*``) on ``readout =
LayerNorm(W_read concat_l sg(y^l))``, so no error reaches the core and the
heads work with the plain forward pass at evaluation. The sum of all block
losses is backpropagated once; because every block input is detached this
gives each block exactly the gradient of its own loss (tested). AdamW,
warm-up + cosine schedule and the global norm clip (1.0) act on that local
update, as in A.

Positive steps of the FF term are every valid step of the clean batch for
text and physics (text: all steps; physics: ``valid``), and the clean fact
steps for align (the step at ``n_patches`` of each row with a fact). The
align FF term thus contrasts a true fact step with a swapped one (one
modality on both sides; with every text step as a positive, goodness could
separate the two sets by modality alone). The other local terms of the
align stream (latent, vc, balance) use every valid step
(``t < n_patches (+1 with a fact step)``). The align ``ff_acc`` is likewise
taken over fact steps only. Negative steps come from ``make_negatives``
(registered kinds by default):

* text ``swap_rows``: each patch at t >= 1 is replaced with probability rho
  by the patch at t of another row (random derangement of the rows);
* physics ``future_state``: each obs at t >= 1 (valid steps) is replaced with
  probability rho by the same episode's obs at t + delta, delta uniform in
  {2..5}. Past the window (t + delta > T) the same episode's obs at
  t - delta is used (when t - delta >= 0 is a valid step); when that is
  before the window too, the obs at t of another row with the same ball
  mask (the first such row in a random order); else the step is not
  negative. A step whose negative input would hold a masked-in ball with
  padded (all-zero) obs is never negative and keeps its clean input;
* align ``swap_fact``: in rows with a fact step, the fact code is replaced by
  the fact code of another fact row (derangement); only the fact step is
  negative.

Optional kinds (off by default; turning one on is a deviation from the
registered protocol): text ``byte_shuffle`` (the P bytes of the patch are
permuted), physics ``other_episode`` (obs of another row, i.e. another
episode, at t) and ``wrong_action`` (the action of another row at t). A
replaced step whose input equals the clean one is not counted as negative.
With several kinds, each replaced step picks one uniformly. The negative RNG
of optimizer step n (0-based) and stream s is
``numpy.random.default_rng([seed + 44, n, s])`` (s: text 0, phys 1, align
2), so negatives are a pure function of (seed, step, batch) and an exact
resume needs no extra RNG state; they consume no global RNG.

The negative rows start from the same carried state as the positive rows;
only the positive rows' final state is carried to the next chunk. At test
time the model runs the plain ``forward`` / ``step`` path, as every arm does.
The registered arm C sets ``model.plastic_eta = 0`` in its config (PREREG.md
section 2); the trainer refuses ``plastic_grad_through_F = True`` (gradient
through time).

HARD RULE (PREREG.md section 9, ``local_rules.check_hard_rule``): without
``--study`` the trainer refuses the ``s1`` config and seeds below 900; every
printed line starts with "[dev/smoke, not study]" and the manifest carries
that label. Without ``--seed`` the CLI uses seed 900 when the config's seed
is lower.

Run directory: the ``local_rules`` layout (``train_bp`` layout plus
``manifest["rule"] = "ff"``, ``manifest["rule_config"]`` = the ``FFConfig``,
"label", "study", "freeze_sha256", "batch_sha256", "peak_mem_mb";
``config.json`` = {"model", "train", "rule", "rule_config"}; checkpoints add
"rule", "rule_config" and "batch_sha256"). Each log record adds
``record["ff"]`` = {"terms": FF term per level, "blocks": block losses,
"stats": goodness of positive and negative steps, accuracy at theta and the
negative fraction per stream and level}. A config file may hold
{"preset", "model", "train", "rule": "ff", "rule_config": {FFConfig fields}}.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from . import local_rules as LR
from . import train_bp as TB
from .train_bp import TrainConfig, _autocast

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    import numpy as np
    import torch

    from ..model.config import ModelConfig
    from ..model.core import CoreState, MemoryBank
    from ..model.model import UnifiedModel

#: Name of this learning rule in manifests, configs and checkpoints.
RULE = "ff"

#: Offset of the negative-data seed from the run seed (PREREG.md section 5).
NEG_SEED_OFFSET = 44

#: Stream ids mixed into the negative RNG seed.
NEG_STREAM_IDS = {"text": 0, "phys": 1, "align": 2}

#: Negative kinds per stream; the first of each is the registered default.
TEXT_NEG_KINDS = ("swap_rows", "byte_shuffle")
PHYS_NEG_KINDS = ("future_state", "other_episode", "wrong_action")
ALIGN_NEG_KINDS = ("swap_fact",)

#: Re-exported from ``local_rules`` (PREREG.md sections 5 and 9).
DEV_LABEL = LR.DEV_LABEL
DEV_SEED_MIN = LR.DEV_SEED_MIN


# --------------------------------------------------------------------------- config

@dataclass
class FFConfig:
    """Hyperparameters of the Forward-Forward rule.

    ``theta``: goodness threshold (mean squared activity of the active units,
    dimensionless); ``rho``: probability that a step of a row is replaced by
    a negative; ``phys_delta_min`` / ``phys_delta_max``: range (inclusive,
    in simulator steps) of the "future_state" jump; ``text_neg``,
    ``phys_neg``, ``align_neg``: negative kinds per stream (see the module
    docstring; the registered protocol is the first kind of each).
    """

    theta: float = 2.0
    rho: float = 0.5
    phys_delta_min: int = 2
    phys_delta_max: int = 5
    text_neg: tuple[str, ...] = ("swap_rows",)
    phys_neg: tuple[str, ...] = ("future_state",)
    align_neg: tuple[str, ...] = ("swap_fact",)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FFConfig":
        """Inverse of ``to_dict``; unknown keys raise ValueError."""
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - names)
        if unknown:
            raise ValueError(f"unknown FFConfig field(s): {unknown}")
        kw = dict(d)
        for k in ("text_neg", "phys_neg", "align_neg"):
            if k in kw:
                v = kw[k]
                kw[k] = tuple(v.split(",")) if isinstance(v, str) else tuple(v)
        return cls(**kw).validate()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dict (tuples as lists)."""
        return {f.name: (list(getattr(self, f.name)) if isinstance(getattr(self, f.name), tuple)
                         else getattr(self, f.name)) for f in fields(self)}

    def registered(self) -> bool:
        """True when every negative kind is the registered one (PREREG.md section 2)."""
        return (tuple(self.text_neg) == TEXT_NEG_KINDS[:1] and tuple(self.phys_neg) == PHYS_NEG_KINDS[:1]
                and tuple(self.align_neg) == ALIGN_NEG_KINDS[:1]
                and (self.phys_delta_min, self.phys_delta_max) == (2, 5))

    def validate(self) -> "FFConfig":
        """Check ranges and kind names; return ``self``."""
        def need(cond: bool, msg: str) -> None:
            if not cond:
                raise ValueError(f"invalid FFConfig: {msg}")

        need(math.isfinite(float(self.theta)) and float(self.theta) > 0.0, "theta must be > 0")
        need(0.0 <= float(self.rho) <= 1.0, "rho must be in [0, 1]")
        need(1 <= int(self.phys_delta_min) <= int(self.phys_delta_max), "need 1 <= phys_delta_min <= phys_delta_max")
        for name, allowed in (("text_neg", TEXT_NEG_KINDS), ("phys_neg", PHYS_NEG_KINDS),
                              ("align_neg", ALIGN_NEG_KINDS)):
            kinds = tuple(getattr(self, name))
            need(len(kinds) >= 1, f"{name} needs at least one kind")
            need(len(set(kinds)) == len(kinds), f"{name} lists a kind twice")
            bad = [k for k in kinds if k not in allowed]
            need(not bad, f"{name}: unknown kind(s) {bad}; expected some of {allowed}")
        return self


# --------------------------------------------------------------------------- negatives

def _neg_rng(seed: int, step: int, stream: str) -> "np.random.Generator":
    """Dedicated negative RNG of (run seed, optimizer step, stream)."""
    import numpy as np

    return np.random.default_rng([int(seed) + NEG_SEED_OFFSET, int(step), NEG_STREAM_IDS[stream]])


def _derangement(rng: "np.random.Generator", n: int) -> "np.ndarray | None":
    """Random permutation of ``range(n)`` without fixed points (None when n < 2)."""
    import numpy as np

    if n < 2:
        return None
    while True:
        p = rng.permutation(n)
        if not bool(np.any(p == np.arange(n))):
            return p


def _same_mask_rows(mask: "np.ndarray", order: "np.ndarray") -> "np.ndarray":
    """Per row b: the first row r != b in ``order`` whose ball mask equals
    row b's (same balls present), or -1 when there is none. ``mask`` bool ``[B, N]``."""
    import numpy as np

    B = mask.shape[0]
    out = np.full(B, -1, dtype=np.int64)
    for b in range(B):
        for r in order:
            if int(r) != b and bool(np.array_equal(mask[int(r)], mask[b])):
                out[b] = int(r)
                break
    return out


def make_negatives(batch: dict[str, Any], fcfg: FFConfig, seed: int, step: int,
                   patch_bytes: int = 4) -> dict[str, Any]:
    """Negative data of one batch, deterministic in (seed, step, batch).

    batch: a mixed batch (CPU or device tensors, INTERFACES_S11.md section 3).
    Returns per stream present (tensors on the batch's device):

    * "text":  {"patches": long ``[B, T, P]`` input patches, "neg": bool ``[B, T]``}
    * "phys":  {"obs": float32 ``[B, T, N, 4]`` input obs (m, m/s),
                "actions": float32 ``[B, T, 3]``, "neg": bool ``[B, T]``}
    * "align": {"fact_code": float32 ``[B, K]``, "neg": bool ``[B, Ta + 1]``}
               (only the fact step at ``n_patches`` can be negative)

    "neg" marks the steps that were replaced and differ from the clean input.
    Step 0 is never negative, and no physics negative holds a masked-in ball
    with padded (all-zero) obs (see the module docstring for the fallback
    past the window). ``patch_bytes`` is P (``ModelConfig.patch_bytes``).
    """
    import numpy as np
    import torch

    out: dict[str, Any] = {}
    rho = float(fcfg.rho)
    if "text" in batch:
        tb = batch["text"]
        byts = tb["bytes"]
        dev = byts.device
        P = int(patch_bytes)
        B, nbytes = byts.shape
        T = nbytes // P - 1
        inp = byts[:, :T * P].reshape(B, T, P).cpu().numpy()
        rng = _neg_rng(seed, step, "text")
        sel = rng.random((B, T)) < rho
        sel[:, 0] = False
        kinds = tuple(fcfg.text_neg)
        choice = rng.integers(len(kinds), size=(B, T))
        perm = _derangement(rng, B)
        order = np.argsort(rng.random((B, T, P)), axis=-1, kind="stable")
        neg = inp.copy()
        for ki, kind in enumerate(kinds):
            m = sel & (choice == ki)
            if kind == "swap_rows":
                if perm is not None:
                    neg[m] = inp[perm][m]
            elif kind == "byte_shuffle":
                ident = (order == np.arange(P)).all(axis=-1, keepdims=True)
                o = np.where(ident, np.roll(order, 1, axis=-1), order)
                shuf = np.take_along_axis(inp, o, axis=-1)
                neg[m] = shuf[m]
        is_neg = sel & (neg != inp).any(axis=-1)
        out["text"] = {"patches": torch.from_numpy(neg).to(dev).long(), "neg": torch.from_numpy(is_neg).to(dev)}
    if "phys" in batch:
        pb = batch["phys"]
        dev = pb["obs"].device
        obs = pb["obs"].float().cpu().numpy()
        act = pb["actions"].float().cpu().numpy()
        B, T1 = obs.shape[:2]
        T = T1 - 1
        valid = pb["valid"].bool().cpu().numpy() if "valid" in pb else np.ones((B, T), dtype=bool)
        rng = _neg_rng(seed, step, "phys")
        sel = (rng.random((B, T)) < rho) & valid
        sel[:, 0] = False
        delta = rng.integers(int(fcfg.phys_delta_min), int(fcfg.phys_delta_max) + 1, size=(B, T))
        kinds = tuple(fcfg.phys_neg)
        choice = rng.integers(len(kinds), size=(B, T))
        perm = _derangement(rng, B)
        alt_order = rng.permutation(B)       # order in which same-mask rows are tried (fallback below)
        mask = pb["mask"].bool().cpu().numpy()
        same_mask = _same_mask_rows(mask, alt_order)
        obs_in = obs[:, :T].copy()
        neg_obs, neg_act = obs_in.copy(), act.copy()
        t_idx = np.broadcast_to(np.arange(T)[None, :], (B, T))
        b_idx = np.broadcast_to(np.arange(B)[:, None], (B, T))
        for ki, kind in enumerate(kinds):
            m = sel & (choice == ki)
            if kind == "future_state":
                fut = t_idx + delta
                inside = m & (fut <= T)
                neg_obs[inside] = obs[b_idx[inside], fut[inside]]
                # past the window: the same episode's obs at t - delta (a valid earlier step);
                # before the window as well: another row with the same ball mask at t; else no negative
                bwd = t_idx - delta
                back = m & (fut > T) & (bwd >= 0)
                back &= valid[b_idx, np.clip(bwd, 0, T - 1)]
                neg_obs[back] = obs_in[b_idx[back], bwd[back]]
                other = m & (fut > T) & ~back & (same_mask[:, None] >= 0)
                if other.any():
                    neg_obs[other] = obs_in[same_mask[b_idx[other]], t_idx[other]]
            elif kind == "other_episode":
                if perm is not None:
                    neg_obs[m] = obs_in[perm][m]
            elif kind == "wrong_action":
                if perm is not None:
                    neg_act[m] = act[perm][m]
        # never a negative with a masked-in ball whose obs is padding (all zero: a ball centred
        # in the box corner at rest, which no episode contains); such a step keeps its clean input
        padded = (mask[:, None, :] & (np.abs(neg_obs).sum(axis=-1) == 0)
                  & ~(np.abs(obs_in).sum(axis=-1) == 0)).any(axis=-1)
        if padded.any():
            neg_obs[padded] = obs_in[padded]
            neg_act[padded] = act[padded]
        changed = (neg_obs != obs_in).reshape(B, T, -1).any(axis=-1) | (neg_act != act).any(axis=-1)
        out["phys"] = {"obs": torch.from_numpy(neg_obs).to(dev), "actions": torch.from_numpy(neg_act).to(dev),
                       "neg": torch.from_numpy(sel & changed).to(dev)}
    if "align" in batch:
        ab = batch["align"]
        dev = ab["patches"].device
        B, Ta = ab["patches"].shape[:2]
        codes = ab["fact_code"].float().cpu().numpy() if "fact_code" in ab else None
        fm = (ab["fact_mask"].float().cpu().numpy() > 0.5) if "fact_mask" in ab else np.zeros(B, dtype=bool)
        n = ab["n_patches"].long().cpu().numpy()
        rng = _neg_rng(seed, step, "align")
        rows = np.nonzero(fm)[0]
        perm = _derangement(rng, len(rows))
        neg_codes = codes.copy() if codes is not None else np.zeros((B, 1), dtype=np.float32)
        is_neg = np.zeros((B, Ta + 1), dtype=bool)
        if perm is not None and codes is not None:
            neg_codes[rows] = codes[rows[perm]]
            changed = (neg_codes[rows] != codes[rows]).any(axis=-1)
            is_neg[rows[changed], n[rows[changed]]] = True
        out["align"] = {"fact_code": torch.from_numpy(neg_codes).to(dev), "neg": torch.from_numpy(is_neg).to(dev)}
    return out


# --------------------------------------------------------------------------- blocks

def ff_block_of(owner: str) -> str:
    """FF block of a ``local_rules.param_owner`` owner: "input" and "level0"
    -> "l0"; "level<l>" -> "l<l>"; "readout" and "head:*" -> "readout"."""
    if owner in ("input", "level0"):
        return "l0"
    if owner.startswith("level"):
        return "l" + owner[len("level"):]
    return "readout"


def ff_blocks(model: "UnifiedModel") -> dict[str, list[str]]:
    """Parameter names of every FF block (module docstring): {"l0": [...],
    "l1": [...], ..., "readout": [...]}. Every parameter is in exactly one
    block (built from ``local_rules.param_owner``)."""
    blocks: dict[str, list[str]] = {f"l{l}": [] for l in range(model.cfg.n_levels)}
    blocks["readout"] = []
    for name, _p in model.named_parameters():
        blocks[ff_block_of(LR.param_owner(name, model.cfg))].append(name)
    return blocks


# --------------------------------------------------------------------------- local pass

@dataclass
class FFCoreOut:
    """Result of ``ff_core_pass`` over T steps for R rows.

    y, z: L x ``[R, T, H]`` (y = LayerNorm(z); each with gradient to its own
    level's block only); goodness: L x ``[R, T]`` float32; pred / target /
    err: L x ``[R, T, Dl]`` (target detached); gates / probs: L x ``[R, T, M]``;
    surprise ``[R, T, L]``, col_err / moments ``[R, T, L, M]``;
    mem_weights ``[R, T, k]``, mem_top_sim ``[R, T]``; state: final
    ``CoreState`` (detached: h from the no-grad scan).
    """

    y: list[Any]
    z: list[Any]
    goodness: list[Any]
    pred: list[Any]
    target: list[Any]
    err: list[Any]
    gates: list[Any]
    probs: list[Any]
    surprise: Any
    col_err: Any
    moments: Any
    mem_weights: Any
    mem_top_sim: Any
    state: Any
    plastic_norm: list[Any] = field(default_factory=list)


def ff_core_pass(model: "UnifiedModel", x: "torch.Tensor", state: "CoreState",
                 memory: "MemoryBank | None") -> FFCoreOut:
    """Block-local pass of ``model.core`` over x ``[R, T, D]`` from ``state``.

    Same values as ``PredictiveCore.forward`` (up to float re-association of
    the one-step recompute; moment_gain 0), but every level's input is
    detached, ``h_{t-1}`` is a constant (taken from a no-grad scan) and the
    plastic F trajectory is detached: no gradient crosses a level or a time
    step. Level 0's input x keeps its gradient (encoders are in block l0).
    """
    import torch

    from ..model.core import CoreState, _hold_inactive, _no_autocast, linear_scan

    core = model.core
    cfg = core.cfg
    R, T, _ = x.shape
    dev = x.device
    C, k = cfg.column_width, cfg.top_k_columns
    ys, zs, goods, preds, tgts, errs, gates, probs = [], [], [], [], [], [], [], []
    surprises, cols, moms, pnorms, hT, FT = [], [], [], [], [], []
    mem_w = torch.zeros(R, T, cfg.memory_top_k, device=dev)
    mem_sim = torch.zeros(R, T, device=dev)
    u = x
    for l, level in enumerate(core.levels):
        tgt = (x if l == 0 else ys[l - 1]).detach()
        g = level.gates(u)
        h0 = state.h[l].float().detach()
        with torch.no_grad():
            hs = linear_scan(g["a"].detach(), g["v"].detach(), h0)
            hs = _hold_inactive(hs, h0, g["active"], C)
        h_prev = torch.cat([h0[:, None, :], hs[:, :-1]], dim=1)
        with _no_autocast(dev.type):
            h = g["a"] * h_prev + g["v"]
        pred = level.predict(h_prev)
        err = tgt.float() - pred
        s, col, mom, m = core._surprise(err, tgt, 0.0)
        z = h
        if level.plastic is not None:
            if level.plastic.grad_through_F:
                raise ValueError("Forward-Forward needs plastic_grad_through_F = False (no gradient through time)")
            post, F_new, pn = level.plastic(h, state.F[l].detach(), m, g["active"])
            z = z + post
            FT.append(F_new.detach())
        else:
            pn = torch.zeros(R, T, device=dev)
        if l == cfg.mem_level:
            r, info = core.reader(h, memory)
            z = z + r
            mem_w, mem_sim = info["weights"], info["top_sim"]
        y = level.norm(z).float()
        with _no_autocast(dev.type):
            act_h = g["active"].repeat_interleave(C, dim=-1).float()
            G = (z.float().pow(2) * act_h).sum(dim=-1) / float(k * C)
        ys.append(y), zs.append(z), goods.append(G), preds.append(pred), tgts.append(tgt), errs.append(err)
        gates.append(g["gates"]), probs.append(g["probs"])
        surprises.append(s), cols.append(col), moms.append(mom), pnorms.append(pn.detach())
        hT.append(hs[:, -1])
        u = torch.cat([y.detach(), err.detach()], dim=-1)
    new_state = CoreState(h=hT, F=FT, steps=state.steps.to(dev) + T)
    return FFCoreOut(y=ys, z=zs, goodness=goods, pred=preds, target=tgts, err=errs, gates=gates, probs=probs,
                     surprise=torch.stack(surprises, dim=2), col_err=torch.stack(cols, dim=2),
                     moments=torch.stack(moms, dim=2), mem_weights=mem_w, mem_top_sim=mem_sim,
                     state=new_state, plastic_norm=pnorms)


def _cat_state(st: "CoreState") -> "CoreState":
    """State for [positive rows; negative rows] (every row duplicated)."""
    import torch

    from ..model.core import CoreState

    return CoreState(h=[torch.cat([t, t]) for t in st.h], F=[torch.cat([t, t]) for t in st.F],
                     steps=torch.cat([st.steps, st.steps]))


def _rows(out: FFCoreOut, sl: slice) -> FFCoreOut:
    """Row slice of every per-row tensor of ``out``, its state included."""
    from ..model.core import CoreState

    st = out.state
    state = CoreState(h=[t[sl] for t in st.h], F=[t[sl] for t in st.F], steps=st.steps[sl])
    return FFCoreOut(y=[t[sl] for t in out.y], z=[t[sl] for t in out.z], goodness=[t[sl] for t in out.goodness],
                     pred=[t[sl] for t in out.pred], target=[t[sl] for t in out.target],
                     err=[t[sl] for t in out.err], gates=[t[sl] for t in out.gates],
                     probs=[t[sl] for t in out.probs], surprise=out.surprise[sl], col_err=out.col_err[sl],
                     moments=out.moments[sl], mem_weights=out.mem_weights[sl], mem_top_sim=out.mem_top_sim[sl],
                     state=state, plastic_norm=[t[sl] for t in out.plastic_norm])


@dataclass
class FFOutput:
    """Result of ``ff_forward``.

    loss: sum of the block losses (float32 scalar; its gradient is the local
    update of every block); block_losses: {"l0", .., "readout"} scalars with
    gradient; losses: the S1.1 terms (``losses.LOSS_KEYS`` of the streams
    present, unweighted, detached, comparable with arm A); ff: floats, filled
    only with ``with_diagnostics`` {"ff/l<l>": FF term of level l,
    "<stream>/g_pos/l<l>", "<stream>/g_neg/l<l>" (mean goodness of the
    positive / negative steps), "<stream>/ff_acc/l<l>" (share of steps on the
    right side of theta), "<stream>/neg_frac"}; diagnostics: as
    ``ModelOutput.diagnostics``; state: new carried state per stateful stream
    (detached); moments: per stream bool ``[B, T, L, M]``.
    """

    loss: Any
    block_losses: dict[str, Any]
    losses: dict[str, Any]
    ff: dict[str, float]
    diagnostics: dict[str, float]
    state: dict[str, Any]
    moments: dict[str, Any]


def _ff_term(G: "torch.Tensor", pos: "torch.Tensor", neg: "torch.Tensor", theta: float) -> "torch.Tensor":
    """``mean_pos softplus(theta - G) + mean_neg softplus(G - theta)`` (float32;
    an empty set contributes 0)."""
    import torch

    from ..model.losses import _masked_mean

    with torch.autocast(device_type=G.device.type, enabled=False):
        G = G.float()
        sp = torch.nn.functional.softplus
        return _masked_mean(sp(theta - G), pos) + _masked_mean(sp(G - theta), neg)


def _stream_ff(model: "UnifiedModel", stream: str, x: "torch.Tensor", x_neg: "torch.Tensor",
               st: "CoreState", memory: Any, valid: "torch.Tensor", lat_valid: "torch.Tensor",
               neg: "torch.Tensor", fcfg: FFConfig, ff: dict[str, float],
               diag: dict[str, float], with_diagnostics: bool,
               pos: "torch.Tensor | None" = None) -> tuple[FFCoreOut, dict[str, Any]]:
    """Batched positive+negative local pass of one stream and its per-level
    local terms: {"ff": [L], "lat": [L], "vc": [L + 1] (x first), "bal": [L]}.

    ``pos`` (bool ``[B, T]``, default ``valid``) is the set of positive steps
    of the FF term; ``neg`` the negative steps. The align stream passes the
    clean fact steps as ``pos`` so that its FF term contrasts fact steps
    with fact steps (positives and negatives of one modality). The other
    local terms (latent, vc, balance) always use every valid step."""
    import torch

    from ..model import losses as LS

    cfg = model.cfg
    B = x.shape[0]
    both = ff_core_pass(model, torch.cat([x, x_neg]), _cat_state(st), memory)
    pos_out = _rows(both, slice(0, B))
    neg = neg & valid
    pos = valid if pos is None else (pos & valid)
    terms: dict[str, list[Any]] = {"ff": [], "lat": [], "vc": [LS.vc_loss(x[valid], cfg.vc_gamma, cfg.vc_cov_weight)],
                                   "bal": []}
    for l in range(cfg.n_levels):
        G = both.goodness[l]
        Gp, Gn = G[:B], G[B:]
        terms["ff"].append(_ff_term(torch.cat([Gp, Gn]), torch.cat([pos, torch.zeros_like(pos)]),
                                    torch.cat([torch.zeros_like(neg), neg]), float(fcfg.theta)))
        terms["lat"].append(LS.latent_mse([pos_out.pred[l]], [pos_out.target[l]], lat_valid))
        terms["vc"].append(LS.vc_loss(pos_out.y[l][valid], cfg.vc_gamma, cfg.vc_cov_weight))
        terms["bal"].append(LS.router_balance(pos_out.probs[l], pos_out.gates[l], valid))
        if with_diagnostics:
            with torch.no_grad():
                gp, gn = Gp.detach()[pos], Gn.detach()[neg]
                th = float(fcfg.theta)
                ff[f"{stream}/g_pos/l{l}"] = float(gp.mean()) if gp.numel() else float("nan")
                ff[f"{stream}/g_neg/l{l}"] = float(gn.mean()) if gn.numel() else float("nan")
                right = float((gp > th).float().sum() + (gn < th).float().sum())
                ff[f"{stream}/ff_acc/l{l}"] = right / max(1, gp.numel() + gn.numel())
    if with_diagnostics:
        ff[f"{stream}/neg_frac"] = float(neg.float().sum()) / max(1.0, float(pos.float().sum()))
        _diagnostics(model, stream, x, pos_out, valid, lat_valid, diag)
    return pos_out, terms


def _diagnostics(model: "UnifiedModel", stream: str, x: "torch.Tensor", out: FFCoreOut, valid: "torch.Tensor",
                 lat_valid: "torch.Tensor", diag: dict[str, float]) -> None:
    """The S1.1 per-level diagnostics (INTERFACES_S11.md section 5) of the positive rows."""
    import torch

    from ..model import losses as LS

    cfg = model.cfg
    with torch.no_grad():
        for l in range(cfg.n_levels):
            p = out.probs[l][valid]
            sel = (out.gates[l][valid] > 0).float()
            diag[f"{stream}/router_entropy/l{l}"] = float((-(p * p.clamp_min(1e-12).log()).sum(dim=-1)).mean()) \
                if p.numel() else 0.0
            diag[f"{stream}/column_usage_max/l{l}"] = (
                float((sel.sum(dim=0) / sel.sum()).max()) if sel.numel() and float(sel.sum()) > 0 else 0.0)
            mv = out.moments[:, :, l][valid]
            diag[f"{stream}/moment_rate/l{l}"] = float(mv.float().mean()) if mv.numel() else 0.0
            sv = out.surprise[:, :, l][valid]
            diag[f"{stream}/surprise/l{l}"] = float(sv.float().mean()) if sv.numel() else 0.0
            diag[f"{stream}/latent_mse/l{l}"] = float(LS.latent_mse([out.pred[l]], [out.target[l]], lat_valid))
            diag[f"{stream}/plastic_F_norm/l{l}"] = (
                float(out.state.F[l].flatten(-2).norm(dim=-1).mean()) if out.state.F else 0.0)
            yv = out.y[l][valid]
            diag[f"{stream}/y_std_min/l{l}"] = float(yv.std(dim=0).min()) if yv.shape[0] >= 2 else 0.0
        if stream != "phys":
            w = out.mem_weights[valid]
            tsim = out.mem_top_sim[valid]
            diag[f"{stream}/mem_top_sim"] = float(tsim.mean()) if tsim.numel() else 0.0
            diag[f"{stream}/mem_weight_entropy"] = (
                float((-(w * w.clamp_min(1e-12).log()).sum(dim=-1)).mean()) if w.numel() else 0.0)


def ff_forward(model: "UnifiedModel", batch: dict[str, Any], negatives: dict[str, Any],
               fcfg: FFConfig, state: dict[str, Any] | None = None, memory: Any = None,
               with_diagnostics: bool = True) -> FFOutput:
    """Local losses of one mixed batch under the Forward-Forward rule.

    batch: INTERFACES_S11.md section 3 (on the model's device); negatives:
    ``make_negatives(batch, ...)`` on the same device; state: carried
    ``CoreState`` per stateful stream (rows with ``reset`` are zeroed);
    memory: the training ``MemoryBank`` (text and align read it, physics
    does not). See the module docstring for the blocks and their losses.
    """
    import torch

    from ..model import losses as LS
    from ..model.core import CoreState

    cfg = model.cfg
    dev = model.device
    state = state or {}
    P = cfg.patch_bytes
    Lv = cfg.n_levels
    parts: dict[str, Any] = {}
    ff: dict[str, float] = {}
    diag: dict[str, float] = {}
    new_state: dict[str, CoreState] = {}
    moments: dict[str, Any] = {}
    stream_terms: list[dict[str, Any]] = []

    if "text" in batch:
        tb = batch["text"]
        byts = tb["bytes"].to(dev).long()
        B, nbytes = byts.shape
        if nbytes % P or nbytes < 2 * P:
            raise ValueError(f"text bytes length {nbytes} must be (T+1)*P with T >= 1, P={P}")
        T = nbytes // P - 1
        inp = byts[:, :T * P].reshape(B, T, P)
        tgt = byts[:, P:].reshape(B, T, P)
        st = model._prep_state(state.get("text"), B, tb.get("reset"))
        x = model._text_x(inp)
        x_neg = model._text_x(negatives["text"]["patches"].to(dev).long())
        valid = torch.ones(B, T, dtype=torch.bool, device=dev)
        lat_valid = valid.clone()
        lat_valid[:, 0] = st.steps > 0
        out, terms = _stream_ff(model, "text", x, x_neg, st, memory, valid, lat_valid,
                                negatives["text"]["neg"].to(dev).bool(), fcfg, ff, diag, with_diagnostics)
        readout = model.core._readout([y.detach() for y in out.y])
        logits = model.byte_head(readout, tgt)
        parts["byte_ce"] = LS.byte_ce(logits, tgt)
        stream_terms.append(terms)
        if with_diagnostics:
            diag["text/bpb"] = float(parts["byte_ce"].detach()) / math.log(2.0)
        new_state["text"] = out.state
        moments["text"] = out.moments.detach()

    if "phys" in batch:
        pb = batch["phys"]
        obs = pb["obs"].to(dev).float()
        mask = pb["mask"].to(dev).bool()
        params = {k: v.to(dev) for k, v in pb["params"].items()}
        actions = pb["actions"].to(dev).float()
        B, T1 = obs.shape[:2]
        T = T1 - 1
        valid = pb.get("valid")
        valid = torch.ones(B, T, dtype=torch.bool, device=dev) if valid is None else valid.to(dev).bool()
        st = model._prep_state(state.get("phys"), B, pb.get("reset"))
        obs_in = obs[:, :T]
        x, feats = model._phys_x(obs_in, actions, mask, params)
        x_neg, _ = model._phys_x(negatives["phys"]["obs"].to(dev).float(),
                                 negatives["phys"]["actions"].to(dev).float(), mask, params)
        lat_valid = valid.clone()
        lat_valid[:, 0] &= st.steps > 0
        out, terms = _stream_ff(model, "phys", x, x_neg, st, None, valid, lat_valid,
                                negatives["phys"]["neg"].to(dev).bool(), fcfg, ff, diag, with_diagnostics)
        readout = model.core._readout([y.detach() for y in out.y])
        pred_next = model.phys_dec(readout, obs_in, mask, params, ball_features=feats.detach())
        parts["phys"] = LS.phys_obs_mse(pred_next, obs[:, 1:], mask, tuple(cfg.phys_obs_scale), valid)
        vt = pb.get("value_target")
        if vt is not None:
            parts["value"] = LS.value_mse(model.value_head(readout), vt.to(dev).float(), valid)
        stream_terms.append(terms)
        if with_diagnostics:
            with torch.no_grad():
                w = (mask[:, None, :] & valid[:, :, None])
                d = (pred_next - obs[:, 1:]).float()
                pos_se = d[..., 0:2].pow(2).sum(dim=-1)[w]
                vel_se = d[..., 2:4].pow(2).sum(dim=-1)[w]
                diag["phys/pos_rmse_m"] = math.sqrt(float(pos_se.mean())) if pos_se.numel() else 0.0
                diag["phys/vel_rmse_mps"] = math.sqrt(float(vel_se.mean())) if vel_se.numel() else 0.0
                diag["phys/value_rmse_m"] = math.sqrt(float(parts["value"].detach())) if "value" in parts else 0.0
        new_state["phys"] = out.state
        moments["phys"] = out.moments.detach()

    if "align" in batch:
        ab = batch["align"]
        patches = ab["patches"].to(dev).long()
        n = ab["n_patches"].to(dev).long()
        B, Ta, _ = patches.shape
        x = model._text_x(patches)
        fm = ab.get("fact_mask")
        fm = torch.zeros(B, dtype=torch.bool, device=dev) if fm is None else fm.to(dev).float() > 0.5
        x_neg = x
        neg = torch.zeros(B, Ta, dtype=torch.bool, device=dev)
        fact_pos = torch.zeros(B, Ta, dtype=torch.bool, device=dev)
        if bool(fm.any()):
            pad = torch.zeros_like(x[:, :1])
            at = (torch.arange(Ta + 1, device=dev)[None, :] == n[:, None]) & fm[:, None]
            fe = model._fact_x(ab["fact_code"].to(dev).float())
            fe_neg = model._fact_x(negatives["align"]["fact_code"].to(dev).float())
            x_neg = torch.where(at[..., None], fe_neg[:, None, :].to(x.dtype), torch.cat([x, pad], dim=1))
            x = torch.where(at[..., None], fe[:, None, :].to(x.dtype), torch.cat([x, pad], dim=1))
            neg = negatives["align"]["neg"].to(dev).bool()
            fact_pos = at
        T = x.shape[1]
        seq_len = n + fm.long()
        t_idx = torch.arange(T, device=dev)[None, :]
        valid = t_idx < seq_len[:, None]
        lat_valid = valid & (t_idx >= 1)
        st = model.init_state(B, dev)
        out, terms = _stream_ff(model, "align", x, x_neg, st, memory, valid, lat_valid, neg[:, :T],
                                fcfg, ff, diag, with_diagnostics, pos=fact_pos[:, :T])
        readout = model.core._readout([y.detach() for y in out.y])
        rep = readout[torch.arange(B, device=dev), (n - 1).clamp_min(0)]
        codes = model.binding_head(rep)
        targets = {s: ab[f"{s}_code"].to(dev).float() for s in codes if f"{s}_code" in ab}
        weight = {"o": ab["o_mask"].to(dev).float()} if "o_mask" in ab else {}
        parts["bind"] = LS.binding_cosine(codes, targets, weight)
        stream_terms.append(terms)
        if with_diagnostics:
            with torch.no_grad():
                for s, tgt_code in targets.items():
                    cos = torch.nn.functional.cosine_similarity(codes[s].float(), tgt_code, dim=-1)
                    if s == "o" and "o" in weight:
                        sel = cos[weight["o"] > 0.5]
                        diag["align/bind_cos_o"] = float(sel.mean()) if sel.numel() else 0.0
                    else:
                        diag[f"align/bind_cos_{s}"] = float(cos.mean()) if cos.numel() else 0.0
        moments["align"] = out.moments.detach()

    if not stream_terms:
        raise ValueError("batch holds none of the streams 'text', 'phys', 'align'")
    ns = float(len(stream_terms))
    blocks: dict[str, Any] = {}
    for l in range(Lv):
        ff_l = sum(t["ff"][l] for t in stream_terms) / ns
        local = (float(cfg.lambda_lat) * sum(t["lat"][l] for t in stream_terms)
                 + float(cfg.lambda_vc) / (Lv + 1) * sum(t["vc"][l + 1] for t in stream_terms)
                 + float(cfg.lambda_bal) * sum(t["bal"][l] for t in stream_terms)) / ns
        if l == 0:
            local = local + float(cfg.lambda_vc) / (Lv + 1) * sum(t["vc"][0] for t in stream_terms) / ns
        blocks[f"l{l}"] = ff_l + local
        if with_diagnostics:
            ff[f"ff/l{l}"] = float(ff_l.detach())
    blocks["readout"] = LS.total_loss({k: v for k, v in parts.items() if k in ("byte_ce", "phys", "value", "bind")},
                                      cfg)
    parts["latent"] = torch.stack([sum(t["lat"]) for t in stream_terms]).mean()
    parts["vc"] = torch.stack([torch.stack(t["vc"]).mean() for t in stream_terms]).mean()
    parts["bal"] = torch.stack([sum(t["bal"]) for t in stream_terms]).mean()
    loss = sum(blocks.values())
    losses = {k: v.detach() for k, v in parts.items()}
    return FFOutput(loss=loss, block_losses=blocks, losses=losses, ff=ff, diagnostics=diag, state=new_state,
                    moments=moments)


# --------------------------------------------------------------------------- rule step

def ff_step(ctx: "LR.StepContext", batch: dict[str, Any], carry: dict[str, Any] | None,
            with_diagnostics: bool) -> "LR.StepResult":
    """One FF update for ``local_rules.run_rule_training``.

    Builds the negatives of ``batch`` (seed ``ctx.tcfg.seed + 44``, step
    ``ctx.step``), runs ``ff_forward`` (fp16 autocast when ``ctx.amp_on``)
    and backpropagates the sum of the block losses (through ``ctx.scaler``
    when there is one), leaving the local update in ``param.grad``. A
    non-finite loss is returned without a backward pass (the loop stops the
    run as crashed).
    """
    import torch

    fcfg = FFConfig.from_dict(dict(ctx.rule_config))
    model = ctx.model
    negs = make_negatives(batch, fcfg, int(ctx.tcfg.seed), int(ctx.step), patch_bytes=model.cfg.patch_bytes)
    with _autocast(ctx.device, ctx.amp_on):
        res = ff_forward(model, batch, negs, fcfg, state=carry, memory=ctx.bank, with_diagnostics=with_diagnostics)
    loss = res.loss
    if bool(torch.isfinite(loss.detach())):
        if ctx.scaler is not None:
            ctx.scaler.scale(loss).backward()
        else:
            loss.backward()
    extra: dict[str, Any] = {}
    if with_diagnostics:
        extra = {"terms": {k: v for k, v in res.ff.items() if k.startswith("ff/")},
                 "blocks": {k: float(v.detach()) for k, v in res.block_losses.items()},
                 "stats": {k: v for k, v in res.ff.items() if not k.startswith("ff/")}}
    return LR.StepResult(loss=loss.detach(), losses=dict(res.losses), diagnostics=res.diagnostics,
                         state=res.state, moments=res.moments, extra=extra)


# --------------------------------------------------------------------------- training

def train(mcfg: "ModelConfig", tcfg: TrainConfig, data_dir: str | Path, out_dir: str | Path,
          fcfg: FFConfig | None = None, device: str = "cpu", resume: str | None = None,
          argv: Sequence[str] | None = None, stop_after: int | None = None, verbose: bool = True,
          branch: str | None = None, study: bool = False, freeze_path: str | Path | None = None,
          micro_batches: int = 1) -> dict[str, Any]:
    """Run Forward-Forward training (``local_rules.run_rule_training`` with
    ``ff_step``). Same contract as ``train_bp.train``; the summary adds
    "label" and "rule". ``fcfg`` defaults to the checkpoint's rule config on
    resume, else to ``FFConfig()``. The HARD RULE is checked before anything
    is written (``local_rules.check_hard_rule``).
    """
    mcfg.validate()
    if mcfg.plastic_grad_through_F:
        raise ValueError("Forward-Forward needs plastic_grad_through_F = False (no gradient through time)")
    if fcfg is None and resume is not None:
        path = TB._resolve_resume(resume, Path(out_dir))
        if path is not None and path.exists():
            fcfg = FFConfig.from_dict(dict(TB._load_payload(path).get("rule_config") or {}))
    fcfg = (fcfg or FFConfig()).validate()
    LR.check_hard_rule(mcfg, tcfg, study=study, freeze_path=freeze_path)
    if verbose and not fcfg.registered():
        print(("" if study else f"[{DEV_LABEL}] ")
              + f"note: FF negatives differ from the registered kinds (PREREG.md section 2): {fcfg.to_dict()}")
    summary = LR.run_rule_training(RULE, fcfg.to_dict(), ff_step, mcfg, tcfg, data_dir, out_dir, device=device,
                                   resume=resume, argv=argv, stop_after=stop_after, verbose=verbose,
                                   branch=branch, study=study, use_scaler=True, freeze_path=freeze_path,
                                   micro_batches=micro_batches)
    summary["rule"] = RULE
    return summary


# --------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    """Argument parser: the ``train_bp`` options and --study
    (``local_rules.add_common_cli_args``) plus --theta and --rho."""
    p = argparse.ArgumentParser(prog="python -m ucm.train.train_ff",
                                description="Train the unified model with the Forward-Forward rule (S1 arm C).")
    LR.add_common_cli_args(p)
    p.add_argument("--theta", type=float, default=None, help="goodness threshold (overrides the config)")
    p.add_argument("--rho", type=float, default=None,
                   help="probability that a step is replaced by a negative (overrides the config)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 on completion, 130 when interrupted and 2
    on a usage error (a HARD RULE refusal included)."""
    args = build_parser().parse_args(argv)
    try:
        mcfg, tcfg, rule_cfg, resume_path = LR.resolve_cli_configs(args, RULE)
        fcfg = FFConfig.from_dict(rule_cfg)
        if resume_path is not None:
            if args.theta is not None or args.rho is not None:
                print("note: --theta and --rho are ignored on resume (the checkpoint's rule config is used)")
        else:
            if args.seed is None and not args.study and tcfg.seed < DEV_SEED_MIN:
                print(f"[{DEV_LABEL}] note: config seed {tcfg.seed} is not a dev seed; using {DEV_SEED_MIN}")
                tcfg.seed = DEV_SEED_MIN
            if args.theta is not None:
                fcfg.theta = float(args.theta)
            if args.rho is not None:
                fcfg.rho = float(args.rho)
            fcfg.validate()
        LR.check_hard_rule(mcfg, tcfg, study=args.study)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    cmd = ["python", "-m", "ucm.train.train_ff", *(list(argv) if argv is not None else sys.argv[1:])]
    summary = train(mcfg, tcfg, args.data, args.out, fcfg=fcfg, device=args.device,
                    resume=str(resume_path) if resume_path is not None else None, argv=cmd,
                    branch=args.branch, study=args.study)
    return 0 if summary["status"] == "completed" else 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
