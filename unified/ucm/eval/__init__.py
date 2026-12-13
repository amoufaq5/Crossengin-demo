"""Stage 1.1 evaluation (owner: REASON).

* ``ucm.eval.metrics`` -- pure metric functions: bits per byte, QA scores
  (with abstention precision/recall and per-marked-subset breakdown),
  physics rollout error against a constant-velocity and a ballistic
  baseline, edit immediacy, adaptation, forgetting, compute statistics.
* ``ucm.eval.run``     -- CLI that loads a checkpoint, runs the suites and
  writes ``eval.json``:
  ``python -m ucm.eval.run --ckpt <run>/ckpt/last.pt --data <dir> --out <run>/eval``.

This file imports nothing heavy.
"""

__all__ = ["metrics", "run"]
