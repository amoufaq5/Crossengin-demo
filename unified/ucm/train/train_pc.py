"""Arm B of the S1 study: predictive coding (PC) with local updates (owner: PC).

Usage (development: ``tiny`` / ``smoke`` presets and dev seeds >= 900 only;
every printed line and the manifest carry the label "dev/smoke, not study")::

    python -m ucm.train.train_pc --config smoke --data /path/to/ucm_data --out runs/dev-pc-smoke \\
        --seed 900 [--steps 300] [--inference-iters 8] [--state-lr 0.1] [--step-control backtrack|fixed] \\
        [--device cpu|cuda] [--resume [PATH]] [--branch NAME] [--amp] [--log-every 10] [--ckpt-every 100]

Same flags, data, split guard, run directory, checkpoints, exact resume,
branches, Ctrl-C / crash handling and manifest as ``ucm.train.train_bp``
(the loop is ``local_rules.run_rule_training``), plus ``--inference-iters``
(``n_inf`` of PREREG.md), ``--state-lr`` (``gamma_inf``) and
``--step-control``. A config file may add ``"rule": "pc"`` and
``"rule_config": {"inference_iters": ..., "state_lr": ..., "step_control":
...}``; the flags override it. ``config.json`` and the manifest
record ``"rule": "pc"`` and the rule config. Checkpoints are ordinary
``UnifiedModel`` checkpoints (plus the keys "rule", "rule_config"), so
``ucm.eval.run`` evaluates them with the plain forward pass: at test time no
target is clamped and the forward values are the PC equilibrium.

The rule (PREREG.md section 2, "B: predictive coding"; Whittington & Bogacz
2017, Millidge, Tschantz & Buckley 2020-22: discriminative PC on the forward
graph):

* **Value nodes** per position t of a chunk and per stream: the encoded
  input ``x_t``, the output ``y^l_t`` of every level, the readout ``r_t``.
  Everything else (gates, router weights, h, the plastic output, the memory
  read, and the errors ``err^l`` that feed level l+1) is recomputed from the
  current node values inside the module that uses it.
* **Time locality.** The previous-step state of each position (``h^l_{t-1}``,
  the fast weights ``F^l_{t-1}``, and so ``pred^l_t = TD_l(h^l_{t-1})``) is
  held at its forward-pass value. Given those constants a level is an
  element-wise function of its input at t (``h_t = a(u_t) h_{t-1} + v(u_t)``),
  so no gradient crosses a time step and the energy needs no scan.
* **Energy** (float32, autocast off), per stream s with normaliser ``n_s``::

      E = sum_s 1/n_s sum_{valid t} sum_n 1/2 ||v_n,t - f_n(parents)||^2       node errors
        + lambda_byte byte_ce(head(r)) + lambda_phys phys + lambda_val value
        + lambda_bind bind                                                    clamped targets
        + (lambda_vc vc + lambda_bal bal [+ lambda_lat latent]) / n_streams   level-local S1.1 terms

  ``f_x`` = encoders + modality embedding on the data, ``f_l`` = level l on
  ``u^l`` (``x`` for l = 0, ``[y^{l-1}, tgt^{l-1} - pred^{l-1}]`` above),
  ``f_r`` = readout on all ``y``. ``vc`` is taken on each module's own output
  ``f_n(parents)`` (x and every y: mean over the L+1, as in S1.1), ``bal`` on
  each level's router, ``latent`` is each ``TD_l``'s next-latent MSE against
  the stop-gradient target node. ``n_s`` is the unit the stream's head loss
  averages over: positions for text (B*T) and physics (valid steps), rows
  for align (B; the binding loss is one per row). At the forward values
  every node error is ~0 and E equals the S1.1 objective (tested).
* **Inference:** ``inference_iters`` steps of ``v <- v - gamma * n_s *
  dE/dv`` for all nodes of all streams jointly, in parallel over positions
  (``n_s`` makes the step per sample: the own error term has unit
  curvature). ``dE/dv`` uses the vector-Jacobian products of the modules
  that take v as a parent; this is ``torch.autograd.grad`` with respect to
  the node tensors only, so no parameter accumulates a gradient during
  inference. The latent terms have stop-gradient targets and no node in
  their prediction, so they do not move nodes and are left out of the
  inference energy (the logged energy trace is that inference energy).
  ``gamma`` = ``state_lr`` with ``step_control="fixed"`` (the literal rule).
  The default ``step_control="backtrack"`` starts every position at
  ``state_lr`` and halves a position's step when its energy would rise
  (the update is then not applied there): the energy is separable over
  positions because the previous state is held, and the LayerNorms of a
  level make the Jacobians large where activity is small, so the fixed
  step diverges at the registered values 0.05 and 0.2 (see ``PCConfig``).
  The trace then decreases monotonically up to the small batch coupling of
  vc and bal (tested).
* **Weight update:** after inference the nodes are detached leaves and every
  energy term involves the parameters of exactly one module (owners in
  ``local_rules.param_owner``: input, level<l> (+ memory reader at
  ``mem_level``), readout, one per head). The gradient of E with respect to
  a parameter is therefore the gradient of its own module's terms, its
  parents detached: ``-(v_n - f_n) df_n/dtheta`` for a node term (local error
  times presynaptic activity, through the module's own Jacobian) plus its
  own head or level-local terms. Autograd runs only inside one module's
  computation for one position (tested with hooks: no parameter receives a
  gradient from another module's term). The update goes to the shared AdamW
  with the global-norm clip, as in A.
* **Carried state:** the forward-pass state (before inference and update) is
  carried to the next chunk, detached, as in A.
* **Precision:** with ``--amp`` (CUDA) the forward pass that gives the held
  constants (``h_prev``, ``F_prev``, ``pred``), the carried state and the
  moments runs under fp16 autocast like A. The initial node values are then
  recomputed from those constants by the energy's own float32 functions
  (``chained_nodes``), so every initial node error is ~0 and not fp16
  rounding noise. The energies, inference and weight gradients run in
  float32, so no GradScaler is used.
* **Memory candidates (PREREG.md Amendment 5).** Within one training step
  every read of the memory after the first scores only cached candidates.
  ``chained_nodes`` computes, per stream and query position, the top
  ``MemoryReader.candidate_m()`` (M = 64) bank rows of the read at the
  forward values (the float32 query at ``mem_level``; the Amendment 4 fp16
  pre-search where a read uses it, i.e. on CUDA, else the exact float32
  top M; ties to the lower entry id) and stores them in ``PCStream.cand``.
  Every later read of that step (each inference iteration, each
  backtracking check, the weight-gradient energy) scores only those M rows
  exactly in float32 and keeps the top k with the same tie rule; weights,
  r, ids, top_sim and gradients are computed as before from the selected
  rows. No gradient flows through the selection. The forward pass of
  ``core_forward_pc`` (held constants, carried state) keeps the full
  search, and so do arms A, C, D and B's evaluation (the plain forward
  pass). ``pc_forward(..., memory_candidates=False)`` restores the full
  search at every read (tests and the drift measurement). The drift
  monitor (``CandidateDriftMonitor``; log steps only, every memory
  stream) checks every candidate read of the step against a full search
  at the same query, without gradient, RNG or state change, and the
  counts go to the log record (``extra["memory_candidates"]``) and the
  manifest; it never changes training.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

import torch

from ..model import losses as Lo
from ..model.core import (CoreOutput, CoreState, MemoryBank, PredictiveCore, _f_update, _hold_inactive, _no_autocast,
                          _slow, linear_scan)
from ..model.encoders import MODALITY_FACT, MODALITY_TEXT  # noqa: F401 - documented stream modalities
from . import local_rules as LR
from . import train_bp as TB

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    from ..model.config import ModelConfig
    from ..model.model import UnifiedModel

#: Rule name recorded in config.json, the manifest and checkpoints.
RULE = "pc"

#: Values of ``PCConfig.step_control``.
STEP_CONTROLS = ("backtrack", "fixed")


@dataclass
class PCConfig:
    """Hyperparameters of the PC rule (PREREG.md names in brackets).

    inference_iters [n_inf]: inference steps per training window (>= 0).
    state_lr [gamma_inf]: step size of the node update (per-sample units, > 0).
    step_control: "backtrack" (default) or "fixed". "fixed" applies
        ``v <- v - state_lr * n_s * dE/dv`` at every position as it is.
        "backtrack" applies the same update but checks it per position: the
        energy is a sum of independent per-position energies (the previous
        state is held, so a position's nodes enter only that position's
        terms, apart from the batch statistics of vc and bal), and a
        position whose energy would rise keeps its values and halves its
        own step for the rest of the window. Every step is therefore
        ``v <- v - gamma_p * n_s * dE/dv`` with ``gamma_p <= state_lr``.
        Reason: the two LayerNorms of a level make the Jacobian of ``f_l``
        large where the activity is small (largest squared singular value
        about 400-1800 at init on the ``tiny`` preset), so a fixed step of
        0.05 or 0.2 diverges there; plain gradient descent on E is only
        stable below 2 / (largest curvature).
    """

    inference_iters: int = 8
    state_lr: float = 0.1
    step_control: str = "backtrack"

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "PCConfig":
        """Inverse of ``to_dict``; unknown keys raise ValueError."""
        d = dict(d or {})
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - names)
        if unknown:
            raise ValueError(f"unknown PC rule_config field(s): {unknown}; expected {sorted(names)}")
        return cls(**d).validate()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dict."""
        return {"inference_iters": int(self.inference_iters), "state_lr": float(self.state_lr),
                "step_control": str(self.step_control)}

    def validate(self) -> "PCConfig":
        """Check ranges and return ``self``."""
        if int(self.inference_iters) < 0 or int(self.inference_iters) != self.inference_iters:
            raise ValueError("invalid PCConfig: inference_iters must be an integer >= 0")
        if not (math.isfinite(float(self.state_lr)) and float(self.state_lr) > 0.0):
            raise ValueError("invalid PCConfig: state_lr must be > 0")
        if self.step_control not in STEP_CONTROLS:
            raise ValueError(f"invalid PCConfig: step_control must be one of {STEP_CONTROLS}")
        self.inference_iters = int(self.inference_iters)
        self.state_lr = float(self.state_lr)
        return self


