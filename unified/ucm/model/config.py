"""Model configuration for the Stage 1.1 unified network (owner: MODEL).

``ModelConfig`` holds every size and every loss weight of ``UnifiedModel``.
Training hyper-parameters (learning rate, batch sizes, sequence lengths) are
not here: they live in ``ucm.train.train_bp.TrainConfig``.

Symbols used in shape docs across ``ucm.model`` (see INTERFACES_S11.md):

* ``B`` batch rows, ``T`` time steps (byte patches or physics steps)
* ``P`` = ``patch_bytes``, bytes per text patch
* ``D`` = ``d_model``, width of the shared input/readout space
* ``L`` = ``n_levels``, ``M`` = ``n_columns``, ``C`` = ``column_width``
* ``H`` = ``M * C`` = ``hidden_size``, recurrent width of every level
* ``K`` = ``hv_dim``, hypervector length (memory keys/values, codebooks)
* ``N`` = ``max_balls``, padded ball count of a physics batch

Presets (parameter budgets are checked by MODEL's tests on the built model):

* ``"tiny"``  -- unit tests, < 200k parameters, CPU in seconds.
* ``"smoke"`` -- about 1-2M parameters, a CPU run in minutes.
* ``"s1"``    -- about 10M parameters (8-12M), RTX 2060 Super (fp16 autocast).

MODEL may tune the numbers in ``PRESETS`` to hit the budgets; the field
names and meanings are the interface and must not change.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, fields
from typing import Any

#: Names accepted by ``ModelConfig.preset``.
PRESET_NAMES = ("tiny", "smoke", "s1")

#: Per-preset overrides of the ``ModelConfig`` defaults (pure data).
PRESETS: dict[str, dict[str, Any]] = {
    "tiny": dict(
        name="tiny", d_model=64, hv_dim=128, patch_bytes=4, byte_embed_dim=16,
        n_levels=2, n_columns=4, column_width=16, top_k_columns=2, td_hidden=64,
        phys_hidden=32, action_hidden=32, binding_hidden=64, memory_top_k=4,
    ),
    "smoke": dict(
        name="smoke", d_model=128, hv_dim=512, patch_bytes=4, byte_embed_dim=32,
        n_levels=2, n_columns=8, column_width=32, top_k_columns=4, td_hidden=256,
        phys_hidden=64, action_hidden=64, binding_hidden=128, memory_top_k=8,
        # PREREG.md Amendment 4: on CUDA the tuning runs read the memory with the study's fp16 pre-search
        memory_presearch="fp16", memory_presearch_m=64,
    ),
    "s1": dict(
        name="s1", d_model=256, hv_dim=1024, patch_bytes=4, byte_embed_dim=64,
        n_levels=3, n_columns=16, column_width=40, top_k_columns=4, td_hidden=640,
        phys_hidden=128, action_hidden=128, binding_hidden=256, memory_top_k=8,
        # PREREG.md Amendment 4 (registered change): fp16 tensor-core pre-search of 64 candidates on CUDA,
        # then exact fp32 rescoring; CPU keeps the exact fp32 scoring
        memory_presearch="fp16", memory_presearch_m=64,
    ),
}


#: Fields stored as tuples (JSON gives lists back).
_TUPLE_FIELDS = ("phys_obs_scale",)


@dataclass
class ModelConfig:
    """Every size and loss weight of ``UnifiedModel``.

    Units: sizes are counts; ``phys_vel_scale`` in m/s; ``phys_obs_scale``
    entries in (m, m, m/s, m/s); ``moment_threshold`` and ``surprise_max``
    are dimensionless (RMS error divided by RMS target); temperatures are
    dimensionless; ``plastic_bound`` is a Frobenius norm (dimensionless).
    """

    name: str = "custom"

    # ---- shared spaces
    d_model: int = 64              # D: encoder output / readout width
    hv_dim: int = 128              # K: hypervector length; must equal the memory's dim
    hv_kind: str = "bipolar"       # codebook / memory vector kind ("bipolar" | "real")
    hv_seed: int = 0               # seed of the ucm.entity / ucm.relation / ucm.role codebooks

    # ---- text encoder (raw UTF-8 bytes in fixed patches)
    patch_bytes: int = 4           # P
    byte_embed_dim: int = 16       # E: byte embedding width
    byte_conv_kernel: int = 3      # 1-D conv kernel over the P bytes of a patch ("same" padding)
    patch_decoder: str = "causal"  # "causal": byte j also sees bytes < j of the target patch; "parallel": P independent softmaxes

    # ---- physics encoder / decoder
    max_balls: int = 6             # N: padded ball count (DEFAULT_RANGES n_balls upper bound)
    phys_hidden: int = 32          # per-ball MLP width of the set encoder and decoder
    action_hidden: int = 32        # action MLP width
    phys_vel_scale: float = 5.0    # m/s; velocities are divided by this inside the encoder
    phys_obs_scale: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0)  # (m, m, m/s, m/s) loss scale per obs feature
    value_gamma: float = 0.9       # discount of the physics value target (see INTERFACES_S11.md)

    # ---- predictive core
    n_levels: int = 2              # L (>= 2)
    n_columns: int = 4             # M; d_model must be divisible by M (level-0 moments use D/M groups)
    column_width: int = 16         # C; H = M * C
    top_k_columns: int = 2         # k active columns per step and level (1 <= k <= M)
    router_temperature: float = 1.0
    td_hidden: int = 64            # hidden width of each top-down next-latent predictor
    moment_threshold: float = 0.5  # per-column normalised RMS prediction error above which a moment event fires
    moment_gain: float = 0.0       # default session plastic-rate boost on a moment (0 = forward and step identical)
    surprise_max: float = 1.0      # clip of the normalised surprise used as plastic modulator m_t

    # ---- plastic (fast-weight) layer, one per column and level
    plastic: bool = True
    plastic_eta: float = 0.05      # eta: fast-weight learning rate
    plastic_lambda: float = 0.95   # lambda: per-step retention (decay toward 0), in (0, 1]
    plastic_bound: float = 1.0     # Frobenius-norm bound of each column's F
    plastic_learnable: bool = False  # True: eta and lambda become parameters (hybrid rule, later stage)
    plastic_grad_through_F: bool = False  # True: backprop through the F recurrence (memory heavy)

    # ---- memory reader (middle level)
    memory_level: int = -1         # level that reads memory; -1 means n_levels // 2
    memory_top_k: int = 4          # entries read per step
    memory_temperature: float = 0.1  # softmax temperature over top-k cosine similarities
    memory_chunk: int = 4096       # stored entries scored per chunk (bounds peak memory)
    # "fp16": on CUDA an fp16 tensor-core pre-search keeps memory_presearch_m candidates per query, then exact fp32
    # rescoring picks the top-k (PREREG.md Amendment 4); "off": exact fp32 scoring only. CPU always scores exactly
    memory_presearch: str = "off"
    memory_presearch_m: int = 0    # M: candidates kept by the pre-search per query (0 = off; else >= memory_top_k)

    # ---- heads
    binding_hidden: int = 64       # binding head MLP width
    binding_relation_slots: int = 2  # relation slots r1..rR; R = 2 supports 2-hop parses
    value_hidden: int = 32
    dropout: float = 0.0

    # ---- loss weights (total = sum of lambda_x * term_x, see ucm.model.losses)
    lambda_byte: float = 1.0       # next-patch byte cross entropy (nats per byte)
    lambda_lat: float = 0.1        # sum over levels of next-latent MSE against stop-gradient targets
    lambda_vc: float = 0.04        # variance/covariance anti-collapse on latents
    lambda_phys: float = 1.0       # next-observation MSE (scaled by phys_obs_scale)
    lambda_val: float = 0.1        # value MSE (m^2)
    lambda_bind: float = 1.0       # binding cosine loss
    lambda_bal: float = 0.01       # router load balance
    vc_gamma: float = 1.0          # target per-dimension std of the variance hinge
    vc_cov_weight: float = 0.04    # weight of the covariance term inside the vc term

    # ------------------------------------------------------------------ API
    @classmethod
    def preset(cls, name: str, **overrides: Any) -> "ModelConfig":
        """Return the preset ``name`` (one of ``PRESET_NAMES``) with
        ``overrides`` applied on top, validated. Raises ValueError for an
        unknown name or field."""
        if name not in PRESETS:
            raise ValueError(f"unknown model preset {name!r}; expected one of {PRESET_NAMES}")
        d = dict(PRESETS[name])
        d.update(overrides)
        return cls.from_dict(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ModelConfig":
        """Inverse of ``to_dict``; unknown keys raise ValueError; lists become
        tuples where the field is a tuple."""
        names = {f.name: f for f in fields(cls)}
        unknown = sorted(set(d) - set(names))
        if unknown:
            raise ValueError(f"unknown ModelConfig field(s): {unknown}")
        kw: dict[str, Any] = {}
        for key, value in d.items():
            if key in _TUPLE_FIELDS and isinstance(value, list):
                value = tuple(value)
            kw[key] = value
        return cls(**kw).validate()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dict of every field (stored in checkpoints)."""
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, tuple):
                value = list(value)
            out[f.name] = value
        return out

    def validate(self) -> "ModelConfig":
        """Check ranges and divisibility and return ``self``.

        Raises ValueError unless: n_levels >= 2; 1 <= top_k_columns <=
        n_columns; d_model % n_columns == 0; 0 < plastic_lambda <= 1;
        plastic_eta >= 0; hv_kind in ("bipolar", "real"); patch_decoder in
        ("causal", "parallel"); 0 <= resolved memory_level < n_levels;
        binding_relation_slots >= 1; memory_chunk >= memory_top_k (a scoring
        chunk must be able to hold the k entries a read keeps);
        memory_presearch in ("off", "fp16"); memory_presearch_m == 0 or
        >= memory_top_k (the pre-search must keep at least the k entries a
        read selects); memory_presearch "off" exactly when
        memory_presearch_m == 0 (a mismatched pair is refused, never read as
        exact scoring); every lambda >= 0.
        """
        def need(cond: bool, msg: str) -> None:
            if not cond:
                raise ValueError(f"invalid ModelConfig: {msg}")

        for name in ("d_model", "hv_dim", "patch_bytes", "byte_embed_dim", "byte_conv_kernel",
                     "max_balls", "phys_hidden", "action_hidden", "n_columns", "column_width",
                     "td_hidden", "memory_top_k", "memory_chunk", "binding_hidden", "value_hidden"):
            need(int(getattr(self, name)) >= 1, f"{name} must be >= 1")
        need(self.n_levels >= 2, "n_levels must be >= 2")
        need(self.memory_chunk >= self.memory_top_k, "memory_chunk must be >= memory_top_k")
        need(1 <= self.top_k_columns <= self.n_columns, "need 1 <= top_k_columns <= n_columns")
        need(self.d_model % self.n_columns == 0, "d_model must be divisible by n_columns")
        need(0.0 < self.plastic_lambda <= 1.0, "need 0 < plastic_lambda <= 1")
        need(self.plastic_eta >= 0.0, "plastic_eta must be >= 0")
        need(self.plastic_bound > 0.0, "plastic_bound must be > 0")
        need(self.hv_kind in ("bipolar", "real"), "hv_kind must be 'bipolar' or 'real'")
        need(self.patch_decoder in ("causal", "parallel"), "patch_decoder must be 'causal' or 'parallel'")
        need(self.memory_level == -1 or 0 <= self.memory_level < self.n_levels,
             "memory_level must be -1 or in [0, n_levels)")
        need(0 <= self.mem_level < self.n_levels, "resolved memory level out of range")
        need(self.binding_relation_slots >= 1, "binding_relation_slots must be >= 1")
        need(self.router_temperature > 0.0, "router_temperature must be > 0")
        need(self.memory_temperature > 0.0, "memory_temperature must be > 0")
        need(self.memory_presearch in ("off", "fp16"), "memory_presearch must be 'off' or 'fp16'")
        need(not isinstance(self.memory_presearch_m, bool) and int(self.memory_presearch_m) >= 0
             and (int(self.memory_presearch_m) == 0 or int(self.memory_presearch_m) >= int(self.memory_top_k)),
             "memory_presearch_m must be 0 (off) or >= memory_top_k")
        # the two fields are one registered pair (PREREG.md Amendment 4): "off" with M = 0, or "fp16" with M > 0;
        # a mismatched pair would quietly run the exact scoring on CUDA
        need((self.memory_presearch == "off") == (not isinstance(self.memory_presearch_m, bool)
                                                  and int(self.memory_presearch_m) == 0),
             "memory_presearch and memory_presearch_m disagree: 'off' needs memory_presearch_m 0 and 'fp16' needs "
             "memory_presearch_m > 0")
        need(self.surprise_max > 0.0, "surprise_max must be > 0")
        need(self.moment_gain >= 0.0, "moment_gain must be >= 0")
        need(0.0 <= self.dropout < 1.0, "dropout must be in [0, 1)")
        need(0.0 <= self.value_gamma < 1.0, "value_gamma must be in [0, 1)")
        need(self.phys_vel_scale > 0.0, "phys_vel_scale must be > 0")
        need(len(self.phys_obs_scale) == 4 and all(float(s) > 0 for s in self.phys_obs_scale),
             "phys_obs_scale must hold 4 positive numbers")
        for f in fields(self):
            if f.name.startswith("lambda_"):
                need(float(getattr(self, f.name)) >= 0.0, f"{f.name} must be >= 0")
        return self

    @property
    def hidden_size(self) -> int:
        """H = n_columns * column_width."""
        return int(self.n_columns) * int(self.column_width)

    @property
    def mem_level(self) -> int:
        """Resolved memory level: ``memory_level`` or ``n_levels // 2`` when it is -1."""
        return int(self.n_levels) // 2 if self.memory_level == -1 else int(self.memory_level)

    def level_input_dim(self, level: int) -> int:
        """Width of level ``level``'s input u: D for level 0, else
        H (state y of the level below) + width of the level below's
        prediction error (D for level 1, H for level >= 2)."""
        if not 0 <= level < self.n_levels:
            raise ValueError(f"level {level} out of range")
        if level == 0:
            return self.d_model
        return self.hidden_size + self.target_dim(level - 1)

    def target_dim(self, level: int) -> int:
        """Width of the quantity level ``level`` predicts one step ahead:
        D for level 0 (the next encoded input x), H otherwise (y of level - 1)."""
        if not 0 <= level < self.n_levels:
            raise ValueError(f"level {level} out of range")
        return self.d_model if level == 0 else self.hidden_size


