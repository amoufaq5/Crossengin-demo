"""Encoders into the shared ``d_model`` space (owner: MODEL).

Every encoder maps one modality to vectors of width D = ``cfg.d_model``:

* ``ByteEncoder``    -- text as raw UTF-8 bytes in fixed patches of P bytes:
  byte embedding (256 x E) -> 1-D conv over the P bytes of a patch (kernel
  ``byte_conv_kernel``, "same" padding, GELU) -> flatten (P*E) -> linear -> D.
* ``PhysicsEncoder`` -- permutation-invariant set encoder over balls with a
  mask: per-ball MLP on normalised features -> masked mean and masked max
  pooling -> linear -> D. Padded balls never change the output.
* ``ActionEncoder``  -- small MLP over (has_action, impulse / mass in m/s,
  features of the target ball) -> D; zero-impulse "no action" rows map to a
  learned no-action vector.
* ``FactEncoder``    -- linear map of a hypervector fact code
  (``ucm.hv.fact_code``: roles bound to item codes, length K) -> D.
* ``ModalityEmbedding`` -- learned (3, D) table added to the encoder output:
  index 0 text, 1 physics, 2 fact (``MODALITY_*``).

Units (inputs): positions in m, velocities in m/s, impulses in kg*m/s, radius
in m, mass in kg, box size in m, gravity in m/s^2, friction in 1/s, dt in s.
The encoders normalise internally (positions relative to the box centre over
half the box size; velocities over ``cfg.phys_vel_scale``).

Physics ``params`` dict (all float32 tensors, same device as ``obs``):
``radius`` [B, N] m, ``mass`` [B, N] kg, ``box`` [B, 2] m (width, height),
``gravity`` [B] m/s^2, ``restitution`` [B], ``friction`` [B] 1/s, ``dt`` [B] s.
"""

from __future__ import annotations

from typing import Sequence

import torch
from torch import nn

from .config import ModelConfig

MODALITY_TEXT = 0
MODALITY_PHYS = 1
MODALITY_FACT = 2

#: Byte used to pad a text to a whole number of patches. Normalised wiki text
#: never contains 0x00 (``ucm.data.wiki.normalize_text`` strips it).
PAD_BYTE = 0


#: Number of normalised per-ball features returned by ``PhysicsEncoder.ball_features``:
#: x, y, vx, vy, radius, mass, box width, box height, gravity, restitution, friction, dt.
BALL_FEATURES = 12