# --------------------------------------------------------------------------- forward (initial node values)

@dataclass
class PCStream:
    """Constants and initial node values of one stream of one window.

    name: "text" | "phys" | "align"; norm: ``n_s`` (float); valid,
    lat_valid: bool ``[B, T]``; nodes: {"x": [B,T,D], "y0".."y{L-1}":
    [B,T,H], "r": [B,T,D]} float32 forward values (detached); h_prev: L x
    ``[B,T,H]`` held previous states; pred: L x ``[B,T,Dl]`` held
    ``TD_l(h_prev)``; F_prev: L x (``[B,T,M,C,C]`` or None when F is 0);
    memory: bank read by ``mem_level`` (None for physics); data: inputs and
    targets of the stream's encoder and heads; out: the ``CoreOutput`` of the
    forward pass (state, moments, losses at the forward values); glob: the
    whole-batch head denominators of a micro-batch (contingency K2,
    ``ucm.train.micro.set_global_pc_norms``; empty without micro-batching).
    cand_on: the step's reads after the first reuse memory candidates
    (PREREG.md Amendment 5); cand: those candidates, bank rows ``[B, T, Mc]``
    (set by ``chained_nodes``; None before it, without a bank and with
    ``cand_on`` False); drift: a ``CandidateDriftMonitor`` that checks every
    candidate read of the stream (log steps), else None.
    """

    name: str
    norm: float
    valid: torch.Tensor
    lat_valid: torch.Tensor
    nodes: dict[str, torch.Tensor]
    h_prev: list[torch.Tensor]
    pred: list[torch.Tensor]
    F_prev: list[torch.Tensor | None]
    memory: MemoryBank | None
    data: dict[str, Any]
    out: CoreOutput
    glob: dict[str, Any] = field(default_factory=dict)
    cand: torch.Tensor | None = None
    cand_on: bool = False
    drift: "CandidateDriftMonitor | None" = None


