"""Output heads of the unified model (owner: MODEL).

All heads read the core's ``readout`` ``[B, T, D]`` (or ``[B, D]`` in step
mode), except ``NextLatentHead``, which is the top-down predictor used
inside ``core.RecurrentLevel`` (its error feeds the level above, so it must
live in the core's dataflow).

* ``BytePatchHead``   -- next patch: P softmaxes over 256 byte values.
* ``NextLatentHead``  -- next latent of the level below (per level).
* ``PhysicsDecoder``  -- next observation per ball, in real units.
* ``ValueHead``       -- physics value (discounted negative distance of ball 0
  to the box centre, in m; see INTERFACES_S11.md).
* ``BindingHead``     -- sentence representation -> subject, relation slot(s)
  and object codes in hypervector space (length K).
"""

from __future__ import annotations

import torch
from torch import nn

from .config import ModelConfig
from .encoders import BALL_FEATURES


class BytePatchHead(nn.Module):
    """Predicts the P bytes of the next patch from ``readout``.

    ``patch_decoder == "parallel"``: logits for all P bytes from readout alone.
    ``patch_decoder == "causal"``: byte j's logits also see the embeddings of
    target bytes 0..j-1 (teacher forcing in ``forward``; sequential in
    ``generate``), still one 256-way softmax per byte. Bits per byte are the
    mean cross entropy of these P softmaxes divided by ln 2.

    Per byte position j: ``z_j = W_in readout + pos_j (+ sum_{i<j} W_{j,i} emb(t_i))``,
    ``logits_j = W_out GELU(LayerNorm(z_j))`` (W_out shared over j).
    """

    def __init__(self, cfg: ModelConfig):
        """Build the head (MLP width D; output 256 per byte position)."""
        super().__init__()
        D, P, E = cfg.d_model, cfg.patch_bytes, cfg.byte_embed_dim
        self.P, self.E, self.causal = P, E, cfg.patch_decoder == "causal"
        self.inp = nn.Linear(D, D)
        self.pos = nn.Parameter(torch.zeros(P, D))
        nn.init.normal_(self.pos, std=0.02)
        self.norm = nn.LayerNorm(D)
        self.act = nn.GELU()
        self.out = nn.Linear(D, 256)
        if self.causal:
            self.embed = nn.Embedding(256, E)
            nn.init.normal_(self.embed.weight, std=1.0)
            # prefix weight [P(target j), P(source i), E, D]; only i < j is used
            self.prefix = nn.Parameter(torch.randn(P, P, E, D) / (E * max(P - 1, 1)) ** 0.5)
            self.register_buffer("prefix_mask", torch.tril(torch.ones(P, P), diagonal=-1), persistent=False)

    def _logits(self, readout: torch.Tensor, target: torch.Tensor | None) -> torch.Tensor:
        """Logits ``[..., P, 256]`` from readout ``[..., D]`` and target ``[..., P]``."""
        z = self.inp(readout)[..., None, :] + self.pos                 # [..., P, D]
        if self.causal:
            if target is None:
                raise ValueError("causal BytePatchHead needs the target bytes (teacher forcing)")
            e = self.embed(target)                                     # [..., P, E]
            w = self.prefix * self.prefix_mask[:, :, None, None].to(self.prefix.dtype)
            z = z + torch.einsum("...ie,jied->...jd", e.to(w.dtype), w).to(z.dtype)
        return self.out(self.act(self.norm(z)))

    def forward(self, readout: torch.Tensor, target: torch.Tensor | None = None) -> torch.Tensor:
        """readout ``[B, T, D]``, target ``[B, T, P]`` long (required when
        causal) -> logits ``[B, T, P, 256]`` (float32 under autocast)."""
        return self._logits(readout, target).float()

    @torch.no_grad()
    def generate(self, readout: torch.Tensor, temperature: float = 0.0,
                 generator: torch.Generator | None = None) -> torch.Tensor:
        """Decode one patch per row: readout ``[B, D]`` -> bytes ``[B, P]``
        long. temperature 0 = greedy (deterministic); otherwise sample with
        ``generator``."""
        B = readout.shape[0]
        out = torch.zeros(B, self.P, dtype=torch.long, device=readout.device)

        def pick(logits: torch.Tensor) -> torch.Tensor:
            if temperature <= 0.0:
                return logits.argmax(dim=-1)
            probs = torch.softmax(logits / float(temperature), dim=-1)
            return torch.multinomial(probs.reshape(-1, 256), 1, generator=generator).view(probs.shape[:-1])

        if not self.causal:
            return pick(self._logits(readout, None).float())
        for j in range(self.P):
            out[:, j] = pick(self._logits(readout, out).float()[:, j])
        return out


