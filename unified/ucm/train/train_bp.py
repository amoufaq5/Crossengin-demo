"""Backprop trainer for the Stage 1.1 unified model (owner: TRAIN).

Usage::

    python -m ucm.train.train_bp --config smoke --data /path/to/ucm_data --out runs/smoke1 \\
        [--steps 300] [--device cpu|cuda] [--seed 0] [--resume [PATH]] [--amp] \\
        [--log-every 10] [--ckpt-every 100]

``--config`` is a preset name ("tiny", "smoke", "s1") or a JSON/YAML file
{"preset": "smoke", "model": {ModelConfig overrides}, "train":
{TrainConfig overrides}} (YAML needs PyYAML; JSON always works).
``--resume`` without a value resumes from ``<out>/ckpt/last.pt``; with a
path, from that checkpoint. Resuming restores model, optimizer, scheduler,
grad scaler, step, RNG states, loader states and the carried TBPTT state, so
a resumed run reproduces the uninterrupted one (CPU, same seed). On resume
the model and train configs come from the checkpoint; ``--steps``,
``--log-every``, ``--ckpt-every`` and ``--amp`` given on the command line
still apply (a different ``--steps`` changes the cosine schedule).

Branches: resuming from a checkpoint older than the newest one in ``<out>``
(a step checkpoint later than the resume step exists) would mix two
branches in one run directory, so it is refused unless ``--branch NAME`` is
given; the continued run then goes to the new run directory
``<out>/branches/NAME`` and ``<out>`` is left as it is. Log records later
than the resume step without a later checkpoint (a process killed between a
log write and its checkpoint) are moved to ``logs/<name>.stale-<step>``
before the resumed run appends, so ``train.jsonl`` never holds a step twice.

Interrupts and errors: Ctrl-C (SIGINT) is taken at the next step boundary:
the running step finishes, a checkpoint is written and the run is marked
``interrupted``; that checkpoint is an exact resume point. A second Ctrl-C,
or a ``KeyboardInterrupt`` from elsewhere, stops at once: a step whose
update has not started is rolled back (loader and RNG states restored) and
the checkpoint is again an exact resume point; during the optimizer update
itself no checkpoint is written. Any other exception (e.g. a non-finite
loss) marks the run ``crashed`` with the error in the manifest, writes an
emergency checkpoint under the same rule, and re-raises.

Per step: one mixed batch (text + phys + align, each enabled by a non-zero
batch size); ``UnifiedModel.forward`` with the carried state of the text and
phys streams; backward of ``out.loss`` (GradScaler when fp16 autocast is on,
CUDA only, never bf16); unscale; clip the global grad norm to
``grad_clip``; AdamW step; cosine LR step; detach the returned state
(truncated BPTT boundary) and carry it to the next step.

Data (split guard, see ``ucm.train.data``): the text stream reads the
``"train"`` wiki split without adaptation titles; physics episodes come from
``load_physics_split("train", ...)`` with ``base_seed`` 0 (val 1102 and test
1103 are other seeds); the align stream and the memory bank use
``eval/facts_train.jsonl`` only. A data manifest with ``leakage_ok: false``
is rejected.

Run directory (INTERFACES_S11.md section 6)::

    <out>/manifest.json        run manifest (git sha, config, data hashes, seeds, env)
    <out>/config.json          resolved {"model": ..., "train": ...}
    <out>/ckpt/step-NNNNNNN.pt checkpoints every ckpt_every steps (keep_ckpts newest)
    <out>/ckpt/last.pt         newest checkpoint (written atomically)
    <out>/logs/train.jsonl     one JSON object per log step
    <out>/logs/moments.jsonl   moment-event counts per level and column per log step
    <out>/cache/               physics npz cache
    <out>/eval/                written by ``python -m ucm.eval.run``
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import hashlib
import json
import math
import os
import platform
import random
import shutil
import subprocess
import sys
import signal
import tempfile
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    import torch

    from ..model.config import ModelConfig
    from ..model.model import UnifiedModel

#: Names accepted by ``TrainConfig.preset`` (same as the model presets).
TRAIN_PRESET_NAMES = ("tiny", "smoke", "s1")

#: Per-preset overrides of the ``TrainConfig`` defaults (pure data; TRAIN may tune).
TRAIN_PRESETS: dict[str, dict[str, Any]] = {
    "tiny": dict(
        steps=20, lr=1e-3, warmup_steps=2, text_batch=2, text_seq_patches=16,
        phys_batch=2, phys_seq_len=16, phys_train_episodes=8, phys_val_episodes=4,
        phys_episode_steps=32, align_batch=4, align_max_bytes=128,
        log_every=5, ckpt_every=10, val_every=0, val_bytes=4096,
    ),
    "smoke": dict(
        steps=300, lr=1e-3, warmup_steps=30, text_batch=8, text_seq_patches=64,
        phys_batch=8, phys_seq_len=32, phys_train_episodes=256, phys_val_episodes=32,
        phys_episode_steps=64, align_batch=16, align_max_bytes=192,
        log_every=10, ckpt_every=100, val_every=100, val_bytes=65536,
    ),
    "s1": dict(
        steps=50_000, lr=6e-4, warmup_steps=1000, text_batch=32, text_seq_patches=256,
        phys_batch=32, phys_seq_len=64, phys_train_episodes=20_000, phys_val_episodes=512,
        phys_episode_steps=64, align_batch=32, align_max_bytes=256, amp="fp16",
        log_every=50, ckpt_every=1000, val_every=1000, val_bytes=1_000_000,
    ),
}

#: Seed of the physics datasets (``base_seed`` of ``load_physics_split``); fixed
#: so the run seed never moves the train split onto the val/test seeds.
PHYSICS_DATA_BASE_SEED = 0

#: Seed of the validation byte stream (fixed: the same val bytes for every run).
VAL_TEXT_SEED = 11

#: Rows of the validation byte stream.
VAL_ROWS = 4

#: ``TrainConfig`` fields that may differ between a checkpoint and a resumed run
#: without changing the batches or the update rule (``steps`` changes the
#: schedule; a note is printed for every other difference).
_RESUME_FREE_FIELDS = ("log_every", "ckpt_every", "keep_ckpts", "val_every", "val_bytes", "amp")


@dataclass
class TrainConfig:
    """Optimisation and data settings of one run (model sizes are in ``ModelConfig``).

    Units: lr per step; steps are optimizer steps; batch sizes in rows;
    ``text_seq_patches`` in patches (bytes = patches * P); ``phys_seq_len``
    and ``phys_episode_steps`` in simulator steps; ``val_bytes`` in bytes.
    A batch size of 0 disables that stream.
    """

    name: str = "custom"
    steps: int = 100
    seed: int = 0
    # optimizer / schedule
    lr: float = 1e-3
    min_lr_ratio: float = 0.1        # cosine decays to lr * min_lr_ratio
    warmup_steps: int = 10           # linear warm-up from 0
    weight_decay: float = 0.1
    beta1: float = 0.9
    beta2: float = 0.95
    adam_eps: float = 1e-8
    grad_clip: float = 1.0           # global L2 norm
    amp: str = "none"                # "none" | "fp16" (CUDA only; ignored with a note on CPU)
    # text stream
    text_batch: int = 2
    text_seq_patches: int = 16
    carry_state: bool = True         # truncated BPTT: carry (detached) state across steps
    use_memory: bool = True          # text/align streams read a MemoryBank of facts_train
    # physics stream
    phys_batch: int = 2
    phys_seq_len: int = 16
    phys_train_episodes: int = 8
    phys_val_episodes: int = 4
    phys_episode_steps: int = 32
    phys_action_prob: float = 0.1
    # align stream
    align_batch: int = 4
    align_max_bytes: int = 128
    align_question_ratio: float = 0.5
    # bookkeeping
    log_every: int = 10
    ckpt_every: int = 100
    keep_ckpts: int = 3
    val_every: int = 0               # 0 = no periodic validation bpb
    val_bytes: int = 4096
    deterministic: bool = True       # torch.use_deterministic_algorithms(True, warn_only=True)

    @classmethod
    def preset(cls, name: str, **overrides: Any) -> "TrainConfig":
        """Preset ``name`` (``TRAIN_PRESET_NAMES``) with overrides applied.
        Raises ValueError for an unknown name or field."""
        if name not in TRAIN_PRESETS:
            raise ValueError(f"unknown train preset {name!r}; expected one of {TRAIN_PRESET_NAMES}")
        d: dict[str, Any] = {"name": name}
        d.update(TRAIN_PRESETS[name])
        d.update(overrides)
        return cls.from_dict(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TrainConfig":
        """Inverse of ``to_dict``; unknown keys raise ValueError."""
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - names)
        if unknown:
            raise ValueError(f"unknown TrainConfig field(s): {unknown}")
        return cls(**d).validate()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dict of every field."""
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def validate(self) -> "TrainConfig":
        """Check ranges (``phys_episode_steps % phys_seq_len == 0`` when the
        phys stream is on; amp in ("none", "fp16"); positive sizes) and
        return ``self``."""
        def need(cond: bool, msg: str) -> None:
            if not cond:
                raise ValueError(f"invalid TrainConfig: {msg}")

        need(int(self.steps) >= 0, "steps must be >= 0")
        need(float(self.lr) > 0.0, "lr must be > 0")
        need(0.0 < float(self.min_lr_ratio) <= 1.0, "min_lr_ratio must be in (0, 1]")
        need(int(self.warmup_steps) >= 0, "warmup_steps must be >= 0")
        need(float(self.weight_decay) >= 0.0, "weight_decay must be >= 0")
        need(0.0 <= float(self.beta1) < 1.0 and 0.0 <= float(self.beta2) < 1.0, "betas must be in [0, 1)")
        need(float(self.adam_eps) > 0.0, "adam_eps must be > 0")
        need(float(self.grad_clip) > 0.0, "grad_clip must be > 0")
        need(self.amp in ("none", "fp16"), "amp must be 'none' or 'fp16' (bf16 is not supported)")
        for name in ("text_batch", "phys_batch", "align_batch"):
            need(int(getattr(self, name)) >= 0, f"{name} must be >= 0")
        need(self.text_batch > 0 or self.phys_batch > 0 or self.align_batch > 0,
             "at least one of text_batch, phys_batch, align_batch must be > 0")
        if self.text_batch > 0:
            need(int(self.text_seq_patches) >= 1, "text_seq_patches must be >= 1")
        if self.phys_batch > 0:
            need(int(self.phys_seq_len) >= 1, "phys_seq_len must be >= 1")
            need(int(self.phys_episode_steps) >= 1, "phys_episode_steps must be >= 1")
            need(int(self.phys_train_episodes) >= 1, "phys_train_episodes must be >= 1")
            need(self.phys_episode_steps % self.phys_seq_len == 0,
                 "phys_episode_steps must be a multiple of phys_seq_len")
            need(0.0 <= float(self.phys_action_prob) <= 1.0, "phys_action_prob must be in [0, 1]")
        if self.align_batch > 0:
            need(int(self.align_max_bytes) >= 1, "align_max_bytes must be >= 1")
            need(0.0 <= float(self.align_question_ratio) <= 1.0, "align_question_ratio must be in [0, 1]")
        need(int(self.phys_val_episodes) >= 0, "phys_val_episodes must be >= 0")
        need(int(self.log_every) >= 1, "log_every must be >= 1")
        need(int(self.ckpt_every) >= 1, "ckpt_every must be >= 1")
        need(int(self.keep_ckpts) >= 1, "keep_ckpts must be >= 1")
        need(int(self.val_every) >= 0, "val_every must be >= 0")
        need(int(self.val_bytes) >= 1, "val_bytes must be >= 1")
        return self


