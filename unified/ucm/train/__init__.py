"""Stage 1.1 training (owner: TRAIN).

* ``ucm.train.data``     -- byte-window streams from the wiki shards,
  physics episode windows, sentence/question-to-fact alignment batches, and
  the mixed batcher that combines them (all seeded and resumable).
* ``ucm.train.train_bp`` -- backprop trainer CLI: truncated BPTT with
  carried state, AdamW, cosine schedule with warm-up, gradient clipping,
  optional fp16 autocast on CUDA, checkpoints and a run manifest:
  ``python -m ucm.train.train_bp --config smoke --data <dir> --out runs/smoke1``.

This file imports nothing heavy.
"""

__all__ = ["data", "train_bp"]