class CandidateDriftMonitor:
    """Counts of the candidate reads of one stream in one step (PREREG.md Amendment 5; monitoring only).

    Every read that uses cached candidates also runs ``MemoryReader.candidate_drift`` at the same query
    (no gradient, no RNG, nothing written to the model, the bank or the stream), and its counts over the
    stream's valid positions are kept per read in ``reads`` (in call order: per inference iteration the
    gradient read and, with backtracking, the check read; then the weight-gradient read). Under K2 one monitor
    per micro-batch also records the whole-batch statistics passes, each of which repeats the query of the read
    that follows it (``3 n_inf + 2`` reads per micro-batch instead of ``2 n_inf + 1``), and
    ``micro.pc_micro_step`` joins the micro-batches' lists one after the other (each in its own call order).
    ``r_diff`` adds the largest |r| difference per read (development measurement)."""

    def __init__(self, r_diff: bool = False):
        self.r_diff = bool(r_diff)
        self.reads: list[dict[str, Any]] = []

    def record(self, reader: Any, h: torch.Tensor, memory: MemoryBank | None, cand: torch.Tensor | None,
               valid: torch.Tensor | None) -> None:
        """Check one candidate read at the queries of ``h``."""
        self.reads.append(reader.candidate_drift(h, memory, cand, valid, r_diff=self.r_diff))

    def summary(self) -> dict[str, Any]:
        """{"reads", "positions", "outside", "ids_differ", "fraction_outside", "fraction_ids_differ",
        "max_read_fraction_outside"} summed over the reads (position-reads), and "per_read": [positions, outside,
        ids_differ] of every read in call order; plus "max_r_diff" with ``r_diff``."""
        pos = sum(r["positions"] for r in self.reads)
        out = sum(r["outside"] for r in self.reads)
        dif = sum(r["ids_differ"] for r in self.reads)
        res: dict[str, Any] = {
            "reads": len(self.reads), "positions": pos, "outside": out, "ids_differ": dif,
            "fraction_outside": out / pos if pos else 0.0, "fraction_ids_differ": dif / pos if pos else 0.0,
            "max_read_fraction_outside": max((r["outside"] / r["positions"] for r in self.reads if r["positions"]),
                                             default=0.0),
            "per_read": [[r["positions"], r["outside"], r["ids_differ"]] for r in self.reads]}
        if self.r_diff:
            res["max_r_diff"] = max((float(r.get("max_r_diff", 0.0)) for r in self.reads), default=0.0)
        return res


def monitor_streams(streams: dict[str, PCStream], r_diff: bool = False) -> dict[str, CandidateDriftMonitor]:
    """Attach a ``CandidateDriftMonitor`` to every stream that reads the memory with candidates; returns them."""
    mons: dict[str, CandidateDriftMonitor] = {}
    for name, st in streams.items():
        if st.cand is not None:
            st.drift = mons[name] = CandidateDriftMonitor(r_diff)
    return mons


def drift_record(mons: dict[str, CandidateDriftMonitor]) -> dict[str, Any]:
    """The log record of the drift monitor (``extra["memory_candidates"]``): per stream the
    ``CandidateDriftMonitor.summary``, their totals, and the note that it is monitoring only."""
    per = {s: m.summary() for s, m in sorted(mons.items())}
    pos = sum(v["positions"] for v in per.values())
    out = sum(v["outside"] for v in per.values())
    dif = sum(v["ids_differ"] for v in per.values())
    return {"amendment": 5, "monitoring_only": True, "streams": per, "reads": sum(v["reads"] for v in per.values()),
            "positions": pos, "outside": out, "ids_differ": dif,
            "fraction_outside": out / pos if pos else 0.0, "fraction_ids_differ": dif / pos if pos else 0.0}


def _f_trajectory(level: Any, h: torch.Tensor, F0: torch.Tensor, m: torch.Tensor,
                  active: torch.Tensor) -> torch.Tensor | None:
    """F_{t-1} for every t of the chunk (detached ``[B,T,M,C,C]``), or None
    when F stays exactly 0 (eta = 0 and F0 = 0, the arm-B setting)."""
    pl = level.plastic
    with torch.no_grad():
        eta = pl.eta.detach().float()
        if float(eta) == 0.0 and not bool((F0 != 0).any()):
            return None
        B, T, _ = h.shape
        p = h.detach().float().view(B, T, pl.M, pl.C)
        W = pl.W_slow.detach().float()
        lam = pl.lam.detach().float()
        F = F0.detach().float()
        out = []
        for t in range(T):
            out.append(F)
            post = torch.tanh(_slow(W, p[:, t]) + torch.einsum("bmij,bmj->bmi", F, p[:, t]))
            F = _f_update(F, post, p[:, t], m[:, t].float(), active[:, t], eta, lam, pl.bound)
        return torch.stack(out, dim=1)


def core_forward_pc(core: PredictiveCore, x: torch.Tensor, state: CoreState | None,
                    memory: MemoryBank | None, moment_gain: float = 0.0):
    """``PredictiveCore.forward`` (same code path and result) that also
    returns, per level, the held previous states ``h_prev`` ``[B,T,H]`` and
    the fast weights ``F_prev`` (or None). Returns ``(CoreOutput, h_prev, F_prev)``."""
    cfg = core.cfg
    B, T, _ = x.shape
    dev = x.device
    if state is None:
        state = core.init_state(B, dev)
    ys, preds, tgts, errs, gates, probs = [], [], [], [], [], []
    surprises, cols, moms, pnorms, hT, FT, hprevs, fprevs = [], [], [], [], [], [], [], []
    mem_ids = torch.full((B, T, cfg.memory_top_k), -1, dtype=torch.long, device=dev)
    mem_w = torch.zeros(B, T, cfg.memory_top_k, device=dev)
    mem_sim = torch.zeros(B, T, device=dev)
    u = x
    for l, level in enumerate(core.levels):
        tgt = x if l == 0 else ys[l - 1]
        g = level.gates(u)
        h0 = state.h[l].float()
        h = linear_scan(g["a"], g["v"], h0)
        h = _hold_inactive(h, h0, g["active"], cfg.column_width)
        h_prev = torch.cat([h0[:, None, :], h[:, :-1]], dim=1)
        pred = level.predict(h_prev)
        err = tgt.float() - pred
        s, col, mom, m = core._surprise(err, tgt, moment_gain)
        z = h
        fprev = None
        if level.plastic is not None:
            fprev = _f_trajectory(level, h, state.F[l], m, g["active"])
            post, F_new, pn = level.plastic(h, state.F[l], m, g["active"])
            z = z + post
            FT.append(F_new)
        else:
            pn = torch.zeros(B, T, device=dev)
        if l == cfg.mem_level:
            r, info = core.reader(h, memory)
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
        hprevs.append(h_prev.detach().float())
        fprevs.append(fprev)
        u = torch.cat([y, err], dim=-1)
    readout = core._readout(ys)
    new_state = CoreState(h=hT, F=FT, steps=state.steps.to(dev) + T)
    out = CoreOutput(
        y=ys, readout=readout, pred=preds, target=tgts, err=errs,
        surprise=torch.stack(surprises, dim=2), col_err=torch.stack(cols, dim=2),
        moments=torch.stack(moms, dim=2), gates=gates, router_probs=probs,
        mem_ids=mem_ids, mem_weights=mem_w, mem_top_sim=mem_sim,
        plastic_norm=torch.stack(pnorms, dim=2), state=new_state)
    return out, hprevs, fprevs