class NextLatentHead(nn.Module):
    """Top-down predictor TD_l: MLP ``in_dim -> td_hidden -> out_dim`` (GELU)."""

    def __init__(self, in_dim: int, hidden: int, out_dim: int):
        """Build the two linear layers."""
        super().__init__()
        self.fc1 = nn.Linear(in_dim, hidden)
        self.act = nn.GELU()
        self.fc2 = nn.Linear(hidden, out_dim)

    def forward(self, h: torch.Tensor) -> torch.Tensor:
        """``[..., in_dim] -> [..., out_dim]``."""
        return self.fc2(self.act(self.fc1(h)))


class PhysicsDecoder(nn.Module):
    """Next observation per ball (permutation-equivariant, real units).

    For every ball: MLP(concat(ball features at t, readout_t)) -> normalised
    delta (dx, dy, dvx, dvy); then
    ``next = obs_t + delta * (half box size, half box size, vel_scale, vel_scale)``.
    Padded balls output their input unchanged (delta 0).
    """

    def __init__(self, cfg: ModelConfig):
        """Build the per-ball MLP (width ``cfg.phys_hidden``)."""
        super().__init__()
        Hp = cfg.phys_hidden
        self.vel_scale = float(cfg.phys_vel_scale)
        self.ctx = nn.Linear(cfg.d_model, Hp)
        self.ball = nn.Linear(BALL_FEATURES, Hp)
        self.mlp = nn.Sequential(nn.GELU(), nn.Linear(Hp, Hp), nn.GELU(), nn.Linear(Hp, 4))
        nn.init.zeros_(self.mlp[-1].weight)
        nn.init.zeros_(self.mlp[-1].bias)

    def forward(self, readout: torch.Tensor, obs: torch.Tensor, mask: torch.Tensor,
                params: dict[str, torch.Tensor], ball_features: torch.Tensor | None = None) -> torch.Tensor:
        """readout ``[B, T, D]``, obs ``[B, T, N, 4]`` (m, m, m/s, m/s), mask
        ``[B, N]``, params (see ``encoders``) -> predicted next obs
        ``[B, T, N, 4]`` in the same units. ``ball_features`` (from
        ``PhysicsEncoder.ball_features``) may be passed to avoid recomputing."""
        from .encoders import ball_features as _bf
        obs = obs.float()
        if ball_features is None:
            ball_features = _bf(obs, params, self.vel_scale)
        z = self.ball(ball_features) + self.ctx(readout)[:, :, None, :]   # [B,T,N,Hp]
        delta = self.mlp(z).float()                                    # [B,T,N,4] normalised
        half = params["box"].to(obs.device).float()[:, None, None, :] * 0.5   # [B,1,1,2] m
        scale = torch.cat([half, torch.full_like(half, self.vel_scale)], dim=-1)  # [B,1,1,4]
        m = mask.to(obs.device).bool()[:, None, :, None]
        return obs + torch.where(m, delta * scale, torch.zeros_like(delta))


class ValueHead(nn.Module):
    """readout -> scalar value in m (MLP D -> value_hidden -> 1)."""

    def __init__(self, cfg: ModelConfig):
        """Build the MLP."""
        super().__init__()
        self.mlp = nn.Sequential(nn.Linear(cfg.d_model, cfg.value_hidden), nn.GELU(),
                                 nn.Linear(cfg.value_hidden, 1))

    def forward(self, readout: torch.Tensor) -> torch.Tensor:
        """``[B, T, D] -> [B, T]`` (or ``[B, D] -> [B]``), value in m."""
        return self.mlp(readout)[..., 0].float()


class BindingHead(nn.Module):
    """Sentence representation -> role codes in hypervector space.

    MLP D -> binding_hidden -> (2 + R) * K with R = ``binding_relation_slots``.
    Outputs are unnormalised; the loss and the clean-up use cosine
    similarity. Slots: "s" subject, "r1".."rR" relations in chain order
    (a slot with no relation should match the relation code ``NO_RELATION``
    of ``ucm.reason``), "o" object.
    """

    def __init__(self, cfg: ModelConfig):
        """Build the MLP."""
        super().__init__()
        self.K, self.R = cfg.hv_dim, cfg.binding_relation_slots
        self.mlp = nn.Sequential(nn.Linear(cfg.d_model, cfg.binding_hidden), nn.GELU(),
                                 nn.Linear(cfg.binding_hidden, (2 + self.R) * self.K))

    def slot_names(self) -> list[str]:
        """``["s", "r1", ..., "rR", "o"]``."""
        return ["s"] + [f"r{i + 1}" for i in range(self.R)] + ["o"]

    def forward(self, rep: torch.Tensor) -> dict[str, torch.Tensor]:
        """rep ``[B, D]`` -> dict slot name -> ``[B, K]``."""
        out = self.mlp(rep).float().view(*rep.shape[:-1], 2 + self.R, self.K)
        return {name: out[..., i, :] for i, name in enumerate(self.slot_names())}