# --------------------------------------------------------------------------- config / run facts

def _read_config_file(path: Path) -> dict[str, Any]:
    """Parse a JSON or YAML run config file into a dict."""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise ValueError(f"{path}: YAML configs need PyYAML ({exc})") from exc
        d = yaml.safe_load(text) or {}
    else:
        d = json.loads(text)
    if not isinstance(d, dict):
        raise ValueError(f"{path}: config file must hold a mapping")
    unknown = sorted(set(d) - {"preset", "model", "train"})
    if unknown:
        raise ValueError(f"{path}: unknown top-level key(s) {unknown}; expected preset, model, train")
    return d


def load_run_config(config: str, seed: int | None = None) -> tuple["ModelConfig", TrainConfig]:
    """Resolve ``--config`` (preset name or JSON/YAML file) into validated
    configs; ``seed`` overrides ``TrainConfig.seed`` when given.

    A file without "preset" starts from the dataclass defaults (name "custom").
    """
    from ..model.config import ModelConfig

    if config in TRAIN_PRESET_NAMES:
        mcfg = ModelConfig.preset(config)
        tcfg = TrainConfig.preset(config)
    else:
        path = Path(config)
        if not path.exists():
            raise ValueError(f"--config {config!r} is neither a preset {TRAIN_PRESET_NAMES} nor a file")
        d = _read_config_file(path)
        preset = d.get("preset")
        model_over = dict(d.get("model") or {})
        train_over = dict(d.get("train") or {})
        if preset is not None:
            mcfg = ModelConfig.preset(str(preset), **model_over)
            tcfg = TrainConfig.preset(str(preset), **train_over)
        else:
            mcfg = ModelConfig.from_dict(model_over)
            tcfg = TrainConfig.from_dict(train_over)
    if seed is not None:
        tcfg.seed = int(seed)
    return mcfg.validate(), tcfg.validate()