def _prep_state(model: "UnifiedModel", st: CoreState | None, B: int, reset: torch.Tensor | None) -> CoreState:
    """Carried state on the model device with ``reset`` rows zeroed (zeros when None)."""
    dev = model.device
    if st is None:
        return model.init_state(B, dev)
    st = st.to(dev)
    if st.batch_size != B:
        raise ValueError(f"carried state has {st.batch_size} rows, batch has {B}")
    if reset is not None:
        st = st.reset_rows(reset.to(dev))
    return st


def input_mu(model: "UnifiedModel", name: str, data: dict[str, Any]) -> torch.Tensor:
    """``f_x``: the encoded input of a stream from its data (encoders and
    modality embedding only; this is the "input" module). ``[B, T, D]`` float32."""
    if name == "text":
        return model._text_x(data["inp"]).float()
    if name == "phys":
        x, _ = model._phys_x(data["obs_in"], data["actions"], data["mask"], data["params"])
        return x.float()
    if name == "align":
        x = model._text_x(data["patches"])
        fm, n = data["fm"], data["n"]
        if data["has_fact"]:
            Ta = data["patches"].shape[1]
            x = torch.cat([x, torch.zeros_like(x[:, :1])], dim=1)
            fe = model._fact_x(data["fact_code"])
            at = (torch.arange(Ta + 1, device=x.device)[None, :] == n[:, None]) & fm[:, None]
            x = torch.where(at[..., None], fe[:, None, :].to(x.dtype), x)
        return x.float()
    raise ValueError(f"unknown stream {name!r}")


def pc_forward(model: "UnifiedModel", batch: dict[str, Any], state: dict[str, CoreState] | None = None,
               memory: MemoryBank | None = None, amp_on: bool = False,
               moment_gain: float | None = None, memory_candidates: bool = True) -> dict[str, PCStream]:
    """Forward pass of every stream in ``batch`` (the code path of
    ``UnifiedModel.forward``): the held constants and the initial node values.
    Runs without gradient. ``amp_on`` wraps the forward in fp16 autocast
    (CUDA); the held constants (``h_prev``, ``F_prev``, ``pred``), the
    carried state and the moments come from that pass. The node values are
    then recomputed in float32 by ``chained_nodes`` (the functions the
    energy uses), so the initial node errors are ~0 under amp as well.
    ``memory_candidates`` (default True, arm B's training): the reads after
    the first reuse the candidates ``chained_nodes`` computes (PREREG.md
    Amendment 5); False searches the whole bank at every read."""
    cfg = model.cfg
    gain = cfg.moment_gain if moment_gain is None else float(moment_gain)
    dev = model.device
    state = state or {}
    P = cfg.patch_bytes
    streams: dict[str, PCStream] = {}
    with torch.no_grad(), TB._autocast(dev, amp_on):
        if "text" in batch:
            tb = batch["text"]
            byts = tb["bytes"].to(dev).long()
            B, nbytes = byts.shape
            if nbytes % P or nbytes < 2 * P:
                raise ValueError(f"text bytes length {nbytes} must be (T+1)*P with T >= 1, P={P}")
            T = nbytes // P - 1
            data = {"inp": byts[:, :T * P].reshape(B, T, P), "tgt": byts[:, P:].reshape(B, T, P)}
            st = _prep_state(model, state.get("text"), B, tb.get("reset"))
            x = input_mu(model, "text", data)
            out, hp, fp = core_forward_pc(model.core, x, st, memory, gain)
            valid = torch.ones(B, T, dtype=torch.bool, device=dev)
            lat_valid = valid.clone()
            lat_valid[:, 0] = st.steps > 0
            streams["text"] = _stream("text", float(B * T), valid, lat_valid, x, out, hp, fp, memory, data)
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
            st = _prep_state(model, state.get("phys"), B, pb.get("reset"))
            obs_in = obs[:, :T]
            feats = model.phys_enc.ball_features(obs_in, params)
            vt = pb.get("value_target")
            data = {"obs_in": obs_in, "obs_next": obs[:, 1:], "actions": actions, "mask": mask, "params": params,
                    "feats": feats, "value_target": None if vt is None else vt.to(dev).float()}
            x = input_mu(model, "phys", data)
            out, hp, fp = core_forward_pc(model.core, x, st, None, gain)
            lat_valid = valid.clone()
            lat_valid[:, 0] &= st.steps > 0
            norm = float(max(1, int(valid.sum())))
            streams["phys"] = _stream("phys", norm, valid, lat_valid, x, out, hp, fp, None, data)
        if "align" in batch:
            ab = batch["align"]
            patches = ab["patches"].to(dev).long()
            n = ab["n_patches"].to(dev).long()
            B = patches.shape[0]
            fm = ab.get("fact_mask")
            fm = torch.zeros(B, dtype=torch.bool, device=dev) if fm is None else fm.to(dev).float() > 0.5
            data = {"patches": patches, "n": n, "fm": fm, "has_fact": bool(fm.any()),
                    "fact_code": ab["fact_code"].to(dev).float() if "fact_code" in ab else None,
                    "codes": {k[:-5]: ab[k].to(dev).float() for k in ab if k.endswith("_code") and k != "fact_code"},
                    "o_mask": ab["o_mask"].to(dev).float() if "o_mask" in ab else None}
            x = input_mu(model, "align", data)
            T = x.shape[1]
            seq_len = n + fm.long()
            t_idx = torch.arange(T, device=dev)[None, :]
            valid = t_idx < seq_len[:, None]
            lat_valid = valid & (t_idx >= 1)
            out, hp, fp = core_forward_pc(model.core, x, None, memory, gain)
            streams["align"] = _stream("align", float(B), valid, lat_valid, x, out, hp, fp, memory, data)
    if not streams:
        raise ValueError("batch holds none of the streams 'text', 'phys', 'align'")
    for st in streams.values():
        st.cand_on = bool(memory_candidates) and st.memory is not None
        st.nodes = chained_nodes(model, st)
    return streams


def chained_nodes(model: "UnifiedModel", st: PCStream) -> dict[str, torch.Tensor]:
    """Initial node values of a stream from the energy's own float32 module
    functions (``input_mu`` -> ``level_mu`` -> readout, autocast off) with
    the held constants ``h_prev``, ``F_prev`` and ``pred`` of ``st``. Every
    node error of ``energy_terms`` is then exactly what float32 gives for
    the forward values (~0, also when the forward pass ran under fp16
    autocast). Detached float32 tensors.

    With ``st.cand_on`` this is the read that computes the step's memory
    candidates ``st.cand`` (PREREG.md Amendment 5) from its float32 query,
    and reads with them."""
    core = model.core
    with torch.no_grad(), _no_autocast(model.device.type):
        x = input_mu(model, st.name, st.data).float()
        nodes = {"x": x}
        ys: list[torch.Tensor] = []
        u = x
        for l in range(model.cfg.n_levels):
            y, _ = level_mu(core, l, u, st.h_prev[l], st.F_prev[l], st.memory, read=stream_read(core, st, first=True))
            ys.append(y)
            nodes[f"y{l}"] = y
            tgt = x if l == 0 else ys[l - 1]
            u = torch.cat([y, tgt - st.pred[l]], dim=-1)
        nodes["r"] = core._readout(ys).float()
    return {k: v.detach().float() for k, v in nodes.items()}


