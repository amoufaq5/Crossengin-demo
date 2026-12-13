"""``UnifiedModel``: encoders + predictive core + heads (owner: MODEL).

One network, three input streams, one shared core:

* ``text``  -- byte patches -> ``ByteEncoder`` -> core -> ``BytePatchHead``
  (next patch); latent, vc and balance losses.
* ``phys``  -- (obs_t, action_t) -> ``PhysicsEncoder`` + ``ActionEncoder`` ->
  core -> ``PhysicsDecoder`` (obs_{t+1}) and ``ValueHead``.
* ``align`` -- sentence (or template question) patches -> core -> sentence
  representation (readout at the last real patch) -> ``BindingHead``; then,
  where ``fact_mask`` is 1, one extra step whose input is
  ``FactEncoder(fact_code)`` (so level 0 learns to predict the fact code from
  the sentence through the latent loss).

The batch dict, state dict, diagnostics keys and checkpoint format are
specified in ``unified/ucm/INTERFACES_S11.md`` and repeated in the
docstrings below. Text and physics streams carry a ``CoreState`` across
calls (truncated BPTT); align rows always start from zeros.

Memory: ``forward`` takes an optional ``core.MemoryBank`` (a snapshot of an
``ucm.memory.AssociativeMemory``); it is read by the text and align streams
only (the physics stream reads no memory).

Precision: callers may wrap ``forward`` in ``torch.autocast("cuda",
dtype=torch.float16)``; scans, losses and the plastic update run in float32
inside. No bf16 anywhere (target GPU has none).
"""

from __future__ import annotations

import math
import os
import tempfile
from dataclasses import dataclass, field
from typing import Any, Sequence

import torch
from torch import nn

from . import losses as L
from .config import ModelConfig
from .core import CoreOutput, CoreState, MemoryBank, PredictiveCore, StepOutput
from .encoders import (MODALITY_FACT, MODALITY_PHYS, MODALITY_TEXT, ActionEncoder, ByteEncoder,
                       FactEncoder, ModalityEmbedding, PhysicsEncoder, bytes_to_patches)
from .heads import BindingHead, BytePatchHead, PhysicsDecoder, ValueHead

#: ``format`` field of every checkpoint written by ``save_checkpoint``.
CHECKPOINT_FORMAT = "ucm.s11.checkpoint"
#: Bumped when the payload layout changes incompatibly.
CHECKPOINT_VERSION = 1

#: Streams that carry a ``CoreState`` across calls.
STATEFUL_STREAMS = ("text", "phys")


@dataclass
class ModelOutput:
    """Result of ``UnifiedModel.forward``.

    loss:        weighted total (float32 scalar, has grad).
    losses:      unweighted terms, keys from ``losses.LOSS_KEYS`` (only the
                 terms whose stream was in the batch; float32 scalars).
    diagnostics: plain floats (detached) -- see INTERFACES_S11.md section 5.
    state:       new carried state per stateful stream present in the batch,
                 ``{"text": CoreState, "phys": CoreState}``; NOT detached
                 (the trainer detaches at the truncation boundary).
    moments:     per stream, bool ``[B, T, L, M]`` moment events (detached).
    """

    loss: torch.Tensor
    losses: dict[str, torch.Tensor]
    diagnostics: dict[str, float]
    state: dict[str, CoreState]
    moments: dict[str, torch.Tensor] = field(default_factory=dict)