# --------------------------------------------------------------------------- Amendment 5 (torch-free)

#: Candidates per query position of arm B's training-time reads when the pre-search is off (CPU tests and
#: development runs of the ``tiny`` preset; PREREG.md Amendment 5): the study's M of Amendment 4.
CANDIDATES_FALLBACK_M = 64


def candidate_m_of(cfg: ModelConfig) -> int:
    """Candidates per query position of arm B's training-time reads for ``cfg`` (PREREG.md Amendment 5): the
    pre-search M (``memory_presearch_m``) when the pre-search is configured, else ``CANDIDATES_FALLBACK_M``;
    never fewer than ``memory_top_k`` (``MemoryReader.candidate_m``)."""
    on = str(cfg.memory_presearch) == "fp16" and int(cfg.memory_presearch_m) > 0
    return max(int(cfg.memory_top_k), int(cfg.memory_presearch_m) if on else CANDIDATES_FALLBACK_M)


def candidate_read_mode(cfg: ModelConfig) -> dict[str, Any]:
    """The candidate reuse of arm B's training-time reads for probe.json (PREREG.md Amendment 5):
    {"amendment": 5, "m": ``candidate_m_of(cfg)``}. A probe without it timed B with a full memory search at
    every read (before the amendment); ``budget.probe_read_mode_issue`` refuses (local path) or flags (RunPod)
    such a probe."""
    return {"amendment": 5, "m": candidate_m_of(cfg)}