def _stream(name: str, norm: float, valid: torch.Tensor, lat_valid: torch.Tensor, x: torch.Tensor,
            out: CoreOutput, hp: list, fp: list, memory: MemoryBank | None, data: dict) -> PCStream:
    nodes = {"x": x.detach().float()}
    for l, y in enumerate(out.y):
        nodes[f"y{l}"] = y.detach().float()
    nodes["r"] = out.readout.detach().float()
    return PCStream(name=name, norm=norm, valid=valid, lat_valid=lat_valid, nodes=nodes, h_prev=hp,
                    pred=[p.detach().float() for p in out.pred], F_prev=fp, memory=memory, data=data, out=out)


# --------------------------------------------------------------------------- energy

@dataclass
class EnergyTerm:
    """One additive term of the PC energy: ``weight * value``.

    owner: module whose parameters the term involves (``local_rules.param_owner``);
    stream; kind: "node" | "head" | "latent" | "vc" | "bal"; key: node name
    ("x", "y<l>", "r") or S1.1 loss key; level: level index for level terms
    (else None); value: unweighted float32 scalar; weight: float.
    """

    owner: str
    stream: str
    kind: str
    key: str
    value: torch.Tensor
    weight: float
    level: int | None = None

    @property
    def energy(self) -> torch.Tensor:
        """``weight * value``."""
        return self.value * self.weight