def bytes_to_patches(texts: Sequence[str | bytes], patch_bytes: int,
                     max_bytes: int | None = None) -> tuple[torch.Tensor, torch.Tensor]:
    """Encode texts as UTF-8 and cut them into patches of ``patch_bytes`` bytes.

    Each text is truncated to ``max_bytes`` bytes (when given, rounded down to
    a whole number of patches), then right-padded with ``PAD_BYTE`` to a whole
    number of patches, and all rows are padded to the longest row.

    Returns ``(patches, n_patches)``: LongTensor ``[B, T, P]`` with values in
    0..255 and LongTensor ``[B]`` with the number of patches that hold at
    least one real byte (>= 1; an empty text gives one all-pad patch).
    Deterministic; runs on CPU.
    """
    P = int(patch_bytes)
    if P < 1:
        raise ValueError("patch_bytes must be >= 1")
    limit = None
    if max_bytes is not None:
        limit = (int(max_bytes) // P) * P
        if limit < P:
            raise ValueError("max_bytes must hold at least one patch")
    rows: list[bytes] = []
    for t in texts:
        b = t.encode("utf-8") if isinstance(t, str) else bytes(t)
        if limit is not None:
            b = b[:limit]
        rows.append(b)
    n_patches = [max(1, -(-len(b) // P)) for b in rows]
    T = max(n_patches) if n_patches else 1
    out = torch.full((len(rows), T * P), PAD_BYTE, dtype=torch.long)
    for i, b in enumerate(rows):
        if b:
            out[i, :len(b)] = torch.tensor(list(b), dtype=torch.long)
    return out.view(len(rows), T, P), torch.tensor(n_patches, dtype=torch.long)


class ByteEncoder(nn.Module):
    """Byte patches -> D. Input LongTensor ``[B, T, P]`` (0..255), output ``[B, T, D]``."""

    def __init__(self, cfg: ModelConfig):
        """Build the byte embedding (256 x E), conv (E -> E, kernel
        ``cfg.byte_conv_kernel``) and output linear (P*E -> D)."""
        super().__init__()
        E, P = cfg.byte_embed_dim, cfg.patch_bytes
        self.patch_bytes = P
        self.embed = nn.Embedding(256, E)
        nn.init.normal_(self.embed.weight, std=1.0)
        k = cfg.byte_conv_kernel
        # "same" padding for odd and even kernels (left gets the extra pad for even ones)
        self.pad = ((k - 1) - (k - 1) // 2, (k - 1) // 2)
        self.conv = nn.Conv1d(E, E, kernel_size=k)
        self.act = nn.GELU()
        self.proj = nn.Linear(P * E, cfg.d_model)

    def forward(self, patches: torch.Tensor) -> torch.Tensor:
        """Encode ``patches`` [B, T, P] (long) into ``[B, T, D]`` float."""
        B, T, P = patches.shape
        e = self.embed(patches.reshape(B * T, P))                      # [BT, P, E]
        c = nn.functional.pad(e.transpose(1, 2), self.pad)            # [BT, E, P+k-1]
        c = self.act(self.conv(c)).transpose(1, 2) + e                 # [BT, P, E] (residual)
        return self.proj(c.reshape(B, T, -1))


def _expand_params(params: dict[str, torch.Tensor], obs: torch.Tensor) -> dict[str, torch.Tensor]:
    """Broadcast-ready params for obs ``[B, T, N, 4]``: per-ball [B, 1, N],
    per-episode scalars [B, 1, 1], box [B, 1, 1, 2] (float32, obs device)."""
    dev = obs.device
    f = lambda k: params[k].to(device=dev, dtype=torch.float32)  # noqa: E731
    return {
        "radius": f("radius")[:, None, :],
        "mass": f("mass")[:, None, :],
        "box": f("box")[:, None, None, :],
        "gravity": f("gravity")[:, None, None],
        "restitution": f("restitution")[:, None, None],
        "friction": f("friction")[:, None, None],
        "dt": f("dt")[:, None, None],
    }


def ball_features(obs: torch.Tensor, params: dict[str, torch.Tensor], vel_scale: float) -> torch.Tensor:
    """Normalised per-ball features ``[B, T, N, BALL_FEATURES]`` (dimensionless).

    obs ``[B, T, N, 4]`` (x m, y m, vx m/s, vy m/s). Positions are relative to
    the box centre over half the box size, velocities over ``vel_scale`` m/s,
    radius over half the smaller box side, mass in kg, then the episode
    globals (width / 10 m, height / 10 m, gravity / 10 m/s^2, restitution,
    friction in 1/s, dt / 0.02 s) repeated per ball.
    """
    obs = obs.float()
    p = _expand_params(params, obs)
    half = p["box"] * 0.5                                             # [B,1,1,2] m
    pos = (obs[..., 0:2] - half) / half.clamp_min(1e-6)
    vel = obs[..., 2:4] / float(vel_scale)
    shape = obs.shape[:-1]
    radius = (p["radius"] / half.min(dim=-1).values.clamp_min(1e-6)).expand(shape)
    mass = p["mass"].expand(shape)
    glob = torch.stack([
        p["box"][..., 0] / 10.0, p["box"][..., 1] / 10.0, p["gravity"] / 10.0,
        p["restitution"], p["friction"], p["dt"] / 0.02,
    ], dim=-1).expand(*shape, 6)
    return torch.cat([pos, vel, radius[..., None], mass[..., None], glob], dim=-1)


class PhysicsEncoder(nn.Module):
    """Permutation-invariant masked set encoder over balls.

    Per-ball features (normalised): x and y relative to the box centre divided
    by half the box size, vx and vy divided by ``phys_vel_scale``, radius over
    half the smaller box side, mass in kg, plus the episode globals (box size
    / 10 m, gravity / 10 m/s^2, restitution, friction, dt / 0.02 s) repeated
    per ball.
    """

    def __init__(self, cfg: ModelConfig):
        """Build the per-ball MLP (width ``cfg.phys_hidden``) and the pooled
        projection (2 * phys_hidden -> D)."""
        super().__init__()
        Hp = cfg.phys_hidden
        self.vel_scale = float(cfg.phys_vel_scale)
        self.ball_mlp = nn.Sequential(nn.Linear(BALL_FEATURES, Hp), nn.GELU(), nn.Linear(Hp, Hp), nn.GELU())
        self.proj = nn.Linear(2 * Hp, cfg.d_model)

    def ball_features(self, obs: torch.Tensor, params: dict[str, torch.Tensor]) -> torch.Tensor:
        """Normalised per-ball features ``[B, T, N, F_ball]`` from obs
        ``[B, T, N, 4]`` (x m, y m, vx m/s, vy m/s) and ``params``. Shared
        with ``ActionEncoder`` and ``heads.PhysicsDecoder``."""
        return ball_features(obs, params, self.vel_scale)

    def forward(self, obs: torch.Tensor, mask: torch.Tensor, params: dict[str, torch.Tensor],
                feats: torch.Tensor | None = None) -> torch.Tensor:
        """Encode ``obs`` [B, T, N, 4] with ball ``mask`` [B, N] (bool, True =
        ball exists) into ``[B, T, D]``. Rows with no ball give the encoding
        of the empty set (finite, no NaN). ``feats`` may pass precomputed
        ``ball_features``."""
        if feats is None:
            feats = self.ball_features(obs, params)
        z = self.ball_mlp(feats)                                       # [B,T,N,Hp]
        m = mask.to(z.device)[:, None, :, None]                        # [B,1,N,1]
        mf = m.to(z.dtype)
        count = mf.sum(dim=2).clamp_min(1.0)
        mean = (z * mf).sum(dim=2) / count                             # [B,T,Hp]
        mx = z.masked_fill(~m, float("-inf")).max(dim=2).values
        mx = torch.where(torch.isfinite(mx), mx, torch.zeros_like(mx))
        return self.proj(torch.cat([mean, mx], dim=-1))


class ActionEncoder(nn.Module):
    """Action -> D. An action is ``(ball_index, impulse_x, impulse_y)``; a
    negative index (or index -1 with zero impulse) means "no action"."""

    def __init__(self, cfg: ModelConfig):
        """Build the action MLP (width ``cfg.action_hidden``) and the learned
        no-action vector."""
        super().__init__()
        Ha = cfg.action_hidden
        self.vel_scale = float(cfg.phys_vel_scale)
        self.mlp = nn.Sequential(nn.Linear(2 + BALL_FEATURES, Ha), nn.GELU(), nn.Linear(Ha, cfg.d_model))
        self.no_action = nn.Parameter(torch.zeros(cfg.d_model))

    def forward(self, actions: torch.Tensor, obs: torch.Tensor, mask: torch.Tensor,
                params: dict[str, torch.Tensor], feats: torch.Tensor | None = None) -> torch.Tensor:
        """Encode ``actions`` [B, T, 3] (index as float, impulse in kg*m/s)
        given the observation the action is applied to, ``obs`` [B, T, N, 4],
        ``mask`` [B, N] and ``params``. Output ``[B, T, D]``. The target
        ball's features are gathered by index; impulses are divided by that
        ball's mass (giving m/s) and by ``phys_vel_scale``. An index that is
        negative, out of range or points at a padded ball is "no action".
        ``feats`` may pass precomputed ``ball_features``."""
        if feats is None:
            feats = ball_features(obs, params, self.vel_scale)
        actions = actions.float()
        B, T, N, Fb = feats.shape
        idx_f = actions[..., 0]
        idx = idx_f.round().long()
        in_range = (idx >= 0) & (idx < N)
        idx_c = idx.clamp(0, N - 1)                                    # [B,T]
        exists = torch.gather(mask.to(idx.device).bool(), 1, idx_c)    # [B,T]
        has = in_range & exists
        ball = torch.gather(feats, 2, idx_c[:, :, None, None].expand(B, T, 1, Fb))[:, :, 0]
        mass = torch.gather(params["mass"].to(actions.device).float(), 1, idx_c).clamp_min(1e-6)
        dv = actions[..., 1:3] / mass[..., None] / self.vel_scale     # [B,T,2] dimensionless
        enc = self.mlp(torch.cat([dv, ball], dim=-1))
        return torch.where(has[..., None], enc, self.no_action.to(enc.dtype).expand_as(enc))


class FactEncoder(nn.Module):
    """Hypervector fact code (length K) -> D, a single linear map."""

    def __init__(self, cfg: ModelConfig):
        """Build the linear K -> D map."""
        super().__init__()
        self.proj = nn.Linear(cfg.hv_dim, cfg.d_model)

    def forward(self, codes: torch.Tensor) -> torch.Tensor:
        """Map codes ``[..., K]`` to ``[..., D]``."""
        return self.proj(codes.to(self.proj.weight.dtype))


class ModalityEmbedding(nn.Module):
    """Learned (3, D) modality table: ``MODALITY_TEXT``, ``MODALITY_PHYS``, ``MODALITY_FACT``."""

    def __init__(self, cfg: ModelConfig):
        """Build the table (initialised to zeros so it starts as a no-op)."""
        super().__init__()
        self.table = nn.Parameter(torch.zeros(3, cfg.d_model))

    def forward(self, modality: int) -> torch.Tensor:
        """Return the ``[D]`` embedding of ``modality``."""
        return self.table[int(modality)]