@dataclass
class SessionState:
    """Explicit inference session: carried state with fast weights that
    persist across calls (``step``, ``read_text``) until ``reset``.

    core:        ``CoreState`` (h and plastic F of every level) for B rows.
    session_id:  caller-chosen label.
    calls:       number of model calls made with this session.
    steps:       total steps consumed.
    moment_gain: plastic-rate boost on moment events (``cfg.moment_gain``
                 unless given); 0 makes session steps identical to forward.
    moment_log:  one dict per moment event: {"step": int, "row": int,
                 "level": int, "columns": [int], "col_err": [float]}.
    """

    core: CoreState
    session_id: str = ""
    calls: int = 0
    steps: int = 0
    moment_gain: float = 0.0
    moment_log: list[dict[str, Any]] = field(default_factory=list)

    def reset(self) -> None:
        """Zero h and F, clear counters and the moment log."""
        self.core = CoreState(h=[torch.zeros_like(t) for t in self.core.h],
                              F=[torch.zeros_like(t) for t in self.core.F],
                              steps=torch.zeros_like(self.core.steps))
        self.calls = 0
        self.steps = 0
        self.moment_log.clear()

    def reset_fast_weights(self) -> None:
        """Zero F only (keep h); used to measure what the fast weights added."""
        self.core = CoreState(h=list(self.core.h), F=[torch.zeros_like(t) for t in self.core.F],
                              steps=self.core.steps)


def _mean_or_zero(x: torch.Tensor) -> float:
    """Mean of a tensor as a Python float (0.0 when empty)."""
    return float(x.float().mean()) if x.numel() else 0.0