def stream_read(core: PredictiveCore, st: PCStream, first: bool = False) -> Any:
    """The memory read of stream ``st`` for ``level_mu`` (PREREG.md Amendment 5): ``h -> (r, info)``.

    Without ``st.cand_on`` (or without a bank) the full search ``core.reader(h, st.memory)``. With it, the
    read with the cached candidates ``st.cand``; ``first`` (``chained_nodes``) computes them from ``h`` when
    they are not set yet. A later read is checked by ``st.drift`` when a monitor is attached."""
    reader = core.reader

    def read(h: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        mem = st.memory
        if not st.cand_on or mem is None or len(mem) == 0:
            return reader(h, mem)
        made = False
        if st.cand is None:
            if not first:
                raise RuntimeError("memory candidates are computed by chained_nodes, before any later read")
            st.cand = reader.candidates(h, mem)
            made = True
        r, info = reader(h, mem, candidates=st.cand)
        if st.drift is not None and not made:
            st.drift.record(reader, h, mem, st.cand, st.valid)
        return r, info

    return read


def level_mu(core: PredictiveCore, l: int, u: torch.Tensor, h_prev: torch.Tensor, F_prev: torch.Tensor | None,
             memory: MemoryBank | None, read: Any = None) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
    """``f_l``: level l's output ``y`` ``[B,T,H]`` for inputs u ``[B,T,in_dim]``
    with the previous state ``h_prev`` (and ``F_prev``) held: per position
    ``h = a(u) h_prev + v(u)``, plus the plastic output ``tanh((W_slow + F_prev) h)``
    and, at ``mem_level``, the memory read; then the level's LayerNorm.
    Returns ``(y, gates dict)``. Uses only level l's parameters (and the
    memory reader's at ``mem_level``). ``read`` (``stream_read``) replaces
    the full-search read ``core.reader(h, memory)`` at ``mem_level``."""
    cfg = core.cfg
    level = core.levels[l]
    g = level.gates(u)
    with _no_autocast(u.device.type):
        h = g["a"] * h_prev + g["v"]
        z = h
        if level.plastic is not None:
            B, T, H = h.shape
            p = h.view(B, T, cfg.n_columns, cfg.column_width)
            pre = _slow(level.plastic.W_slow.float(), p)
            if F_prev is not None:
                pre = pre + torch.einsum("btmij,btmj->btmi", F_prev, p)
            z = z + torch.tanh(pre).reshape(B, T, H)
    if l == cfg.mem_level:
        r, _ = core.reader(h, memory) if read is None else read(h)
        z = z + r
    return level.norm(z).float(), g


def energy_terms(model: "UnifiedModel", streams: dict[str, PCStream], nodes: dict[str, dict[str, torch.Tensor]],
                 include_latent: bool = True,
                 pos_energy: dict[str, torch.Tensor] | None = None) -> list[EnergyTerm]:
    """Every term of the PC energy at the node values ``nodes`` (stream ->
    node name -> tensor). Float32 with autocast off. ``include_latent``
    False leaves out the next-latent terms (they do not depend on the nodes
    through anything but a stop-gradient).

    ``pos_energy`` (a dict, filled in place): per stream the detached
    per-position energy ``[B, T]`` in per-sample units, i.e. the node and
    head terms of position t such that their part of E is
    ``pos_energy[s].sum() / n_s`` (vc and bal are batch statistics and are
    not split per position). Used by the per-position step control.
    """
    cfg = model.cfg
    core = model.core
    L = cfg.n_levels
    n_streams = len(streams)
    w_vc = float(cfg.lambda_vc) / (n_streams * (L + 1))
    w_bal = float(cfg.lambda_bal) / n_streams
    w_lat = float(cfg.lambda_lat) / n_streams
    terms: list[EnergyTerm] = []
    dev_type = model.device.type
    with _no_autocast(dev_type):
        for name, st in streams.items():
            nv = nodes[name]
            vmask = st.valid.float()
            pos = torch.zeros_like(vmask) if pos_energy is not None else None

            def node_term(owner: str, key: str, v: torch.Tensor, mu: torch.Tensor, level: int | None = None) -> None:
                e = 0.5 * ((v - mu) ** 2).sum(dim=-1) * vmask
                terms.append(EnergyTerm(owner, name, "node", key, e.sum() / st.norm, 1.0, level))
                if pos is not None:
                    pos.add_(e.detach())

            x = nv["x"]
            mu_x = input_mu(model, name, st.data)
            node_term("input", "x", x, mu_x)
            terms.append(EnergyTerm("input", name, "vc", "vc", Lo.vc_loss(mu_x[st.valid], cfg.vc_gamma,
                                                                          cfg.vc_cov_weight), w_vc))
            ys = [nv[f"y{l}"] for l in range(L)]
            u = x
            for l in range(L):
                owner = f"level{l}"
                mu_y, g = level_mu(core, l, u, st.h_prev[l], st.F_prev[l], st.memory, read=stream_read(core, st))
                node_term(owner, f"y{l}", ys[l], mu_y, l)
                terms.append(EnergyTerm(owner, name, "vc", "vc", Lo.vc_loss(mu_y[st.valid], cfg.vc_gamma,
                                                                            cfg.vc_cov_weight), w_vc, l))
                terms.append(EnergyTerm(owner, name, "bal", "bal",
                                        Lo.router_balance(g["probs"], g["gates"], st.valid), w_bal, l))
                tgt = x if l == 0 else ys[l - 1]
                if include_latent:
                    pred = core.levels[l].predict(st.h_prev[l])
                    terms.append(EnergyTerm(owner, name, "latent", "latent",
                                            Lo.latent_mse([pred], [tgt], st.lat_valid), w_lat, l))
                u = torch.cat([ys[l], tgt - st.pred[l]], dim=-1)
            mu_r = core._readout(ys).float()
            r = nv["r"]
            node_term("readout", "r", r, mu_r)
            terms.extend(_head_terms(model, name, st, r, pos))
            if pos_energy is not None:
                pos_energy[name] = pos
    return terms


def _head_terms(model: "UnifiedModel", name: str, st: PCStream, r: torch.Tensor,
                pos: torch.Tensor | None = None) -> list[EnergyTerm]:
    """The stream's S1.1 output losses on the readout node ``r`` against the
    clamped targets (``ucm.model.losses``). With ``pos`` ``[B, T]``, also
    adds each position's weighted share of the losses (times ``n_s``) to it."""
    cfg = model.cfg
    d = st.data
    out: list[EnergyTerm] = []
    F = torch.nn.functional
    if name == "text":
        logits = model.byte_head(r, d["tgt"])
        w = float(cfg.lambda_byte)
        out.append(EnergyTerm("head:byte", name, "head", "byte_ce", Lo.byte_ce(logits, d["tgt"]), w))
        if pos is not None:
            with torch.no_grad():
                ce = F.cross_entropy(logits.detach().float().reshape(-1, logits.shape[-1]), d["tgt"].reshape(-1),
                                     reduction="none").view(d["tgt"].shape)
                pos.add_(w * ce.mean(dim=-1))
    elif name == "phys":
        pred_next = model.phys_dec(r, d["obs_in"], d["mask"], d["params"], ball_features=d["feats"])
        w = float(cfg.lambda_phys)
        out.append(EnergyTerm("head:phys", name, "head", "phys",
                              Lo.phys_obs_mse(pred_next, d["obs_next"], d["mask"], tuple(cfg.phys_obs_scale),
                                              st.valid), w))
        if pos is not None:
            with torch.no_grad():
                sc = torch.as_tensor(cfg.phys_obs_scale, dtype=torch.float32, device=r.device)
                se = (((pred_next.detach().float() - d["obs_next"].float()) / sc) ** 2).mean(dim=-1)   # [B,T,N]
                wb = (d["mask"][:, None, :] & st.valid[:, :, None]).float()
                tot = float(st.glob["phys_w"]) if "phys_w" in st.glob else float(wb.sum())
                if tot > 0:
                    pos.add_(w * st.norm * (se * wb).sum(dim=-1) / tot)
        if d["value_target"] is not None:
            value = model.value_head(r)
            wv = float(cfg.lambda_val)
            out.append(EnergyTerm("head:value", name, "head", "value",
                                  Lo.value_mse(value, d["value_target"], st.valid), wv))
            if pos is not None:
                with torch.no_grad():
                    nval = float(st.glob["valid"]) if "valid" in st.glob else float(st.valid.float().sum())
                    if nval > 0:
                        se = (value.detach().float() - d["value_target"]) ** 2 * st.valid.float()
                        pos.add_(wv * st.norm * se / nval)
    elif name == "align":
        B = r.shape[0]
        last = (d["n"] - 1).clamp_min(0)
        rep = r[torch.arange(B, device=r.device), last]
        codes = model.binding_head(rep)
        targets = {s: d["codes"][s] for s in codes if s in d["codes"]}
        weight = {"o": d["o_mask"]} if d["o_mask"] is not None else {}
        w = float(cfg.lambda_bind)
        out.append(EnergyTerm("head:bind", name, "head", "bind", Lo.binding_cosine(codes, targets, weight), w))
        if pos is not None:
            with torch.no_grad():
                rows, k = torch.zeros(B, device=r.device), 0
                for slot, tgt in targets.items():
                    cos = F.cosine_similarity(codes[slot].detach().float(), tgt.float(), dim=-1, eps=1e-8)
                    ws = weight.get(slot)
                    wsum = None
                    if "rows" in st.glob:     # micro-batch (K2): the whole batch's weight of the slot
                        wsum = float(st.glob["bind_w"][slot]) if ws is not None else float(st.glob["rows"])
                    ws = torch.ones_like(cos) if ws is None else ws.float()
                    wsum = float(ws.sum()) if wsum is None else wsum
                    if wsum == 0.0:
                        continue
                    rows += (1.0 - cos) * ws / wsum
                    k += 1
                if k:
                    pos[torch.arange(B, device=r.device), last] += w * st.norm * rows / k
    return out


def total_energy(terms: list[EnergyTerm]) -> torch.Tensor:
    """Sum of ``weight * value`` over the terms."""
    return torch.stack([t.energy for t in terms]).sum()


def s11_losses(terms: list[EnergyTerm], n_levels: int, latent: dict[str, torch.Tensor] | None = None) -> dict[str, torch.Tensor]:
    """Unweighted S1.1 loss terms (``losses.LOSS_KEYS``) from energy terms
    (taken at the forward values they equal ``UnifiedModel.forward``'s
    ``losses``). ``latent`` (stream -> sum over levels) replaces the latent
    terms when they were left out of ``terms``."""
    out: dict[str, torch.Tensor] = {}
    streams = sorted({t.stream for t in terms})
    for t in terms:
        if t.kind == "head":
            out[t.key] = t.value.detach()
    lat, vc, bal = [], [], []
    for s in streams:
        mine = [t for t in terms if t.stream == s]
        lt = [t.value.detach() for t in mine if t.kind == "latent"]
        if latent is not None and s in latent:
            lat.append(latent[s].detach().float())
        elif lt:
            lat.append(torch.stack(lt).sum())
        vc.append(torch.stack([t.value.detach() for t in mine if t.kind == "vc"]).mean())
        bal.append(torch.stack([t.value.detach() for t in mine if t.kind == "bal"]).sum())
    if lat:
        out["latent"] = torch.stack(lat).mean()
    out["vc"] = torch.stack(vc).mean()
    out["bal"] = torch.stack(bal).mean()
    return out


# --------------------------------------------------------------------------- inference and weight gradients

@dataclass
class PCResult:
    """Result of ``pc_gradients``.

    energy: inference-energy trace (float), ``inference_iters + 1`` values
    (index 0 at the forward values). weight_energy: the full energy (with the
    latent terms) at the final nodes. losses: unweighted S1.1 terms at the
    forward values; loss: their weighted total (float32 tensor). nodes: final
    node values (stream -> name -> tensor, detached). terms: the energy terms
    at the final nodes (graph freed after the backward). stats: node error
    and node shift RMS per node name.
    """

    energy: list[float]
    weight_energy: float
    losses: dict[str, torch.Tensor]
    loss: torch.Tensor
    nodes: dict[str, dict[str, torch.Tensor]]
    terms: list[EnergyTerm] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def _forward_latent(streams: dict[str, PCStream]) -> dict[str, torch.Tensor]:
    """S1.1 latent term per stream at the forward values (sum over levels)."""
    return {s: Lo.latent_mse(st.out.pred, st.out.target, st.lat_valid).detach() for s, st in streams.items()}


def infer_nodes(model: "UnifiedModel", streams: dict[str, PCStream], iters: int, state_lr: float,
                step_control: str = "backtrack"
                ) -> tuple[dict[str, dict[str, torch.Tensor]], list[float], list[EnergyTerm] | None, dict[str, Any]]:
    """Run ``iters`` PC inference steps ``v <- v - gamma * n_s * dE/dv``
    (inference energy: no latent terms) from the forward values.

    Gradients are taken with respect to the node tensors only
    (``torch.autograd.grad``), so no parameter's ``.grad`` changes.
    ``gamma`` is ``state_lr`` everywhere with ``step_control="fixed"``; with
    "backtrack" it is per position (start ``state_lr``) and a position whose
    energy (``energy_terms`` ``pos_energy``) would rise keeps its values and
    halves its step (one extra gradient-free energy evaluation per step).
    Returns (final nodes detached, energy trace of the ``iters`` states the
    steps started from, the terms at the forward values or None when
    ``iters`` is 0, info {"rejected": position-steps rejected,
    "gamma_mean": mean final step over valid positions}).
    """
    if step_control not in STEP_CONTROLS:
        raise ValueError(f"step_control must be one of {STEP_CONTROLS}")
    control = step_control == "backtrack"
    leaves = {s: {k: v.detach().clone().requires_grad_(True) for k, v in st.nodes.items()}
              for s, st in streams.items()}
    flat = [(s, k, v) for s, d in leaves.items() for k, v in d.items()]
    gam = {s: torch.full(st.valid.shape, float(state_lr), dtype=torch.float32, device=st.valid.device)
           for s, st in streams.items()}
    trace: list[float] = []
    first: list[EnergyTerm] | None = None
    rejected = 0
    for i in range(int(iters)):
        pos_e: dict[str, torch.Tensor] | None = {} if control else None
        terms = energy_terms(model, streams, leaves, include_latent=False, pos_energy=pos_e)
        E = total_energy(terms)
        if i == 0:
            first = [EnergyTerm(t.owner, t.stream, t.kind, t.key, t.value.detach(), t.weight, t.level)
                     for t in terms]
        trace.append(float(E.detach()))
        grads = torch.autograd.grad(E, [v for _s, _k, v in flat], allow_unused=True)
        del terms, E
        with torch.no_grad():
            old = {s: {k: v.detach().clone() for k, v in d.items()} for s, d in leaves.items()} if control else None
            for (s, _k, v), g in zip(flat, grads):
                if g is not None:
                    v.sub_(g * (gam[s] * streams[s].norm)[..., None])
            if control:
                new_e: dict[str, torch.Tensor] = {}
                energy_terms(model, streams, leaves, include_latent=False, pos_energy=new_e)
                for s in streams:
                    rose = new_e[s] > pos_e[s] + 1e-6 * (1.0 + pos_e[s].abs())
                    if bool(rose.any()):
                        rejected += int(rose.sum())
                        gam[s] = torch.where(rose, gam[s] * 0.5, gam[s])
                        for k, v in leaves[s].items():
                            v.copy_(torch.where(rose[..., None], old[s][k], v))
    nodes = {s: {k: v.detach() for k, v in d.items()} for s, d in leaves.items()}
    with torch.no_grad():
        gm = torch.cat([gam[s][st.valid] for s, st in streams.items()])
    info = {"rejected": rejected, "gamma_mean": float(gm.mean()) if gm.numel() else float(state_lr)}
    return nodes, trace, first, info


def pc_gradients(model: "UnifiedModel", streams: dict[str, PCStream], pcfg: PCConfig,
                 keep_terms: bool = False) -> PCResult:
    """Inference, then the local weight gradients: ``E.backward()`` at the
    final (detached) nodes accumulates into ``param.grad`` the gradient of
    each module's own energy terms only (see the module docstring). Call
    ``zero_grad`` first. ``keep_terms`` keeps the final terms with their
    graph (tests)."""
    cfg = model.cfg
    nodes, trace, first, info = infer_nodes(model, streams, pcfg.inference_iters, pcfg.state_lr,
                                            pcfg.step_control)
    terms = energy_terms(model, streams, nodes, include_latent=True)
    E = total_energy(terms)
    inf_E = sum(float(t.energy.detach()) for t in terms if t.kind != "latent")
    trace.append(inf_E)
    latent0 = _forward_latent(streams)
    base = first if first is not None else [t for t in terms if t.kind != "latent"]
    losses = s11_losses(base, cfg.n_levels, latent=latent0)
    loss = Lo.total_loss(losses, cfg)
    stats: dict[str, Any] = {"rejected_steps": info["rejected"], "gamma_mean": info["gamma_mean"]}
    with torch.no_grad():
        by_key: dict[str, list[float]] = {}
        for t in terms:
            if t.kind == "node":
                by_key.setdefault(t.key, []).append(float(t.value.detach()))
        stats["node_energy"] = {k: sum(v) for k, v in sorted(by_key.items())}
        shift: dict[str, list[torch.Tensor]] = {}
        for s, st in streams.items():
            vm = st.valid
            for k, v0 in st.nodes.items():
                d = (nodes[s][k] - v0)[vm]
                shift.setdefault(k, []).append(d.pow(2).mean() if d.numel() else torch.zeros((), device=v0.device))
        stats["node_shift_rms"] = {k: float(torch.stack(v).mean().sqrt()) for k, v in sorted(shift.items())}
    if keep_terms:
        E.backward(retain_graph=True)
    else:
        E.backward()
    return PCResult(energy=trace, weight_energy=float(E.detach()), losses=losses, loss=loss, nodes=nodes,
                    terms=terms if keep_terms else [], stats=stats)


# --------------------------------------------------------------------------- training

def pc_train_step(ctx: LR.StepContext, batch: dict[str, Any], carry: dict[str, CoreState] | None,
                  with_diagnostics: bool, memory_candidates: bool = True, monitor: bool | None = None,
                  r_diff: bool = False) -> LR.StepResult:
    """One PC step for ``local_rules.run_rule_training``: forward (initial
    nodes, carried state), inference, local weight gradients into
    ``param.grad``. On log steps the S1.1 diagnostics come from a gradient-free
    ``UnifiedModel.forward`` with the same state (before the update).

    ``memory_candidates`` (default True; PREREG.md Amendment 5): the reads
    after the first reuse the step's memory candidates; False is the full
    search at every read. ``monitor`` (default: on log steps) attaches the
    drift monitor to every memory stream; its counts go to
    ``extra["memory_candidates"]`` (monitoring only; ``r_diff`` adds the
    largest |r| difference, development measurements)."""
    model = ctx.model
    pcfg = PCConfig.from_dict(ctx.rule_config)
    streams = pc_forward(model, batch, carry, ctx.bank, ctx.amp_on, memory_candidates=memory_candidates)
    mons = monitor_streams(streams, r_diff) if (with_diagnostics if monitor is None else monitor) else {}
    for st in streams.values():
        for k, v in st.nodes.items():
            if not bool(torch.isfinite(v).all()):
                raise FloatingPointError(f"non-finite forward value in node {st.name}/{k}")
    res = pc_gradients(model, streams, pcfg)
    if not all(math.isfinite(e) for e in res.energy) or not math.isfinite(res.weight_energy):
        raise FloatingPointError(f"non-finite PC energy (trace {res.energy})")
    diag: dict[str, float] = {}
    if with_diagnostics:
        with torch.no_grad(), TB._autocast(ctx.device, ctx.amp_on):
            diag = dict(model(batch, state=carry, memory=ctx.bank, with_diagnostics=True).diagnostics)
    state = {k: st.out.state for k, st in streams.items() if k in ("text", "phys")}
    moments = {k: st.out.moments.detach() for k, st in streams.items()}
    extra = {"energy": res.energy, "energy_init": res.energy[0], "energy_final": res.energy[-1],
             "weight_energy": res.weight_energy, **res.stats, **pcfg.to_dict()}
    if mons:
        extra["memory_candidates"] = drift_record(mons)
    return LR.StepResult(loss=res.loss.detach(), losses={k: float(v) for k, v in res.losses.items()},
                         diagnostics=diag, state=state, moments=moments, extra=extra)


def train(mcfg: "ModelConfig", tcfg: TB.TrainConfig, data_dir: str | Path, out_dir: str | Path,
          device: str = "cpu", resume: str | None = None, argv: Sequence[str] | None = None,
          stop_after: int | None = None, verbose: bool = True, branch: str | None = None,
          pc: PCConfig | dict | None = None, study: bool = False, micro_batches: int = 1) -> dict[str, Any]:
    """Train with the PC rule (module docstring). Arguments as
    ``train_bp.train`` plus ``pc`` (``PCConfig`` or its dict) and ``study``
    (HARD RULE: without it, only non-``s1`` configs and dev seeds >= 900 run).
    ``micro_batches`` > 1: contingency K2 (``ucm.train.micro.pc_micro_step``).
    Returns the ``run_rule_training`` summary."""
    pcfg = pc if isinstance(pc, PCConfig) else PCConfig.from_dict(pc)
    pcfg.validate()
    if float(mcfg.plastic_eta) != 0.0 and verbose:
        prefix = "" if study else f"[{LR.DEV_LABEL}] "
        print(f"{prefix}note: plastic_eta = {mcfg.plastic_eta}; arm B registers plastic_eta = 0 "
              f"(PC holds F_(t-1) at its forward value)")
    return LR.run_rule_training(RULE, pcfg.to_dict(), pc_train_step, mcfg, tcfg, data_dir, out_dir, device=device,
                                resume=resume, argv=argv, stop_after=stop_after, verbose=verbose, branch=branch,
                                study=study, use_scaler=False, micro_batches=micro_batches)


# --------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    """Argument parser: the ``train_bp`` flags plus --inference-iters, --state-lr and --study."""
    p = argparse.ArgumentParser(prog="python -m ucm.train.train_pc",
                                description="Train the unified model with predictive coding (arm B, local updates).")
    LR.add_common_cli_args(p)
    p.add_argument("--inference-iters", type=int, default=None, metavar="N",
                   help=f"PC inference steps per window, n_inf (default {PCConfig.inference_iters})")
    p.add_argument("--state-lr", type=float, default=None, metavar="GAMMA",
                   help=f"PC node step size, gamma_inf (default {PCConfig.state_lr})")
    p.add_argument("--step-control", default=None, choices=STEP_CONTROLS,
                   help=f"per-position backtracking of the node step, or the fixed step (default "
                        f"{PCConfig.step_control})")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 on completion, 130 when interrupted, 2 on a
    usage error (including a HARD RULE refusal)."""
    args = build_parser().parse_args(argv)
    try:
        mcfg, tcfg, rule_cfg, resume_path = LR.resolve_cli_configs(args, RULE)
        pcfg = PCConfig.from_dict(rule_cfg)
        if args.inference_iters is not None:
            pcfg.inference_iters = int(args.inference_iters)
        if args.state_lr is not None:
            pcfg.state_lr = float(args.state_lr)
        if args.step_control is not None:
            pcfg.step_control = str(args.step_control)
        pcfg.validate()
        LR.check_hard_rule(mcfg, tcfg, study=args.study)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    cmd = ["python", "-m", "ucm.train.train_pc", *(list(argv) if argv is not None else sys.argv[1:])]
    summary = train(mcfg, tcfg, args.data, args.out, device=args.device,
                    resume=str(resume_path) if resume_path is not None else None, argv=cmd,
                    branch=args.branch, pc=pcfg, study=args.study)
    return 0 if summary["status"] == "completed" else 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
