"""Stage 1.1 model: encoders, predictive core, heads and losses (owner: MODEL).

The network is not a transformer and is trained from scratch. Submodules:

* ``ucm.model.config``   -- ``ModelConfig`` dataclass and presets
  ("tiny", "smoke", "s1").
* ``ucm.model.encoders`` -- byte-patch, physics-set, action and fact
  encoders into the shared ``d_model`` space; ``bytes_to_patches``.
* ``ucm.model.core``     -- parallel linear scan, gated diagonal recurrence
  level, column router, plastic (fast-weight) layer, memory reader,
  ``PredictiveCore`` with ``forward`` (parallel) and ``step`` (sequential).
* ``ucm.model.heads``    -- next-patch bytes, next latent, physics
  next-observation decoder, value, binding heads.
* ``ucm.model.losses``   -- every loss term and the weighted total.
* ``ucm.model.model``    -- ``UnifiedModel`` wiring everything, sessions,
  checkpoint save/load.

Shapes, batch keys and the checkpoint format are specified in
``unified/ucm/INTERFACES_S11.md``. Submodules are imported explicitly by
callers; this file imports nothing heavy.
"""

__all__ = ["config", "encoders", "core", "heads", "losses", "model"]