class UnifiedModel(nn.Module):
    """Encoders + ``PredictiveCore`` + heads. See module docstring."""

    def __init__(self, cfg: ModelConfig):
        """Build every submodule from ``cfg`` (validated). Deterministic given
        ``torch.manual_seed`` set by the caller before construction."""
        super().__init__()
        cfg.validate()
        self.cfg = cfg
        self.byte_enc = ByteEncoder(cfg)
        self.phys_enc = PhysicsEncoder(cfg)
        self.act_enc = ActionEncoder(cfg)
        self.fact_enc = FactEncoder(cfg)
        self.modality = ModalityEmbedding(cfg)
        self.core = PredictiveCore(cfg)
        self.byte_head = BytePatchHead(cfg)
        self.phys_dec = PhysicsDecoder(cfg)
        self.value_head = ValueHead(cfg)
        self.binding_head = BindingHead(cfg)

    @property
    def device(self) -> torch.device:
        """Device of the parameters."""
        return next(self.parameters()).device

    # ------------------------------------------------------------------ encoding helpers
    def _text_x(self, patches: torch.Tensor) -> torch.Tensor:
        """Byte patches ``[B, T, P]`` -> core input ``[B, T, D]``."""
        return self.byte_enc(patches) + self.modality(MODALITY_TEXT)

    def _phys_x(self, obs: torch.Tensor, actions: torch.Tensor, mask: torch.Tensor,
                params: dict[str, torch.Tensor]) -> tuple[torch.Tensor, torch.Tensor]:
        """(obs ``[B, T, N, 4]``, actions ``[B, T, 3]``) -> (core input ``[B, T, D]``,
        ball features ``[B, T, N, F]``)."""
        feats = self.phys_enc.ball_features(obs, params)
        x = (self.phys_enc(obs, mask, params, feats=feats)
             + self.act_enc(actions, obs, mask, params, feats=feats)
             + self.modality(MODALITY_PHYS))
        return x, feats

    def _fact_x(self, codes: torch.Tensor) -> torch.Tensor:
        """Fact codes ``[..., K]`` -> core input ``[..., D]``."""
        return self.fact_enc(codes) + self.modality(MODALITY_FACT)

    def _prep_state(self, st: CoreState | None, B: int, reset: torch.Tensor | None) -> CoreState:
        """Carried state on the model device with ``reset`` rows zeroed (zeros when None)."""
        dev = self.device
        if st is None:
            return self.init_state(B, dev)
        st = st.to(dev)
        if st.batch_size != B:
            raise ValueError(f"carried state has {st.batch_size} rows, batch has {B}")
        if reset is not None:
            st = st.reset_rows(reset.to(dev))
        return st

    # ------------------------------------------------------------------ per-stream core terms
    def _core_terms(self, stream: str, x: torch.Tensor, out: CoreOutput, valid: torch.Tensor,
                    lat_valid: torch.Tensor, diag: dict[str, float],
                    with_diagnostics: bool) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Latent, vc and balance terms of one stream (unweighted) and its diagnostics.

        x ``[B, T, D]`` encoded input, valid ``[B, T]`` positions that count,
        lat_valid ``[B, T]`` positions that count in the latent loss.
        vc is the mean of ``vc_loss`` over x and every level's y.
        """
        cfg = self.cfg
        lat = L.latent_mse(out.pred, out.target, lat_valid)
        zs = [x] + list(out.y)
        vc = torch.stack([L.vc_loss(z[valid], cfg.vc_gamma, cfg.vc_cov_weight) for z in zs]).mean()
        bal = torch.stack([L.router_balance(p, g, valid) for p, g in zip(out.router_probs, out.gates)]).sum()
        if with_diagnostics:
            with torch.no_grad():
                for l in range(cfg.n_levels):
                    p = out.router_probs[l][valid]
                    sel = (out.gates[l][valid] > 0).float()
                    diag[f"{stream}/router_entropy/l{l}"] = _mean_or_zero(
                        -(p * p.clamp_min(1e-12).log()).sum(dim=-1))
                    diag[f"{stream}/column_usage_max/l{l}"] = (
                        float((sel.sum(dim=0) / sel.sum()).max()) if sel.numel() and float(sel.sum()) > 0 else 0.0)
                    diag[f"{stream}/moment_rate/l{l}"] = _mean_or_zero(out.moments[:, :, l][valid])
                    diag[f"{stream}/surprise/l{l}"] = _mean_or_zero(out.surprise[:, :, l][valid])
                    diag[f"{stream}/latent_mse/l{l}"] = float(
                        L.latent_mse([out.pred[l]], [out.target[l]], lat_valid))
                    diag[f"{stream}/plastic_F_norm/l{l}"] = (
                        _mean_or_zero(out.state.F[l].flatten(-2).norm(dim=-1)) if out.state.F else 0.0)
                    yv = out.y[l][valid]
                    diag[f"{stream}/y_std_min/l{l}"] = float(yv.std(dim=0).min()) if yv.shape[0] >= 2 else 0.0
        return lat, vc, bal

    @staticmethod
    def _mem_diag(stream: str, out: CoreOutput, valid: torch.Tensor, diag: dict[str, float]) -> None:
        """``<stream>/mem_top_sim`` and ``<stream>/mem_weight_entropy`` (0 without a bank)."""
        with torch.no_grad():
            w = out.mem_weights[valid]
            diag[f"{stream}/mem_top_sim"] = _mean_or_zero(out.mem_top_sim[valid])
            diag[f"{stream}/mem_weight_entropy"] = _mean_or_zero(
                -(w * w.clamp_min(1e-12).log()).sum(dim=-1))

    # ------------------------------------------------------------------ training
    def forward(self, batch: dict[str, Any], state: dict[str, CoreState] | None = None,
                memory: MemoryBank | None = None, moment_gain: float | None = None,
                with_diagnostics: bool = True) -> ModelOutput:
        """Run every stream present in ``batch`` and return losses and diagnostics.

        batch keys (each optional, see INTERFACES_S11.md section 3):
          "text":  {"bytes": long [B, (T+1)*P], "reset": bool [B]}
          "phys":  {"obs": [B, T+1, N, 4], "mask": bool [B, N], "actions": [B, T, 3],
                    "params": {...}, "value_target": [B, T], "valid": bool [B, T],
                    "reset": bool [B]}
          "align": {"patches": long [B, Ta, P], "n_patches": long [B],
                    "s_code", "r1_code", ..., "o_code": [B, K], "o_mask": [B],
                    "fact_code": [B, K], "fact_mask": [B], "kind": list[str]}
        state: carried ``CoreState`` per stateful stream (missing = zeros);
        rows with ``reset`` True are zeroed before the chunk. The first step
        after a reset (or of a fresh zero state) is excluded from the latent
        loss. ``moment_gain`` defaults to ``cfg.moment_gain``.
        ``with_diagnostics`` False skips the diagnostics floats (faster).

        latent, vc and bal are averaged over the streams present (each
        stream's latent is the sum over levels, bal the sum over levels, vc
        the mean over x and the L level states).
        """
        cfg = self.cfg
        gain = cfg.moment_gain if moment_gain is None else float(moment_gain)
        dev = self.device
        state = state or {}
        P = cfg.patch_bytes
        parts: dict[str, torch.Tensor] = {}
        diag: dict[str, float] = {}
        new_state: dict[str, CoreState] = {}
        moments: dict[str, torch.Tensor] = {}
        lat_terms, vc_terms, bal_terms = [], [], []

        if "text" in batch:
            tb = batch["text"]
            byts = tb["bytes"].to(dev).long()
            B, nbytes = byts.shape
            if nbytes % P or nbytes < 2 * P:
                raise ValueError(f"text bytes length {nbytes} must be (T+1)*P with T >= 1, P={P}")
            T = nbytes // P - 1
            inp = byts[:, :T * P].reshape(B, T, P)
            tgt = byts[:, P:].reshape(B, T, P)
            st = self._prep_state(state.get("text"), B, tb.get("reset"))
            x = self._text_x(inp)
            out = self.core(x, st, memory, gain)
            logits = self.byte_head(out.readout, tgt)
            parts["byte_ce"] = L.byte_ce(logits, tgt)
            valid = torch.ones(B, T, dtype=torch.bool, device=dev)
            lat_valid = valid.clone()
            lat_valid[:, 0] = st.steps > 0
            lat, vc, bal = self._core_terms("text", x, out, valid, lat_valid, diag, with_diagnostics)
            lat_terms.append(lat), vc_terms.append(vc), bal_terms.append(bal)
            if with_diagnostics:
                diag["text/bpb"] = float(parts["byte_ce"].detach()) / math.log(2.0)
                self._mem_diag("text", out, valid, diag)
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
            st = self._prep_state(state.get("phys"), B, pb.get("reset"))
            obs_in = obs[:, :T]
            x, feats = self._phys_x(obs_in, actions, mask, params)
            out = self.core(x, st, None, gain)
            pred_next = self.phys_dec(out.readout, obs_in, mask, params, ball_features=feats)
            parts["phys"] = L.phys_obs_mse(pred_next, obs[:, 1:], mask, tuple(cfg.phys_obs_scale), valid)
            value = self.value_head(out.readout)
            vt = pb.get("value_target")
            if vt is not None:
                parts["value"] = L.value_mse(value, vt.to(dev).float(), valid)
            lat_valid = valid.clone()
            lat_valid[:, 0] &= st.steps > 0
            lat, vc, bal = self._core_terms("phys", x, out, valid, lat_valid, diag, with_diagnostics)
            lat_terms.append(lat), vc_terms.append(vc), bal_terms.append(bal)
            if with_diagnostics:
                with torch.no_grad():
                    w = (mask[:, None, :] & valid[:, :, None])                       # [B,T,N]
                    d = (pred_next - obs[:, 1:]).float()
                    pos_se = d[..., 0:2].pow(2).sum(dim=-1)[w]
                    vel_se = d[..., 2:4].pow(2).sum(dim=-1)[w]
                    diag["phys/pos_rmse_m"] = math.sqrt(_mean_or_zero(pos_se))
                    diag["phys/vel_rmse_mps"] = math.sqrt(_mean_or_zero(vel_se))
                    diag["phys/value_rmse_m"] = (math.sqrt(float(parts["value"].detach())) if "value" in parts else 0.0)
            new_state["phys"] = out.state
            moments["phys"] = out.moments.detach()

        if "align" in batch:
            ab = batch["align"]
            patches = ab["patches"].to(dev).long()
            n = ab["n_patches"].to(dev).long()
            B, Ta, _ = patches.shape
            x = self._text_x(patches)
            fm = ab.get("fact_mask")
            fm = torch.zeros(B, dtype=torch.bool, device=dev) if fm is None else fm.to(dev).float() > 0.5
            if bool(fm.any()):
                x = torch.cat([x, torch.zeros_like(x[:, :1])], dim=1)
                fe = self._fact_x(ab["fact_code"].to(dev).float())                       # [B, D]
                at = (torch.arange(Ta + 1, device=dev)[None, :] == n[:, None]) & fm[:, None]
                x = torch.where(at[..., None], fe[:, None, :].to(x.dtype), x)
            T = x.shape[1]
            seq_len = n + fm.long()
            t_idx = torch.arange(T, device=dev)[None, :]
            valid = t_idx < seq_len[:, None]
            lat_valid = valid & (t_idx >= 1)
            out = self.core(x, None, memory, gain)
            rep = out.readout[torch.arange(B, device=dev), (n - 1).clamp_min(0)]
            codes = self.binding_head(rep)
            targets = {s: ab[f"{s}_code"].to(dev).float() for s in codes if f"{s}_code" in ab}
            weight = {"o": ab["o_mask"].to(dev).float()} if "o_mask" in ab else {}
            parts["bind"] = L.binding_cosine(codes, targets, weight)
            lat, vc, bal = self._core_terms("align", x, out, valid, lat_valid, diag, with_diagnostics)
            lat_terms.append(lat), vc_terms.append(vc), bal_terms.append(bal)
            if with_diagnostics:
                with torch.no_grad():
                    for s, tgt_code in targets.items():
                        cos = nn.functional.cosine_similarity(codes[s].float(), tgt_code, dim=-1)
                        if s == "o" and "o" in weight:
                            wv = weight["o"] > 0.5
                            diag["align/bind_cos_o"] = _mean_or_zero(cos[wv])
                        else:
                            diag[f"align/bind_cos_{s}"] = _mean_or_zero(cos)
                    self._mem_diag("align", out, valid, diag)
            moments["align"] = out.moments.detach()

        if not lat_terms:
            raise ValueError("batch holds none of the streams 'text', 'phys', 'align'")
        parts["latent"] = torch.stack(lat_terms).mean()
        parts["vc"] = torch.stack(vc_terms).mean()
        parts["bal"] = torch.stack(bal_terms).mean()
        loss = L.total_loss(parts, cfg)
        return ModelOutput(loss=loss, losses=parts, diagnostics=diag, state=new_state, moments=moments)

    def init_state(self, batch_size: int, device: torch.device | str | None = None) -> CoreState:
        """Zero ``CoreState`` for ``batch_size`` rows."""
        return self.core.init_state(batch_size, device if device is not None else self.device)

    # ------------------------------------------------------------------ inference
    def new_session(self, batch_size: int = 1, device: torch.device | str | None = None,
                    moment_gain: float | None = None, session_id: str = "") -> SessionState:
        """Fresh ``SessionState`` (zero h and F)."""
        gain = self.cfg.moment_gain if moment_gain is None else float(moment_gain)
        return SessionState(core=self.init_state(batch_size, device), session_id=session_id,
                            moment_gain=gain)

    @staticmethod
    def _log_moments(session: SessionState, moments: torch.Tensor, col_err: torch.Tensor) -> int:
        """Append the events of moments ``[B, T, L, M]`` (step indices start at
        ``session.steps``) to ``session.moment_log``; returns the event count."""
        any_ev = moments.any(dim=-1)                                   # [B,T,L]
        hits = torch.nonzero(any_ev, as_tuple=False).tolist()
        if not hits:
            return 0
        mom = moments.cpu()
        ce = col_err.detach().float().cpu()
        for b, t, l in hits:
            cols = torch.nonzero(mom[b, t, l], as_tuple=False)[:, 0].tolist()
            session.moment_log.append({"step": session.steps + t, "row": b, "level": l, "columns": cols,
                                       "col_err": [float(ce[b, t, l, c]) for c in cols]})
        return len(hits)

    @torch.no_grad()
    def step(self, session: SessionState, inputs: dict[str, torch.Tensor],
             memory: MemoryBank | None = None) -> StepOutput:
        """Consume ONE step in place on ``session`` and return the core output.

        ``inputs`` holds exactly one modality:
          {"patch": long [B, P]}                                       text
          {"obs": [B, N, 4], "mask": bool [B, N], "params": {...},
           "action": [B, 3]}                                           physics
          {"fact": [B, K]}                                             fact code
        Moment events are appended to ``session.moment_log``. Physics steps
        read no memory.
        """
        dev = self.device
        mem = memory
        if "patch" in inputs:
            x = self._text_x(inputs["patch"].to(dev).long()[:, None])[:, 0]
        elif "obs" in inputs:
            obs = inputs["obs"].to(dev).float()[:, None]
            act = inputs.get("action")
            act = (torch.tensor([-1.0, 0.0, 0.0], device=dev).expand(obs.shape[0], 3)
                   if act is None else act.to(dev).float())
            params = {k: v.to(dev) for k, v in inputs["params"].items()}
            x, _ = self._phys_x(obs, act[:, None], inputs["mask"].to(dev).bool(), params)
            x = x[:, 0]
            mem = None
        elif "fact" in inputs:
            x = self._fact_x(inputs["fact"].to(dev).float())
        else:
            raise ValueError("step inputs need one of 'patch', 'obs', 'fact'")
        new, out = self.core.step(session.core.to(dev), x, mem, session.moment_gain)
        session.core = new
        self._log_moments(session, out.moments[:, None], out.col_err[:, None])
        session.steps += 1
        session.calls += 1
        return out

    @torch.no_grad()
    def read_text(self, session: SessionState, text: str | bytes,
                  memory: MemoryBank | None = None) -> dict[str, float]:
        """Teacher-forced pass of ``text`` (UTF-8, padded to whole patches)
        through the session (fast weights update and persist). Returns
        {"nll_nats": total over predicted bytes, "n_bytes": bytes predicted,
        "bpb": bits per byte, "moments": events}. Equal to forward with the
        session state and ``moment_gain``.

        Every patch is consumed; patch t+1 is predicted from the readout at
        t, so the first patch is not scored and pad bytes of the last patch
        are not counted. With B > 1 session rows the text is fed to every
        row and the totals are summed over rows.
        """
        dev = self.device
        P = self.cfg.patch_bytes
        raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
        if not raw:
            return {"nll_nats": 0.0, "n_bytes": 0.0, "bpb": float("nan"), "moments": 0.0}
        patches, _ = bytes_to_patches([raw], P)
        B = session.core.batch_size
        patches = patches.to(dev).expand(B, -1, -1)
        T = patches.shape[1]
        x = self._text_x(patches)
        out = self.core(x, session.core.to(dev), memory, session.moment_gain)
        nll, nb = 0.0, 0.0
        if T >= 2:
            tgt = patches[:, 1:]
            logits = self.byte_head(out.readout[:, :-1], tgt)
            ce = nn.functional.cross_entropy(logits.reshape(-1, 256), tgt.reshape(-1),
                                             reduction="none").view(B, T - 1, P)
            pos = (torch.arange(1, T, device=dev)[:, None] * P + torch.arange(P, device=dev)[None, :])
            real = (pos < len(raw)).float()[None]
            nll = float((ce * real).sum())
            nb = float(real.sum()) * B
        session.core = out.state.detach()
        events = self._log_moments(session, out.moments, out.col_err)
        session.steps += T
        session.calls += 1
        bpb = nll / nb / math.log(2.0) if nb > 0 else float("nan")
        return {"nll_nats": nll, "n_bytes": nb, "bpb": bpb, "moments": float(events)}

    @torch.no_grad()
    def text_nll(self, byte_chunk: torch.Tensor, state: CoreState | None = None,
                 memory: MemoryBank | None = None) -> tuple[torch.Tensor, torch.Tensor, CoreState]:
        """Teacher-forced next-patch NLL for evaluation.

        byte_chunk: long ``[B, (T+1)*P]`` (same layout as batch["text"]["bytes"]).
        Returns ``(nll_nats [B], n_bytes [B], new_state)`` where nll is summed
        over the T*P predicted bytes of each row. Uses ``cfg.moment_gain``
        like ``forward``.
        """
        dev = self.device
        P = self.cfg.patch_bytes
        byts = byte_chunk.to(dev).long()
        B, nbytes = byts.shape
        if nbytes % P or nbytes < 2 * P:
            raise ValueError(f"byte chunk length {nbytes} must be (T+1)*P with T >= 1, P={P}")
        T = nbytes // P - 1
        inp = byts[:, :T * P].reshape(B, T, P)
        tgt = byts[:, P:].reshape(B, T, P)
        st = None if state is None else state.to(dev)
        out = self.core(self._text_x(inp), st, memory, self.cfg.moment_gain)
        logits = self.byte_head(out.readout, tgt)
        ce = nn.functional.cross_entropy(logits.reshape(-1, 256), tgt.reshape(-1), reduction="none")
        nll = ce.view(B, T * P).sum(dim=1)
        return nll, torch.full((B,), T * P, dtype=torch.long, device=dev), out.state

    @torch.no_grad()
    def encode_sentences(self, texts: Sequence[str], memory: MemoryBank | None = None,
                         max_bytes: int = 256) -> torch.Tensor:
        """Sentence representations ``[B, D]``: readout at the last real patch
        of each text (fresh zero state per text; ``encoders.bytes_to_patches``).
        Rows are processed together; padding comes after the last real patch,
        so it never changes the representation."""
        dev = self.device
        patches, n = bytes_to_patches(list(texts), self.cfg.patch_bytes, max_bytes)
        patches, n = patches.to(dev), n.to(dev)
        out = self.core(self._text_x(patches), None, memory, self.cfg.moment_gain)
        return out.readout[torch.arange(patches.shape[0], device=dev), n - 1].float()

    @torch.no_grad()
    def parse_codes(self, texts: Sequence[str], memory: MemoryBank | None = None,
                    max_bytes: int = 256) -> dict[str, torch.Tensor]:
        """``BindingHead`` on ``encode_sentences``: slot name ("s", "r1", ...,
        "o") -> ``[B, K]`` float32 on CPU. Used by ``Reasoner.parse_learned``."""
        rep = self.encode_sentences(texts, memory, max_bytes)
        return {k: v.float().cpu() for k, v in self.binding_head(rep).items()}

    @torch.no_grad()
    def rollout_physics(self, obs: torch.Tensor, actions: torch.Tensor, mask: torch.Tensor,
                        params: dict[str, torch.Tensor], horizon: int) -> torch.Tensor:
        """Open-loop physics rollout in real units.

        obs ``[B, T0+1, N, 4]``: observed context (T0 >= 0 warm-up steps are
        teacher-forced); actions ``[B, T0+horizon, 3]`` (actions[:, t] is
        applied to obs t); returns predicted obs ``[B, horizon+1, N, 4]``
        where index 0 is obs[:, T0] and index j the prediction j steps
        later, each step fed the previous prediction. Padded balls stay 0.
        """
        dev = self.device
        gain = self.cfg.moment_gain
        obs = obs.to(dev).float()
        actions = actions.to(dev).float()
        mask = mask.to(dev).bool()
        params = {k: v.to(dev) for k, v in params.items()}
        B, T1 = obs.shape[:2]
        T0 = T1 - 1
        if actions.shape[1] < T0 + horizon:
            raise ValueError("actions must cover T0 + horizon steps")
        st = self.init_state(B, dev)
        if T0 > 0:
            x, _ = self._phys_x(obs[:, :T0], actions[:, :T0], mask, params)
            st = self.core(x, st, None, gain).state
        keep = mask[:, :, None]
        cur = torch.where(keep, obs[:, T0], torch.zeros_like(obs[:, T0]))
        preds = [cur]
        for j in range(int(horizon)):
            x, feats = self._phys_x(cur[:, None], actions[:, T0 + j][:, None], mask, params)
            st, so = self.core.step(st, x[:, 0], None, gain)
            nxt = self.phys_dec(so.readout[:, None], cur[:, None], mask, params, ball_features=feats)[:, 0]
            cur = torch.where(keep, nxt, torch.zeros_like(nxt))
            preds.append(cur)
        return torch.stack(preds, dim=1)

    # ------------------------------------------------------------------ bookkeeping
    def num_parameters(self, trainable_only: bool = True) -> int:
        """Number of parameters (fast weights F are not parameters)."""
        return sum(p.numel() for p in self.parameters() if p.requires_grad or not trainable_only)

    def parameter_groups(self, weight_decay: float) -> list[dict[str, Any]]:
        """AdamW groups: weights of Linear/Conv with ``weight_decay``; biases,
        norms, embeddings, router temperatures, eta/lambda with 0.
        ``PlasticLayer.W_slow`` and the causal byte head's prefix weight are
        matrices and decay too. Each group carries a "name" key."""
        decay, no_decay = [], []
        for _, mod in self.named_modules():
            for pname, p in mod.named_parameters(recurse=False):
                if not p.requires_grad:
                    continue
                is_matrix = (isinstance(mod, (nn.Linear, nn.Conv1d)) and pname == "weight") \
                    or pname in ("W_slow", "prefix")
                (decay if is_matrix else no_decay).append(p)
        return [{"params": decay, "weight_decay": float(weight_decay), "name": "decay"},
                {"params": no_decay, "weight_decay": 0.0, "name": "no_decay"}]

    def save_checkpoint(self, path: str, **extra: Any) -> None:
        """Atomically write a checkpoint (tmp file + ``os.replace``).

        Payload: {"format": CHECKPOINT_FORMAT, "format_version":
        CHECKPOINT_VERSION, "ucm_version": str, "model_config":
        cfg.to_dict(), "model_state": state_dict()} plus ``extra`` (the
        trainer adds optimizer, scheduler, scaler, step, train_config, rng,
        loaders, carry_state, git, data, created_utc). ``extra`` keys may not
        shadow the model keys.
        """
        from .. import __version__
        payload: dict[str, Any] = {
            "format": CHECKPOINT_FORMAT, "format_version": CHECKPOINT_VERSION,
            "ucm_version": __version__, "model_config": self.cfg.to_dict(),
            "model_state": self.state_dict(),
        }
        clash = sorted(set(extra) & set(payload))
        if clash:
            raise ValueError(f"extra checkpoint keys shadow model keys: {clash}")
        payload.update(extra)
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".pt")
        os.close(fd)
        try:
            torch.save(payload, tmp)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    @classmethod
    def load_checkpoint(cls, path: str, map_location: str | torch.device = "cpu",
                        strict: bool = True) -> tuple["UnifiedModel", dict[str, Any]]:
        """Rebuild the model from ``model_config``, load ``model_state`` and
        return ``(model, payload)``. Raises ValueError on a wrong ``format``
        or a newer ``format_version``. Uses ``torch.load(weights_only=False)``
        only on files the caller trusts (own run directories)."""
        payload = torch.load(path, map_location=map_location, weights_only=False)
        if not isinstance(payload, dict) or payload.get("format") != CHECKPOINT_FORMAT:
            raise ValueError(f"{path} is not a {CHECKPOINT_FORMAT} file")
        version = int(payload.get("format_version", -1))
        if version > CHECKPOINT_VERSION:
            raise ValueError(f"{path} has format_version {version}; this code reads up to {CHECKPOINT_VERSION}")
        cfg = ModelConfig.from_dict(payload["model_config"])
        model = cls(cfg)
        model.load_state_dict(payload["model_state"], strict=strict)
        if isinstance(map_location, (str, torch.device)):
            model = model.to(map_location)
        return model, payload