#: PREREG.md Amendment 6: time steps per recomputed segment of the plastic loop when the gradient flows through F
#: (``plastic_grad_through_F``: arm D's training-time backward). ``core.PlasticLayer.forward`` keeps only each
#: segment's starting F and the segment's inputs and outputs, and recomputes the segment's steps (the same ops in
#: the same order) during backward (``torch.utils.checkpoint``, non-reentrant), so the forward values and every
#: gradient are those of the full-storage loop (bit-identical on CPU; tests/test_plastic_checkpoint.py) while the
#: stored F_t [B, M, C, C] of every step are gone. An implementation setting like the micro-batch count of
#: contingency K2: not a ModelConfig field, so it is in no config, config hash or checkpoint (kept here, without
#: torch, so that ``ucm.budget`` can check probe.json); ``core`` reads it at call time;
#: the trainer manifest and probe.json record it ("plastic_checkpoint", ``plastic_checkpoint_mode``). 0 = the
#: full-storage loop of before the amendment (kept for the equality tests).
PLASTIC_CHECKPOINT_SEGMENT = 16


def plastic_checkpoint_mode() -> dict[str, Any]:
    """The recompute setting of the plastic loop for manifests and probe.json (PREREG.md Amendment 6):
    {"amendment": 6, "segment": ``PLASTIC_CHECKPOINT_SEGMENT``}. ``budget.probe_read_mode_issue`` refuses (local
    path) or flags (RunPod) a probe without it, i.e. one that timed arm D with the full-storage loop."""
    return {"amendment": 6, "segment": int(PLASTIC_CHECKPOINT_SEGMENT)}


@contextlib.contextmanager
def plastic_checkpoint_segment(segment: int):
    """Run the enclosed code with ``PLASTIC_CHECKPOINT_SEGMENT = segment`` (0 = full storage), then restore
    it. For tests and dev measurements; the trainers use the module default."""
    global PLASTIC_CHECKPOINT_SEGMENT
    segment = int(segment)
    if segment < 0:
        raise ValueError(f"the plastic checkpoint segment must be >= 0, got {segment}")
    old = PLASTIC_CHECKPOINT_SEGMENT
    PLASTIC_CHECKPOINT_SEGMENT = segment
    try:
        yield
    finally:
        PLASTIC_CHECKPOINT_SEGMENT = old