def git_info(repo_dir: str | Path | None = None) -> dict[str, Any]:
    """Read-only git facts of the checkout: {"sha": str ("unknown" when git
    or the repository is unavailable), "dirty": bool | None}. Uses
    ``git rev-parse HEAD`` and ``git status --porcelain``; never changes git
    state (``GIT_OPTIONAL_LOCKS=0`` keeps ``status`` from refreshing the index)."""
    repo = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parents[2]
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")

    def run(*args: str) -> str | None:
        try:
            res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                                 timeout=20, env=env, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return res.stdout if res.returncode == 0 else None

    sha = run("rev-parse", "HEAD")
    if not sha or not sha.strip():
        return {"sha": "unknown", "dirty": None}
    status = run("status", "--porcelain")
    return {"sha": sha.strip(), "dirty": None if status is None else bool(status.strip())}


def _sha256_file(path: Path) -> str:
    """Hex sha256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def data_hashes(data_dir: str | Path) -> dict[str, Any]:
    """{"dir": str, "manifest_sha256": sha256 of ``<data>/manifest.json``,
    "files": that manifest's "files" map, "small": its "small" flag}.
    Missing manifest: sha256 and small are None and files is {}."""
    root = Path(data_dir)
    path = root / "manifest.json"
    if not path.exists():
        return {"dir": str(root.resolve()), "manifest_sha256": None, "files": {}, "small": None}
    try:
        man = json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        man = {}
    man = man if isinstance(man, dict) else {}
    return {"dir": str(root.resolve()), "manifest_sha256": _sha256_file(path),
            "files": dict(man.get("files") or {}), "small": man.get("small")}


def set_seeds(seed: int, deterministic: bool = True) -> dict[str, int]:
    """Seed python ``random``, numpy and torch (CPU and CUDA); optionally
    enable deterministic algorithms. Returns the seeds used per stream
    ({"torch", "numpy", "python", "text", "phys", "align"})."""
    import numpy as np
    import torch

    from .data import LOADER_SEED_OFFSETS

    seed = int(seed)
    if deterministic:
        # cuBLAS needs this before its first use for deterministic GEMMs on CUDA.
        os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    random.seed(seed)
    np.random.seed(seed % (2 ** 32))
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    if deterministic:
        torch.use_deterministic_algorithms(True, warn_only=True)
        if hasattr(torch.backends, "cudnn"):
            torch.backends.cudnn.benchmark = False
            torch.backends.cudnn.deterministic = True
    out = {"torch": seed, "numpy": seed % (2 ** 32), "python": seed}
    out.update({k: seed + v for k, v in LOADER_SEED_OFFSETS.items()})
    return out


def make_optimizer(model: "UnifiedModel", tcfg: TrainConfig) -> "torch.optim.Optimizer":
    """AdamW over ``model.parameter_groups(tcfg.weight_decay)`` (empty groups dropped)."""
    import torch

    groups = [g for g in model.parameter_groups(tcfg.weight_decay) if len(g["params"])]
    return torch.optim.AdamW(groups, lr=float(tcfg.lr), betas=(float(tcfg.beta1), float(tcfg.beta2)),
                             eps=float(tcfg.adam_eps), weight_decay=float(tcfg.weight_decay))


def lr_factor(step: int, tcfg: TrainConfig) -> float:
    """LR multiplier for optimizer step ``step`` (0-based): ``(step+1)/warmup``
    during warm-up, then cosine from 1 to ``min_lr_ratio`` at ``tcfg.steps``."""
    w, total = int(tcfg.warmup_steps), int(tcfg.steps)
    if w > 0 and step < w:
        return float(step + 1) / float(w)
    span = max(1, total - w)
    prog = min(1.0, max(0.0, (step - w) / span))
    r = float(tcfg.min_lr_ratio)
    return r + (1.0 - r) * 0.5 * (1.0 + math.cos(math.pi * prog))


def make_scheduler(optimizer: "torch.optim.Optimizer", tcfg: TrainConfig) -> "torch.optim.lr_scheduler.LRScheduler":
    """LambdaLR: linear warm-up over ``warmup_steps``, then cosine from 1 to
    ``min_lr_ratio`` at ``tcfg.steps`` (see ``lr_factor``)."""
    import torch

    snapshot = TrainConfig(**tcfg.to_dict())
    return torch.optim.lr_scheduler.LambdaLR(optimizer, lambda s: lr_factor(s, snapshot))


def _utc_now() -> str:
    """Current UTC time, ISO-8601 with seconds."""
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _jsonable(x: Any) -> Any:
    """Copy of ``x`` that ``json.dumps`` accepts (non-finite floats become None)."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if hasattr(x, "item") and callable(x.item):
        try:
            return _jsonable(x.item())
        except (ValueError, RuntimeError):
            return str(x)
    return x


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def write_manifest(out_dir: str | Path, payload: dict[str, Any]) -> Path:
    """Write ``<out>/manifest.json`` atomically (sorted keys, indent 2).

    Payload keys: "run" (dir name), "created_utc", "updated_utc", "status"
    ("running" | "completed" | "interrupted" | "crashed"; "crashed" adds
    "error" and "emergency_ckpt"), "command" (argv), "git"
    (``git_info``), "config" ({"model", "train"}), "data" (``data_hashes``),
    "seeds" (``set_seeds``), "env" ({"python", "torch", "numpy", "device",
    "cuda_device_name", "amp"}), "resumed_from" (path or None), "steps"
    (target), "final" ({"step", "loss", "wall_s"} when completed).
    """
    path = Path(out_dir) / "manifest.json"
    _atomic_write_text(path, json.dumps(_jsonable(payload), sort_keys=True, indent=2) + "\n")
    return path


# --------------------------------------------------------------------------- RNG and checkpoints

def _get_rng() -> dict[str, Any]:
    """Python, numpy, torch CPU and CUDA RNG states."""
    import numpy as np
    import torch

    return {"python": random.getstate(), "numpy": np.random.get_state(), "torch": torch.get_rng_state(),
            "cuda": torch.cuda.get_rng_state_all() if torch.cuda.is_available() else None}


def _set_rng(rng: dict[str, Any]) -> None:
    """Restore ``_get_rng`` output (CUDA states only when CUDA is available)."""
    import numpy as np
    import torch

    random.setstate(rng["python"])
    np.random.set_state(rng["numpy"])
    torch.set_rng_state(rng["torch"])
    if rng.get("cuda") is not None and torch.cuda.is_available():
        torch.cuda.set_rng_state_all(rng["cuda"])


def _resolve_resume(resume: str | None, out_dir: Path) -> Path | None:
    """Checkpoint path of ``--resume`` ("" or "last" = ``<out>/ckpt/last.pt``)."""
    if resume is None:
        return None
    if resume in ("", "last"):
        return out_dir / "ckpt" / "last.pt"
    return Path(resume)


def _ckpt_step(path: Path) -> int | None:
    """Step number of a ``step-NNNNNNN.pt`` file name (None otherwise)."""
    stem = path.name[len("step-"):-len(".pt")] if path.name.startswith("step-") and path.name.endswith(".pt") else ""
    return int(stem) if stem.isdigit() else None


def later_checkpoints(out_dir: str | Path, step: int) -> list[Path]:
    """Step checkpoints in ``<out>/ckpt`` later than ``step`` (sorted)."""
    ck = Path(out_dir) / "ckpt"
    found = [(n, p) for p in ck.glob("step-*.pt") if (n := _ckpt_step(p)) is not None and n > step]
    return [p for _n, p in sorted(found)]


def resume_run_dir(out_dir: str | Path, step: int, branch: str | None = None) -> Path:
    """Run directory a resume from ``step`` writes to.

    ``out_dir`` itself when it holds no step checkpoint later than ``step``.
    Otherwise the resume would start a second branch in the same directory:
    without ``branch`` this raises ValueError; with ``branch`` the run goes
    to ``<out>/branches/<branch>`` (which must not hold a later checkpoint
    either). ``out_dir`` is never changed here.
    """
    out = Path(out_dir)
    if branch is not None:
        if not branch or any(c in branch for c in "/\\") or branch in (".", ".."):
            raise ValueError(f"--branch must be a plain name, got {branch!r}")
        out = out / "branches" / branch
    later = later_checkpoints(out, step)
    if later:
        names = ", ".join(p.name for p in later[-3:])
        if branch is None:
            raise ValueError(
                f"resume from step {step}: {out} already holds later checkpoints ({names}); continuing here "
                f"would mix two branches. Resume from {out / 'ckpt' / 'last.pt'}, use a new --out, or pass "
                f"--branch NAME to continue in {out / 'branches' / 'NAME'}")
        raise ValueError(f"branch directory {out} already holds checkpoints later than step {step} ({names})")
    return out


def _set_aside_log_tail(path: Path, step: int) -> int:
    """Move records of ``path`` (JSONL) with "step" > ``step`` to
    ``<path>.stale-<step>``; returns how many were moved."""
    if not path.exists():
        return 0
    keep, stale = [], []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        try:
            st = json.loads(line).get("step")
        except (json.JSONDecodeError, AttributeError):
            st = None
        (stale if isinstance(st, int) and st > step else keep).append(line)
    if stale:
        side = path.with_name(f"{path.name}.stale-{step:07d}")
        with open(side, "a", encoding="utf-8", newline="\n") as f:
            f.writelines(stale)
        _atomic_write_text(path, "".join(keep))
    return len(stale)


def _load_payload(path: Path) -> dict[str, Any]:
    """Load a checkpoint of this project (own run dirs only: ``weights_only=False``)."""
    import torch

    from ..model.model import CHECKPOINT_FORMAT, CHECKPOINT_VERSION

    payload = torch.load(str(path), map_location="cpu", weights_only=False)
    if not isinstance(payload, dict) or payload.get("format") != CHECKPOINT_FORMAT:
        raise ValueError(f"{path} is not a {CHECKPOINT_FORMAT} file")
    if int(payload.get("format_version", -1)) > CHECKPOINT_VERSION:
        raise ValueError(f"{path} has a newer format_version than this code reads")
    return payload


# --------------------------------------------------------------------------- data assembly

def build_training_bank(data_dir: str | Path, codebooks: Any, device: Any = "cpu") -> Any:
    """``MemoryBank`` of ``eval/facts_train.jsonl`` (never heldout or adaptation
    facts), built like the eval "train" memory (``reason.build_memory_from_facts``)."""
    from ..memory import AssociativeMemory
    from ..model.core import MemoryBank
    from ..reason import build_memory_from_facts
    from .data import read_train_facts

    mem = AssociativeMemory(codebooks.dim, codebooks.kind)
    facts = read_train_facts(data_dir)  # split guard: raises on a heldout/adaptation subject
    if facts:
        build_memory_from_facts(facts, mem, codebooks, source_file="eval/facts_train.jsonl")
    del facts                           # host RAM: the fact rows are not needed next to the bank (Amendment 3)
    return MemoryBank.from_memory(mem, device=device)


def build_batcher(mcfg: "ModelConfig", tcfg: TrainConfig, data_dir: str | Path, cache_dir: str | Path,
                  codebooks: Any) -> Any:
    """``MixedBatcher`` of the enabled training streams (split guard applied:
    text split "train", physics split "train", align over facts_train)."""
    from . import data as D

    seeds = {k: int(tcfg.seed) + v for k, v in D.LOADER_SEED_OFFSETS.items()}
    text = phys = align = None
    if tcfg.text_batch > 0:
        text = D.ByteStreamLoader(data_dir, "train", tcfg.text_batch, tcfg.text_seq_patches,
                                  mcfg.patch_bytes, seeds["text"])
        if text.split != "train":  # pragma: no cover - guard
            raise D.SplitGuardError("training text stream must read the train split")
    if tcfg.phys_batch > 0:
        arrays = D.load_physics_split("train", tcfg.phys_train_episodes, tcfg.phys_episode_steps, cache_dir,
                                      action_prob=tcfg.phys_action_prob, base_seed=PHYSICS_DATA_BASE_SEED)
        phys = D.PhysicsEpisodeLoader(arrays, tcfg.phys_batch, tcfg.phys_seq_len, seeds["phys"],
                                      mcfg.value_gamma, max_balls=mcfg.max_balls)
    if tcfg.align_batch > 0:
        align = D.AlignmentLoader(data_dir, codebooks, tcfg.align_batch, mcfg.patch_bytes,
                                  tcfg.align_max_bytes, seeds["align"], tcfg.align_question_ratio,
                                  relation_slots=mcfg.binding_relation_slots)
    return D.MixedBatcher(text=text, phys=phys, align=align)


def _stream_summary(batcher: Any) -> dict[str, Any]:
    """Sizes of the training streams for the manifest."""
    out: dict[str, Any] = {}
    ld = batcher.loaders
    if "text" in ld:
        out["text"] = {"split": ld["text"].split, "documents": ld["text"].n_docs,
                       "excluded_titles": ld["text"].n_excluded, "bytes": ld["text"].n_bytes}
    if "phys" in ld:
        out["phys"] = {"split": "train", "episodes": ld["phys"].E, "episode_steps": ld["phys"].steps,
                       "base_seed": PHYSICS_DATA_BASE_SEED}
    if "align" in ld:
        out["align"] = dict(ld["align"].stats)
    return out


def validation_bpb(model: "UnifiedModel", data_dir: str | Path, seq_patches: int, max_bytes: int,
                   memory: Any = None, device: Any = "cpu", amp: bool = False,
                   rows: int = VAL_ROWS) -> dict[str, Any] | None:
    """Bits per byte over about ``max_bytes`` predicted bytes of the val split
    (``ByteStreamLoader`` with a fixed seed, carried state, ``text_nll``).
    Returns {"val_bpb", "val_bytes"} or None when the split has no documents.
    Consumes no global RNG; restores the model's train/eval mode."""
    import torch

    from .data import ByteStreamLoader

    try:
        loader = ByteStreamLoader(data_dir, "val", rows, seq_patches, model.cfg.patch_bytes, VAL_TEXT_SEED)
    except ValueError:
        return None
    was_training = model.training
    model.eval()
    nll, nb, st = 0.0, 0, None
    try:
        with torch.no_grad(), _autocast(torch.device(device), amp):
            while nb < max_bytes:
                chunk = loader.next_batch()["bytes"]
                n, b, st = model.text_nll(chunk, st, memory)
                nll += float(n.double().sum())
                nb += int(b.sum())
    finally:
        model.train(was_training)
    return {"val_bpb": nll / max(1, nb) / math.log(2.0), "val_bytes": nb}


def _autocast(device: "torch.device", amp: bool) -> Any:
    """fp16 autocast on CUDA when ``amp``; a null context otherwise (never bf16)."""
    import torch

    if amp and device.type == "cuda":
        return torch.autocast("cuda", dtype=torch.float16)
    return contextlib.nullcontext()


def _moment_counts(batch: dict[str, Any], moments: dict[str, "torch.Tensor"]) -> dict[str, tuple[Any, int]]:
    """Per stream: (counts long ``[L, M]`` over valid (b, t), number of valid (b, t))."""
    import torch

    out: dict[str, tuple[Any, int]] = {}
    for stream, m in moments.items():
        B, T = m.shape[:2]
        valid = torch.ones(B, T, dtype=torch.bool, device=m.device)
        if stream == "phys" and "valid" in batch.get("phys", {}):
            valid = batch["phys"]["valid"].to(m.device).bool()
        elif stream == "align" and "n_patches" in batch.get("align", {}):
            ab = batch["align"]
            n = ab["n_patches"].to(m.device).long()
            if "fact_mask" in ab:
                n = n + (ab["fact_mask"].to(m.device).float() > 0.5).long()
            valid = torch.arange(T, device=m.device)[None, :] < n[:, None]
        counts = (m & valid[:, :, None, None]).sum(dim=(0, 1))
        out[stream] = (counts, int(valid.sum()))
    return out


# --------------------------------------------------------------------------- training

def train(mcfg: "ModelConfig", tcfg: TrainConfig, data_dir: str | Path, out_dir: str | Path,
          device: str = "cpu", resume: str | None = None, argv: Sequence[str] | None = None,
          stop_after: int | None = None, verbose: bool = True, branch: str | None = None,
          micro_batches: int = 1) -> dict[str, Any]:
    """Run training as described in the module docstring and return the
    final summary {"step", "loss", "losses", "wall_s", "ckpt", "status",
    "out"}.

    ``resume``: checkpoint path ("" or "last" = ``<out>/ckpt/last.pt``).
    ``branch``: with ``resume``, continue in ``<out>/branches/<branch>``;
    needed when ``<out>`` holds checkpoints later than the resume step
    (``resume_run_dir``). ``stop_after``: stop (checkpoint, status
    "interrupted") once this many optimizer steps are done, keeping
    ``tcfg.steps`` as the schedule length; used to test resume equivalence.
    ``verbose`` prints one line per log step. Ctrl-C stops at the next step
    boundary with a checkpoint and status "interrupted"; any other exception
    sets status "crashed", writes an emergency checkpoint when the state is
    at a step boundary, and is re-raised (module docstring).
    ``micro_batches`` > 1 (contingency K2 of the S1 study, PREREG.md section
    10 and Amendment 2): the same batch and update, computed over that many
    micro-batches with gradient accumulation (``ucm.train.micro``).
    """
    import numpy as np
    import torch

    from ..model.core import CoreState, plastic_checkpoint_mode, presearch_read_mode
    from ..model.model import UnifiedModel
    from ..reason import make_codebooks
    from .data import batch_to_device, check_data_manifest

    t0 = time.perf_counter()
    mcfg.validate()
    tcfg.validate()
    micro_batches = int(micro_batches)
    if micro_batches != 1:
        from .micro import check_divisible

        check_divisible(tcfg, micro_batches, mcfg.dropout)
    dev = torch.device(device)
    if dev.type == "cuda" and not torch.cuda.is_available():
        raise ValueError("device 'cuda' requested but CUDA is not available")
    data_dir, out = Path(data_dir), Path(out_dir)
    say = print if verbose else (lambda *a, **k: None)

    check_data_manifest(data_dir)
    amp_on = tcfg.amp == "fp16" and dev.type == "cuda"
    if tcfg.amp == "fp16" and not amp_on:
        say("note: amp fp16 applies on CUDA only; running float32 on", dev.type)

    resume_path = _resolve_resume(resume, out)
    payload: dict[str, Any] | None = None
    if resume_path is None and branch is not None:
        raise ValueError("branch applies to a resumed run only")
    if resume_path is not None:
        if not resume_path.exists():
            raise ValueError(f"no checkpoint to resume at {resume_path}")
        payload = _load_payload(resume_path)
        out = resume_run_dir(out, int(payload["step"]), branch)
        if branch is not None:
            say(f"branch: continuing from step {int(payload['step'])} in {out}")
        for name in ("train.jsonl", "moments.jsonl"):
            moved = _set_aside_log_tail(out / "logs" / name, int(payload["step"]))
            if moved:
                say(f"note: {moved} records of logs/{name} after step {int(payload['step'])} moved to "
                    f"logs/{name}.stale-{int(payload['step']):07d}")
        if payload["model_config"] != mcfg.to_dict():
            raise ValueError("resume: the model config differs from the checkpoint's model_config")
        old = payload.get("train_config") or {}
        diff = sorted(k for k, v in tcfg.to_dict().items() if old.get(k) != v and k not in _RESUME_FREE_FIELDS)
        if diff:
            say(f"note: resume with train config changes {diff}; the run is not a pure continuation")

    for sub in ("ckpt", "logs", "cache"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    seeds = set_seeds(tcfg.seed, tcfg.deterministic)
    model = UnifiedModel(mcfg).to(dev)
    model.train()
    codebooks = make_codebooks(mcfg.hv_dim, seed=mcfg.hv_seed, kind=mcfg.hv_kind)
    bank = None
    if tcfg.use_memory and (tcfg.text_batch > 0 or tcfg.align_batch > 0):
        bank = build_training_bank(data_dir, codebooks, device=dev)
    batcher = build_batcher(mcfg, tcfg, data_dir, out / "cache", codebooks)
    opt = make_optimizer(model, tcfg)
    sched = make_scheduler(opt, tcfg)
    scaler = torch.amp.GradScaler("cuda") if amp_on else None

    step = 0
    carry: dict[str, CoreState] | None = None
    created = _utc_now()
    man_path = out / "manifest.json"
    if man_path.exists():
        try:
            created = json.loads(man_path.read_text(encoding="utf-8")).get("created_utc") or created
        except (json.JSONDecodeError, OSError):
            pass
    if payload is not None:
        model.load_state_dict(payload["model_state"])
        opt.load_state_dict(payload["optimizer"])
        sched.load_state_dict(payload["scheduler"])
        if scaler is not None and payload.get("scaler"):
            scaler.load_state_dict(payload["scaler"])
        step = int(payload["step"])
        batcher.load_state_dict(payload["loaders"])
        if payload.get("carry_state"):
            carry = {k: CoreState.from_state_dict(v).to(dev) for k, v in payload["carry_state"].items()}
        _set_rng(payload["rng"])
        say(f"resumed from {resume_path} at step {step}")

    git = git_info()
    data_info = data_hashes(data_dir)
    config = {"model": mcfg.to_dict(), "train": tcfg.to_dict()}
    _atomic_write_text(out / "config.json", json.dumps(config, sort_keys=True, indent=2) + "\n")
    manifest: dict[str, Any] = {
        "run": out.resolve().name, "created_utc": created, "updated_utc": _utc_now(), "status": "running",
        "command": list(argv) if argv is not None else list(sys.argv), "git": git, "config": config,
        "data": data_info, "seeds": seeds,
        "env": {"python": platform.python_version(), "torch": torch.__version__, "numpy": np.__version__,
                "device": str(dev), "cuda_device_name": torch.cuda.get_device_name(dev) if dev.type == "cuda" else None,
                "amp": "fp16" if amp_on else "none",
                # PREREG.md Amendment 4: the memory read mode this process uses (pre-search and its fp16 GEMM mode)
                "memory_read": presearch_read_mode(mcfg, dev)},
        "resumed_from": str(resume_path) if resume_path is not None else None,
        "steps": int(tcfg.steps), "final": None,
        "streams": _stream_summary(batcher), "memory_bank_entries": len(bank) if bank is not None else 0,
        "params": model.num_parameters(), "micro_batches": micro_batches,
        # PREREG.md Amendment 6: segment length of the recomputed plastic loop (not part of any config hash);
        # "applies" when the gradient flows through F (arm D)
        "plastic_checkpoint": {**plastic_checkpoint_mode(),
                               "applies": bool(mcfg.plastic and mcfg.plastic_grad_through_F)},
    }
    write_manifest(out, manifest)

    ckpt_dir = out / "ckpt"
    last_saved = step if payload is not None else -1

    def save(at: int) -> Path:
        path = ckpt_dir / f"step-{at:07d}.pt"
        model.save_checkpoint(
            str(path), train_config=tcfg.to_dict(), step=int(at), optimizer=opt.state_dict(),
            scheduler=sched.state_dict(), scaler=scaler.state_dict() if scaler is not None else None,
            rng=_get_rng(), loaders=batcher.state_dict(),
            carry_state={k: v.state_dict() for k, v in carry.items()} if carry else None,
            git=git, data=data_info, created_utc=_utc_now())
        fd, tmp = tempfile.mkstemp(dir=ckpt_dir, prefix=".tmp-", suffix=".pt")
        os.close(fd)
        try:
            shutil.copyfile(path, tmp)
            os.replace(tmp, ckpt_dir / "last.pt")
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        olds = sorted(ckpt_dir.glob("step-*.pt"))
        for p in olds[:-int(tcfg.keep_ckpts)]:
            p.unlink()
        return path

    P = mcfg.patch_bytes
    text_bytes_step = tcfg.text_batch * tcfg.text_seq_patches * P if tcfg.text_batch > 0 else 0
    log_f = open(out / "logs" / "train.jsonl", "a", encoding="utf-8", newline="\n")
    mom_f = open(out / "logs" / "moments.jsonl", "a", encoding="utf-8", newline="\n")
    mom_acc: dict[str, list[Any]] = {}
    t_last, steps_since = time.perf_counter(), 0
    last_loss: float | None = None
    last_losses: dict[str, float] = {}
    status = "running"
    target = int(tcfg.steps) if stop_after is None else min(int(tcfg.steps), int(stop_after))
    # phase: "boundary" (state consistent at `step`), "step" (batch drawn, no
    # update applied yet: roll back loaders and RNG), "commit" (optimizer and
    # scheduler update running: no consistent state to save)
    phase = "boundary"
    snap: tuple[dict[str, Any], dict[str, Any]] | None = None
    sigint = {"count": 0}
    crash: BaseException | None = None
    consistent = True

    def on_sigint(signum: int, frame: Any) -> None:
        sigint["count"] += 1
        if sigint["count"] >= 2:
            raise KeyboardInterrupt
        say("interrupt requested; stopping after this step (Ctrl-C again to stop at once)")

    old_handler = None
    if threading.current_thread() is threading.main_thread():
        try:
            old_handler = signal.signal(signal.SIGINT, on_sigint)
        except (ValueError, OSError):  # pragma: no cover - platforms without signals
            old_handler = None
    try:
        while step < target:
            snap = (batcher.state_dict(), _get_rng())
            phase = "step"
            batch = batch_to_device(batcher.next_batch(), dev)
            log_now = (step + 1) % tcfg.log_every == 0 or step + 1 == tcfg.steps
            lr = float(opt.param_groups[0]["lr"])
            if micro_batches > 1:
                # contingency K2: the same update over micro-batches (gradient accumulation, whole-batch reductions)
                from .micro import bp_accumulate

                opt.zero_grad(set_to_none=True)
                res = bp_accumulate(model, batch, carry if tcfg.carry_state else None, bank, dev, amp_on, scaler,
                                    micro_batches, log_now)
                loss = res.loss
                if not bool(torch.isfinite(loss.detach())):
                    raise FloatingPointError(f"non-finite loss {float(loss.detach())} at step {step + 1}")
                if scaler is not None:
                    scaler.unscale_(opt)
            else:
                with _autocast(dev, amp_on):
                    res = model(batch, state=carry if tcfg.carry_state else None, memory=bank,
                                with_diagnostics=log_now)
                loss = res.loss
                if not bool(torch.isfinite(loss.detach())):
                    raise FloatingPointError(f"non-finite loss {float(loss.detach())} at step {step + 1}")
                opt.zero_grad(set_to_none=True)
                if scaler is not None:
                    scaler.scale(loss).backward()
                    scaler.unscale_(opt)
                else:
                    loss.backward()
            gn = torch.nn.utils.clip_grad_norm_(model.parameters(), float(tcfg.grad_clip))
            phase = "commit"
            if scaler is not None:
                scaler.step(opt)
                scaler.update()
            else:
                opt.step()
            sched.step()
            carry = {k: v.detach() for k, v in res.state.items()} if tcfg.carry_state else None
            step += 1
            phase = "boundary"
            steps_since += 1
            for stream, (cnt, n) in _moment_counts(batch, res.moments).items():
                acc = mom_acc.setdefault(stream, [0, 0])
                acc[0] = acc[0] + cnt
                acc[1] += n
            if log_now:
                last_loss = float(loss.detach())
                last_losses = {k: float(v.detach()) for k, v in res.losses.items()}
                now = time.perf_counter()
                dt = max(now - t_last, 1e-9)
                rec = {"step": step, "lr": lr, "loss": last_loss, "losses": last_losses,
                       "diagnostics": res.diagnostics, "grad_norm": float(gn),
                       "bytes_per_s": text_bytes_step * steps_since / dt, "steps_per_s": steps_since / dt,
                       "elapsed_s": now - t0, "amp_scale": float(scaler.get_scale()) if scaler is not None else None}
                log_f.write(json.dumps(_jsonable(rec), sort_keys=True) + "\n")
                for stream, (cnt, n) in sorted(mom_acc.items()):
                    mom_f.write(json.dumps({"step": step, "stream": stream, "counts": cnt.tolist(), "steps": n},
                                           sort_keys=True) + "\n")
                log_f.flush(), mom_f.flush()
                mom_acc.clear()
                t_last, steps_since = now, 0
                bpb = res.diagnostics.get("text/bpb")
                say(f"step {step}/{tcfg.steps} loss {last_loss:.4f}"
                    + (f" bpb {bpb:.3f}" if bpb is not None else "")
                    + f" lr {lr:.2e} gnorm {float(gn):.3f} {rec['steps_per_s']:.2f} step/s")
            if tcfg.val_every and step % tcfg.val_every == 0:
                val = validation_bpb(model, data_dir, tcfg.text_seq_patches, tcfg.val_bytes, bank, dev, amp_on)
                if val is not None:
                    log_f.write(json.dumps(_jsonable({"step": step, **val}), sort_keys=True) + "\n")
                    log_f.flush()
                    say(f"step {step} val_bpb {val['val_bpb']:.4f} over {val['val_bytes']} bytes")
            if step % tcfg.ckpt_every == 0 and step < target:
                save(step)
                last_saved = step
            if sigint["count"]:
                break
        status = "completed" if step >= int(tcfg.steps) else "interrupted"
    except KeyboardInterrupt:
        status = "interrupted"
    except Exception as exc:  # noqa: BLE001 - recorded in the manifest and re-raised below
        status = "crashed"
        crash = exc
    finally:
        log_f.close()
        mom_f.close()
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)
    if status in ("interrupted", "crashed") and phase != "boundary":
        if phase == "step" and snap is not None:
            batcher.load_state_dict(snap[0])     # the drawn batch was not trained on
            _set_rng(snap[1])
        else:
            consistent = False
    ckpt = ckpt_dir / "last.pt"
    emergency: str | None = None
    if not consistent:
        say(f"{status} during the optimizer update of step {step + 1}; no checkpoint written "
            f"(last checkpoint: step {last_saved})")
    elif step != last_saved or not ckpt.exists():
        try:
            emergency = str(save(step))
        except Exception as exc:  # noqa: BLE001 - the original error matters more
            if crash is None:
                raise
            say(f"emergency checkpoint not written: {type(exc).__name__}: {exc}")
    wall = time.perf_counter() - t0
    manifest.update({"status": status, "updated_utc": _utc_now(),
                     "final": {"step": step, "loss": last_loss, "wall_s": wall}})
    if crash is not None:
        manifest["error"] = f"{type(crash).__name__}: {crash}"
        manifest["emergency_ckpt"] = emergency
    write_manifest(out, manifest)
    say(f"{status} at step {step}; checkpoint {ckpt if consistent else 'not written'}")
    if crash is not None:
        raise crash
    return {"step": step, "loss": last_loss, "losses": last_losses, "wall_s": wall, "ckpt": str(ckpt),
            "status": status, "out": str(out)}


# --------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    """Argument parser for the CLI documented in the module docstring."""
    p = argparse.ArgumentParser(prog="python -m ucm.train.train_bp",
                                description="Train the Stage 1.1 unified model with backprop (truncated BPTT).")
    p.add_argument("--config", default=None,
                   help="preset (tiny|smoke|s1) or JSON/YAML file {preset, model, train}; "
                        "optional with --resume (the checkpoint's configs are used)")
    p.add_argument("--data", required=True, help="prepared data directory (python -m ucm.data.prepare)")
    p.add_argument("--out", required=True, help="run directory")
    p.add_argument("--steps", type=int, default=None, help="optimizer steps (overrides the config)")
    p.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    p.add_argument("--seed", type=int, default=None, help="run seed (overrides the config)")
    p.add_argument("--resume", nargs="?", const="", default=None, metavar="PATH",
                   help="resume from PATH, or from <out>/ckpt/last.pt without a value")
    p.add_argument("--branch", default=None, metavar="NAME",
                   help="with --resume from an older checkpoint: continue in <out>/branches/NAME")
    p.add_argument("--amp", action="store_true", help="fp16 autocast + GradScaler (CUDA only)")
    p.add_argument("--log-every", type=int, default=None)
    p.add_argument("--ckpt-every", type=int, default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code (0 on success, 130
    when interrupted, 2 on a usage error)."""
    from ..model.config import ModelConfig

    args = build_parser().parse_args(argv)
    out = Path(args.out)
    resume_path = _resolve_resume(args.resume, out)
    try:
        if resume_path is not None:
            if not resume_path.exists():
                print(f"error: no checkpoint to resume at {resume_path}", file=sys.stderr)
                return 2
            payload = _load_payload(resume_path)
            if args.config is not None:
                print("note: --resume uses the model and train config stored in the checkpoint")
            mcfg = ModelConfig.from_dict(payload["model_config"])
            tcfg = TrainConfig.from_dict(dict(payload["train_config"]))
            if args.seed is not None and args.seed != tcfg.seed:
                print("note: --seed is ignored on resume (the checkpoint's seed and RNG states are used)")
            resume_run_dir(out, int(payload["step"]), args.branch)
            del payload
        else:
            if args.config is None:
                print("error: --config is required unless --resume is given", file=sys.stderr)
                return 2
            if args.branch is not None:
                print("error: --branch applies with --resume only", file=sys.stderr)
                return 2
            mcfg, tcfg = load_run_config(args.config, args.seed)
        if args.steps is not None:
            tcfg.steps = int(args.steps)
        if args.log_every is not None:
            tcfg.log_every = int(args.log_every)
        if args.ckpt_every is not None:
            tcfg.ckpt_every = int(args.ckpt_every)
        if args.amp:
            tcfg.amp = "fp16"
        tcfg.validate()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    cmd = ["python", "-m", "ucm.train.train_bp", *(list(argv) if argv is not None else sys.argv[1:])]
    summary = train(mcfg, tcfg, args.data, out, device=args.device,
                    resume=str(resume_path) if resume_path is not None else None, argv=cmd, branch=args.branch)
    return 0 if summary["status"] == "completed" else 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
