"""Shared helpers of the S1.2 learning-rule trainers (arms B and C of
``experiments/s1/PREREG.md``).

COORDINATION HEADER (shared file: read this before editing)
-----------------------------------------------------------
Owners: the PC implementer (arm B, ``ucm/train/train_pc.py``, created this
file) and the FF implementer (arm C, ``ucm/train/train_ff.py``). Both may
add to it. Rules:

* Add names; do not rename a public name below or change what it does
  without telling the other owner (the other trainer and its tests use it).
* Rule-specific maths (PC energies and inference, FF goodness and negatives)
  stays in the rule's own module. Only bookkeeping that every rule shares
  lives here: the HARD RULE guard, config files with a rule section, the
  owner map of the parameters, the batch digest and the training loop.
* Put additions under a section marker ``# ===== <topic> (added by <owner>)``.

Public names (used by ``train_pc``; ``train_ff`` may use them):

* ``DEV_LABEL``, ``STUDY_SEEDS``, ``DEV_SEED_MIN``, ``RULES``, ``HardRuleError``
* ``param_owner(name, cfg)``, ``owner_param_names(model)``
* ``check_hard_rule(mcfg, tcfg, study=False, ...)``
* ``load_rule_run_config(config, seed, rule)``
* ``batch_digest(prev_hex, batch)``
* ``StepContext``, ``StepResult``, ``run_rule_training(...)``
* ``add_common_cli_args(parser)``, ``resolve_cli_configs(args, rule, ...)``
* ``write_log_headers(run_dir, label)`` (dev label as the first log record)

Conventions of a rule run directory (same layout as ``train_bp``, plus):

* ``config.json`` = {"model", "train", "rule", "rule_config"} (+ "label" in dev runs);
* ``logs/train.jsonl`` and ``logs/moments.jsonl`` of a dev run start with the
  header record ``{"header": true, "label": "dev/smoke, not study"}``;
* ``manifest.json`` adds "rule", "rule_config", "label" ("dev/smoke, not
  study" unless ``--study``), "study", "freeze_sha256", "batch_sha256"
  (running digest of every training batch, gate G3) and "peak_mem_mb";
* checkpoints add the extra keys "rule", "rule_config" and "batch_sha256"
  (``UnifiedModel.load_checkpoint`` ignores them, so ``ucm.eval.run`` reads
  rule checkpoints unchanged).

HARD RULE (PREREG.md, header and section 9): without ``study=True`` a run is
refused when it uses the ``s1`` preset (train or model name), a model config
equal to the ``s1`` preset (arm-specific plastic fields and the name left
out), a study seed (101-103) or any seed below 900. ``study=True`` needs
``experiments/s1/FREEZE.md`` and a clean git tree; its sha256 goes into the
manifest. Every printed line of a dev run starts with ``[dev/smoke, not study]``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from . import train_bp as TB

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    import torch

    from ..model.config import ModelConfig
    from ..model.core import CoreState
    from ..model.model import UnifiedModel

#: Label of every dev / smoke run (manifest "label" and printed prefix).
DEV_LABEL = "dev/smoke, not study"

#: Study seeds fixed in PREREG.md section 5 (never used without ``study``).
STUDY_SEEDS = (101, 102, 103)

#: Smallest dev seed (PREREG.md section 5).
DEV_SEED_MIN = 900

#: Rule names recorded in config.json / manifest.json ("rule").
RULES = ("bp", "pc", "ff")

#: ModelConfig fields that differ between arms (PREREG.md section 2); left
#: out when a config is compared with the ``s1`` preset.
ARM_MODEL_FIELDS = ("name", "plastic_eta", "plastic_lambda", "plastic_learnable", "plastic_grad_through_F")

#: Default location of FREEZE.md (relative to ``unified/``).
FREEZE_PATH = Path(__file__).resolve().parents[2] / "experiments" / "s1" / "FREEZE.md"


class HardRuleError(ValueError):
    """A run that the HARD RULE of PREREG.md forbids (study seed or config without ``study``)."""


# ===== parameter owners (added by PC)

def param_owner(name: str, cfg: "ModelConfig") -> str:
    """Module that owns the ``UnifiedModel`` parameter ``name``.

    Owners: "input" (byte / physics / action / fact encoders and the
    modality embedding: they produce the encoded input x), "level<l>"
    (``core.levels.<l>`` with its router, gates, ``TD_l``, plastic
    ``W_slow`` and output norm; plus ``core.reader`` for l = ``mem_level``),
    "readout" (``core.W_read``, ``core.read_norm``) and one owner per head:
    "head:byte", "head:phys", "head:value", "head:bind". FF blocks are
    unions of these (block 0 = input + level0; readout block = readout +
    heads). Raises ValueError for an unknown name.
    """
    parts = name.split(".")
    top = parts[0]
    if top in ("byte_enc", "phys_enc", "act_enc", "fact_enc", "modality"):
        return "input"
    if top == "core":
        if len(parts) > 2 and parts[1] == "levels":
            return f"level{int(parts[2])}"
        if parts[1] == "reader":
            return f"level{cfg.mem_level}"
        if parts[1] in ("W_read", "read_norm"):
            return "readout"
    heads = {"byte_head": "head:byte", "phys_dec": "head:phys", "value_head": "head:value",
             "binding_head": "head:bind"}
    if top in heads:
        return heads[top]
    raise ValueError(f"parameter {name!r} has no owner module")


def owner_param_names(model: "UnifiedModel") -> dict[str, list[str]]:
    """{owner: [parameter names]} for every parameter of ``model`` (see ``param_owner``)."""
    out: dict[str, list[str]] = {}
    for name, _p in model.named_parameters():
        out.setdefault(param_owner(name, model.cfg), []).append(name)
    return out


# ===== HARD RULE guard (added by PC)

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_study_config(mcfg: "ModelConfig", tcfg: TB.TrainConfig) -> bool:
    """True when the train or model config is the ``s1`` preset (by name, or
    a model config equal to it with ``ARM_MODEL_FIELDS`` left out)."""
    from ..model.config import ModelConfig

    if mcfg.name == "s1" or tcfg.name == "s1":
        return True
    ref = ModelConfig.preset("s1").to_dict()
    mine = mcfg.to_dict()
    return all(mine.get(k) == v for k, v in ref.items() if k not in ARM_MODEL_FIELDS)


def check_hard_rule(mcfg: "ModelConfig", tcfg: TB.TrainConfig, study: bool = False,
                    freeze_path: str | Path | None = None, git: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Enforce the HARD RULE and return {"label", "study", "freeze_sha256"}.

    Without ``study``: raises ``HardRuleError`` for the ``s1`` config
    (``is_study_config``), a study seed or a seed below ``DEV_SEED_MIN``.
    With ``study``: needs ``freeze_path`` (default ``FREEZE_PATH``) to exist
    and the git tree to be clean (``git`` defaults to ``train_bp.git_info()``).
    """
    seed = int(tcfg.seed)
    if not study:
        if is_study_config(mcfg, tcfg):
            raise HardRuleError("the s1 (study) config is refused without --study (PREREG.md HARD RULE); "
                                "use the tiny or smoke preset for development")
        if seed in STUDY_SEEDS:
            raise HardRuleError(f"seed {seed} is a study seed; it is refused without --study (PREREG.md HARD RULE)")
        if seed < DEV_SEED_MIN:
            raise HardRuleError(f"seed {seed} is below {DEV_SEED_MIN}; development runs use dev seeds >= "
                                f"{DEV_SEED_MIN} (PREREG.md section 5)")
        return {"label": DEV_LABEL, "study": False, "freeze_sha256": None}
    path = Path(freeze_path) if freeze_path is not None else FREEZE_PATH
    if not path.exists():
        raise HardRuleError(f"--study needs {path} (PREREG.md section 9)")
    info = dict(git) if git is not None else TB.git_info()
    if info.get("dirty") is not False:
        raise HardRuleError("--study needs a clean git tree (PREREG.md section 9)")
    return {"label": "study", "study": True, "freeze_sha256": _sha256_file(path)}


# ===== config files with a rule section (added by PC)

def load_rule_run_config(config: str, seed: int | None, rule: str) -> tuple["ModelConfig", TB.TrainConfig, dict]:
    """Resolve ``--config`` like ``train_bp.load_run_config`` and also return
    the file's rule section.

    A file may hold {"preset", "model", "train", "rule", "rule_config"};
    "rule", when given, must equal ``rule``. Returns ``(mcfg, tcfg,
    rule_config)`` (``rule_config`` is {} for a preset name).
    """
    from ..model.config import ModelConfig

    if config in TB.TRAIN_PRESET_NAMES:
        mcfg, tcfg = TB.load_run_config(config, seed)
        return mcfg, tcfg, {}
    path = Path(config)
    if not path.exists():
        raise ValueError(f"--config {config!r} is neither a preset {TB.TRAIN_PRESET_NAMES} nor a file")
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
    unknown = sorted(set(d) - {"preset", "model", "train", "rule", "rule_config"})
    if unknown:
        raise ValueError(f"{path}: unknown top-level key(s) {unknown}; expected preset, model, train, rule, "
                         f"rule_config")
    if "rule" in d and d["rule"] != rule:
        raise ValueError(f"{path}: rule {d['rule']!r} does not match this trainer ({rule!r})")
    preset = d.get("preset")
    model_over = dict(d.get("model") or {})
    train_over = dict(d.get("train") or {})
    if preset is not None:
        mcfg = ModelConfig.preset(str(preset), **model_over)
        tcfg = TB.TrainConfig.preset(str(preset), **train_over)
    else:
        mcfg = ModelConfig.from_dict(model_over)
        tcfg = TB.TrainConfig.from_dict(train_over)
    if seed is not None:
        tcfg.seed = int(seed)
    return mcfg.validate(), tcfg.validate(), dict(d.get("rule_config") or {})


# ===== batch digest, gate G3 (added by PC)

def batch_digest(prev_hex: str | None, batch: Mapping[str, Any]) -> str:
    """Running sha256 over training batches: ``sha256(prev || batch)``.

    Every tensor of every stream is hashed in sorted key order (dtype, shape
    and raw bytes), lists of strings as JSON. The same batch sequence gives
    the same digest in every arm (PREREG.md gate G3).
    """
    import torch

    h = hashlib.sha256(bytes.fromhex(prev_hex) if prev_hex else b"")

    def feed(key: str, v: Any) -> None:
        h.update(key.encode("utf-8"))
        if isinstance(v, torch.Tensor):
            t = v.detach().to("cpu").contiguous()
            h.update(f"{t.dtype}{tuple(t.shape)}".encode("utf-8"))
            h.update(t.numpy().tobytes() if t.numel() else b"")
        elif isinstance(v, Mapping):
            for k in sorted(v):
                feed(f"{key}/{k}", v[k])
        else:
            h.update(json.dumps(v, sort_keys=True, default=str).encode("utf-8"))

    for stream in sorted(batch):
        feed(stream, batch[stream])
    return h.hexdigest()


# ===== shared training loop (added by PC)

@dataclass
class StepContext:
    """What a rule's step function may use (built once per run).

    model, bank (``MemoryBank`` or None), device, amp_on (fp16 autocast on
    CUDA), scaler (``GradScaler`` or None; only when the rule asked for one),
    tcfg, rule_config (dict), step (optimizer steps done before this one).
    """

    model: "UnifiedModel"
    bank: Any
    device: "torch.device"
    amp_on: bool
    scaler: Any
    tcfg: TB.TrainConfig
    rule_config: dict[str, Any]
    step: int = 0


@dataclass
class StepResult:
    """Result of one rule step. The step function leaves the update vector
    in ``param.grad`` (scaled by ``ctx.scaler`` when there is one) and the
    loop clips it and applies AdamW.

    loss:        float32 scalar tensor that is logged and checked for finiteness.
    losses:      unweighted S1.1 terms (``losses.LOSS_KEYS``) as floats.
    diagnostics: floats (as ``ModelOutput.diagnostics``; may be {} off log steps).
    state:       new carried state per stateful stream (``CoreState``).
    moments:     per stream, bool ``[B, T, L, M]`` moment events.
    extra:       rule-specific log record (JSON-able), written under the rule name.
    """

    loss: Any
    losses: dict[str, float]
    diagnostics: dict[str, float]
    state: dict[str, "CoreState"]
    moments: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


StepFn = Callable[[StepContext, dict, "dict[str, CoreState] | None", bool], StepResult]


def run_rule_training(rule: str, rule_config: Mapping[str, Any], step_fn: StepFn, mcfg: "ModelConfig",
                      tcfg: TB.TrainConfig, data_dir: str | Path, out_dir: str | Path, device: str = "cpu",
                      resume: str | None = None, argv: Sequence[str] | None = None,
                      stop_after: int | None = None, verbose: bool = True, branch: str | None = None,
                      study: bool = False, use_scaler: bool = False,
                      freeze_path: str | Path | None = None, micro_batches: int = 1) -> dict[str, Any]:
    """The ``train_bp.train`` loop with the update computed by ``step_fn``.

    Same run directory, data, split guard, optimizer (AdamW over
    ``parameter_groups``), schedule, global-norm clip, checkpoints, exact
    resume, branches, Ctrl-C and crash handling as ``train_bp.train`` (see
    its docstring). Per step: draw the mixed batch, update the batch
    digest, ``opt.zero_grad``, ``res = step_fn(ctx, batch, carry,
    with_diagnostics)`` (fills ``param.grad``), unscale (if a scaler),
    clip to ``grad_clip``, AdamW step, scheduler step, carry
    ``res.state`` detached. ``use_scaler`` creates a ``GradScaler`` on CUDA
    with fp16 (the step function must then scale its backward).
    ``micro_batches`` > 1 (contingency K2, PREREG.md section 10 and
    Amendment 2) replaces ``step_fn`` by the rule's micro-batched step
    (``ucm.train.micro.micro_step_fn``): the same batch and update over that
    many micro-batches; recorded as "micro_batches" in the manifest.

    Returns {"step", "loss", "losses", "wall_s", "ckpt", "status", "out",
    "label"}.
    """
    import numpy as np
    import torch

    from ..model.core import CoreState, presearch_read_mode
    from ..model.model import UnifiedModel
    from ..reason import make_codebooks
    from .data import batch_to_device, check_data_manifest

    if rule not in RULES:
        raise ValueError(f"unknown rule {rule!r}; expected one of {RULES}")
    rule_config = dict(rule_config)
    t0 = time.perf_counter()
    mcfg.validate()
    tcfg.validate()
    micro_batches = int(micro_batches)
    if micro_batches != 1:
        from .micro import check_divisible, micro_step_fn

        check_divisible(tcfg, micro_batches, mcfg.dropout)
        step_fn = micro_step_fn(rule, micro_batches, step_fn)
    guard = check_hard_rule(mcfg, tcfg, study=study, freeze_path=freeze_path)
    prefix = "" if guard["study"] else f"[{DEV_LABEL}] "
    dev = torch.device(device)
    if dev.type == "cuda" and not torch.cuda.is_available():
        raise ValueError("device 'cuda' requested but CUDA is not available")
    data_dir, out = Path(data_dir), Path(out_dir)

    def say(*a: Any) -> None:
        if verbose:
            print(prefix + " ".join(str(x) for x in a))

    check_data_manifest(data_dir)
    amp_on = tcfg.amp == "fp16" and dev.type == "cuda"
    if tcfg.amp == "fp16" and not amp_on:
        say("note: amp fp16 applies on CUDA only; running float32 on", dev.type)

    resume_path = TB._resolve_resume(resume, out)
    payload: dict[str, Any] | None = None
    if resume_path is None and branch is not None:
        raise ValueError("branch applies to a resumed run only")
    if resume_path is not None:
        if not resume_path.exists():
            raise ValueError(f"no checkpoint to resume at {resume_path}")
        payload = TB._load_payload(resume_path)
        ck_rule = payload.get("rule", "bp")
        if ck_rule != rule:
            raise ValueError(f"resume: {resume_path} was written by rule {ck_rule!r}; this trainer is {rule!r}")
        out = TB.resume_run_dir(out, int(payload["step"]), branch)
        if branch is not None:
            say(f"branch: continuing from step {int(payload['step'])} in {out}")
        for name in ("train.jsonl", "moments.jsonl"):
            moved = TB._set_aside_log_tail(out / "logs" / name, int(payload["step"]))
            if moved:
                say(f"note: {moved} records of logs/{name} after step {int(payload['step'])} moved to "
                    f"logs/{name}.stale-{int(payload['step']):07d}")
        if payload["model_config"] != mcfg.to_dict():
            raise ValueError("resume: the model config differs from the checkpoint's model_config")
        old = payload.get("train_config") or {}
        diff = sorted(k for k, v in tcfg.to_dict().items() if old.get(k) != v and k not in TB._RESUME_FREE_FIELDS)
        if diff:
            say(f"note: resume with train config changes {diff}; the run is not a pure continuation")
        if dict(payload.get("rule_config") or {}) != rule_config:
            say(f"note: resume with rule config {rule_config} (checkpoint: {payload.get('rule_config')}); "
                f"the run is not a pure continuation")

    for sub in ("ckpt", "logs", "cache"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    seeds = TB.set_seeds(tcfg.seed, tcfg.deterministic)
    model = UnifiedModel(mcfg).to(dev)
    model.train()
    codebooks = make_codebooks(mcfg.hv_dim, seed=mcfg.hv_seed, kind=mcfg.hv_kind)
    bank = None
    if tcfg.use_memory and (tcfg.text_batch > 0 or tcfg.align_batch > 0):
        bank = TB.build_training_bank(data_dir, codebooks, device=dev)
    batcher = TB.build_batcher(mcfg, tcfg, data_dir, out / "cache", codebooks)
    opt = TB.make_optimizer(model, tcfg)
    sched = TB.make_scheduler(opt, tcfg)
    scaler = torch.amp.GradScaler("cuda") if (amp_on and use_scaler) else None
    if dev.type == "cuda":
        torch.cuda.reset_peak_memory_stats(dev)

    step = 0
    carry: dict[str, CoreState] | None = None
    digest: str | None = None
    created = TB._utc_now()
    old_peak: Any = None
    old_cand: Any = None
    man_path = out / "manifest.json"
    if man_path.exists():
        try:
            old_man = json.loads(man_path.read_text(encoding="utf-8"))
            created = old_man.get("created_utc") or created
            if payload is not None:
                old_peak = old_man.get("peak_mem_mb")
                old_cand = old_man.get("memory_candidates")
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
        digest = payload.get("batch_sha256")
        TB._set_rng(payload["rng"])
        say(f"resumed from {resume_path} at step {step}")

    git = TB.git_info()
    data_info = TB.data_hashes(data_dir)
    config = {"model": mcfg.to_dict(), "train": tcfg.to_dict(), "rule": rule, "rule_config": rule_config}
    if not guard["study"]:
        config["label"] = guard["label"]
        write_log_headers(out, guard["label"])
    TB._atomic_write_text(out / "config.json", json.dumps(config, sort_keys=True, indent=2) + "\n")
    manifest: dict[str, Any] = {
        "run": out.resolve().name, "created_utc": created, "updated_utc": TB._utc_now(), "status": "running",
        "command": list(argv) if argv is not None else list(sys.argv), "git": git, "config": config,
        "rule": rule, "rule_config": rule_config, "label": guard["label"], "study": guard["study"],
        "freeze_sha256": guard["freeze_sha256"],
        "data": data_info, "seeds": seeds,
        "env": {"python": platform.python_version(), "torch": torch.__version__, "numpy": np.__version__,
                "device": str(dev), "cuda_device_name": torch.cuda.get_device_name(dev) if dev.type == "cuda" else None,
                "amp": "fp16" if amp_on else "none",
                # PREREG.md Amendment 4: the memory read mode this process uses (pre-search and its fp16 GEMM mode)
                "memory_read": presearch_read_mode(mcfg, dev)},
        "resumed_from": str(resume_path) if resume_path is not None else None,
        "steps": int(tcfg.steps), "final": None, "batch_sha256": digest, "peak_mem_mb": None,
        "streams": TB._stream_summary(batcher), "memory_bank_entries": len(bank) if bank is not None else 0,
        "params": model.num_parameters(), "micro_batches": micro_batches,
    }
    cand_log: dict[str, dict[str, int]] = {}
    if rule == "pc":
        # PREREG.md Amendment 5: arm B's training-time reads reuse memory candidates; the drift monitor's
        # counts per log step (monitoring only), kept over resumed segments up to the resume step
        if payload is not None:
            if isinstance(old_cand, dict) and isinstance(old_cand.get("log_steps"), dict):
                cand_log = {k: v for k, v in old_cand["log_steps"].items() if k.isdigit() and int(k) <= step}
            # the log records up to the resume step (the later ones were set aside above): a segment killed
            # before its final manifest write (power loss, OOM kill) left its log steps only in train.jsonl
            cand_log.update(candidate_log_steps(out / "logs" / "train.jsonl", step))
        manifest["memory_candidates"] = memory_candidates_record(model, dev, cand_log)
    TB.write_manifest(out, manifest)

    ctx = StepContext(model=model, bank=bank, device=dev, amp_on=amp_on, scaler=scaler, tcfg=tcfg,
                      rule_config=rule_config, step=step)
    ckpt_dir = out / "ckpt"
    last_saved = step if payload is not None else -1

    def save(at: int) -> Path:
        path = ckpt_dir / f"step-{at:07d}.pt"
        model.save_checkpoint(
            str(path), train_config=tcfg.to_dict(), step=int(at), optimizer=opt.state_dict(),
            scheduler=sched.state_dict(), scaler=scaler.state_dict() if scaler is not None else None,
            rng=TB._get_rng(), loaders=batcher.state_dict(),
            carry_state={k: v.state_dict() for k, v in carry.items()} if carry else None,
            git=git, data=data_info, created_utc=TB._utc_now(), rule=rule, rule_config=rule_config,
            batch_sha256=digest)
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
    phase = "boundary"   # "boundary" | "step" (roll back loaders/RNG/digest) | "commit" (no consistent state)
    snap: tuple[dict[str, Any], dict[str, Any], str | None] | None = None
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
            snap = (batcher.state_dict(), TB._get_rng(), digest)
            phase = "step"
            cpu_batch = batcher.next_batch()
            digest = batch_digest(digest, cpu_batch)
            batch = batch_to_device(cpu_batch, dev)
            log_now = (step + 1) % tcfg.log_every == 0 or step + 1 == tcfg.steps
            lr = float(opt.param_groups[0]["lr"])
            ctx.step = step
            opt.zero_grad(set_to_none=True)
            res = step_fn(ctx, batch, carry if tcfg.carry_state else None, log_now)
            loss = res.loss
            if not bool(torch.isfinite(torch.as_tensor(loss).detach())):
                raise FloatingPointError(f"non-finite loss {float(loss)} at step {step + 1}")
            if scaler is not None:
                scaler.unscale_(opt)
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
            for stream, (cnt, n) in TB._moment_counts(batch, res.moments).items():
                acc = mom_acc.setdefault(stream, [0, 0])
                acc[0] = acc[0] + cnt
                acc[1] += n
            if log_now:
                last_loss = float(loss)
                last_losses = {k: float(v) for k, v in res.losses.items()}
                now = time.perf_counter()
                dt = max(now - t_last, 1e-9)
                rec = {"step": step, "lr": lr, "loss": last_loss, "losses": last_losses,
                       "diagnostics": res.diagnostics, "grad_norm": float(gn), "rule": rule,
                       "bytes_per_s": text_bytes_step * steps_since / dt, "steps_per_s": steps_since / dt,
                       "elapsed_s": now - t0, "amp_scale": float(scaler.get_scale()) if scaler is not None else None}
                if res.extra:
                    rec[rule] = res.extra
                    mc = res.extra.get("memory_candidates") if isinstance(res.extra, dict) else None
                    if rule == "pc" and isinstance(mc, dict):
                        cand_log[str(step)] = {k: int(mc.get(k, 0)) for k in ("reads", "positions", "outside",
                                                                               "ids_differ")}
                log_f.write(json.dumps(TB._jsonable(rec), sort_keys=True) + "\n")
                for stream, (cnt, n) in sorted(mom_acc.items()):
                    mom_f.write(json.dumps({"step": step, "stream": stream, "counts": cnt.tolist(), "steps": n},
                                           sort_keys=True) + "\n")
                log_f.flush(), mom_f.flush()
                mom_acc.clear()
                t_last, steps_since = now, 0
                bpb = res.diagnostics.get("text/bpb")
                say(f"step {step}/{tcfg.steps} [{rule}] loss {last_loss:.4f}"
                    + (f" bpb {bpb:.3f}" if bpb is not None else "")
                    + f" lr {lr:.2e} gnorm {float(gn):.3f} {rec['steps_per_s']:.2f} step/s")
            if tcfg.val_every and step % tcfg.val_every == 0:
                val = TB.validation_bpb(model, data_dir, tcfg.text_seq_patches, tcfg.val_bytes, bank, dev, amp_on)
                if val is not None:
                    log_f.write(json.dumps(TB._jsonable({"step": step, **val}), sort_keys=True) + "\n")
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
            TB._set_rng(snap[1])
            digest = snap[2]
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
    peak = float(torch.cuda.max_memory_allocated(dev)) / 2 ** 20 if dev.type == "cuda" else None
    if peak is not None and isinstance(old_peak, (int, float)):
        peak = max(peak, float(old_peak))   # peak over the whole run, every resumed segment (PREREG.md 3.3)
    manifest.update({"status": status, "updated_utc": TB._utc_now(), "batch_sha256": digest,
                     "peak_mem_mb": peak, "final": {"step": step, "loss": last_loss, "wall_s": wall}})
    if rule == "pc":
        manifest["memory_candidates"] = memory_candidates_record(model, dev, cand_log)
    if crash is not None:
        manifest["error"] = f"{type(crash).__name__}: {crash}"
        manifest["emergency_ckpt"] = emergency
    TB.write_manifest(out, manifest)
    say(f"{status} at step {step}; checkpoint {ckpt if consistent else 'not written'}")
    if crash is not None:
        raise crash
    return {"step": step, "loss": last_loss, "losses": last_losses, "wall_s": wall, "ckpt": str(ckpt),
            "status": status, "out": str(out), "label": guard["label"]}


def candidate_log_steps(path: Path, step: int) -> dict[str, dict[str, int]]:
    """The drift monitor's counts per log step (PREREG.md Amendment 5) in the training log ``path``
    (``logs/train.jsonl``): {str(step): {"reads", "positions", "outside", "ids_differ"}} of the records with
    "step" <= ``step`` that carry ``pc.memory_candidates`` (the last record of a step wins). Lines that are not
    such records (headers, validation records, a torn last line) are skipped."""
    out: dict[str, dict[str, int]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        st, pc = rec.get("step"), rec.get("pc")
        mc = pc.get("memory_candidates") if isinstance(pc, dict) else None
        if isinstance(st, int) and not isinstance(st, bool) and 0 < st <= step and isinstance(mc, dict):
            out[str(st)] = {k: int(mc.get(k, 0)) for k in ("reads", "positions", "outside", "ids_differ")}
    return out


def memory_candidates_record(model: Any, device: Any, log_steps: Mapping[str, Mapping[str, int]]) -> dict[str, Any]:
    """The manifest record of arm B's memory candidates (PREREG.md Amendment 5): the candidate count M and
    how the candidates are selected on ``device``, and the drift monitor's counts per log step
    (``log_steps``: step -> {"reads", "positions", "outside", "ids_differ"}) with their totals and
    fractions (position-reads). Monitoring only: nothing here changes training."""
    reader = model.core.reader
    pos = sum(int(v.get("positions", 0)) for v in log_steps.values())
    outside = sum(int(v.get("outside", 0)) for v in log_steps.values())
    differ = sum(int(v.get("ids_differ", 0)) for v in log_steps.values())
    worst = max((int(v.get("outside", 0)) / int(v["positions"]) for v in log_steps.values()
                 if int(v.get("positions", 0))), default=0.0)
    return {"amendment": 5, "monitoring_only": True, "m": int(reader.candidate_m()),
            "selection": "fp16 pre-search top M" if reader.uses_presearch(device) else "exact float32 top M",
            "monitored_log_steps": len(log_steps), "reads": sum(int(v.get("reads", 0)) for v in log_steps.values()),
            "positions": pos, "outside": outside, "ids_differ": differ,
            "fraction_outside": outside / pos if pos else 0.0, "fraction_ids_differ": differ / pos if pos else 0.0,
            "max_log_step_fraction_outside": worst,
            "log_steps": {k: dict(v) for k, v in sorted(log_steps.items(), key=lambda kv: int(kv[0]))}}


# ===== dev labels in the run directory (added by the S1.2 harness)

#: Log files that start with a header record in dev runs.
LOG_HEADER_FILES = ("train.jsonl", "moments.jsonl")


def write_log_headers(run_dir: str | Path, label: str = DEV_LABEL) -> None:
    """Make ``{"header": true, "label": label}`` the first record of
    ``logs/train.jsonl`` and ``logs/moments.jsonl`` of ``run_dir`` (dev
    runs only: their numbers are "dev/smoke, not study"). The record has no
    "step", so log readers and the resume roll-back keep and skip it.
    Idempotent."""
    logs = Path(run_dir) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    rec = json.dumps({"header": True, "label": label}, sort_keys=True) + "\n"
    for name in LOG_HEADER_FILES:
        path = logs / name
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        first = text.split("\n", 1)[0]
        try:
            has = bool(first) and json.loads(first).get("label") == label
        except (json.JSONDecodeError, AttributeError):
            has = False
        if not has:
            TB._atomic_write_text(path, rec + text)


# ===== CLI helpers (added by PC)

def add_common_cli_args(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the ``train_bp`` flags (--config, --data, --out, --steps, --device,
    --seed, --resume, --branch, --amp, --log-every, --ckpt-every) plus
    --study to ``p``."""
    p.add_argument("--config", default=None,
                   help="preset (tiny|smoke; s1 needs --study) or JSON/YAML file {preset, model, train, rule, "
                        "rule_config}; optional with --resume (the checkpoint's configs are used)")
    p.add_argument("--data", required=True, help="prepared data directory (python -m ucm.data.prepare)")
    p.add_argument("--out", required=True, help="run directory (dev runs: runs/dev-*)")
    p.add_argument("--steps", type=int, default=None, help="optimizer steps (overrides the config)")
    p.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    p.add_argument("--seed", type=int, default=None, help="run seed (dev seeds >= 900; overrides the config)")
    p.add_argument("--resume", nargs="?", const="", default=None, metavar="PATH",
                   help="resume from PATH, or from <out>/ckpt/last.pt without a value")
    p.add_argument("--branch", default=None, metavar="NAME",
                   help="with --resume from an older checkpoint: continue in <out>/branches/NAME")
    p.add_argument("--amp", action="store_true", help="fp16 autocast (CUDA only)")
    p.add_argument("--log-every", type=int, default=None)
    p.add_argument("--ckpt-every", type=int, default=None)
    p.add_argument("--study", action="store_true",
                   help="study run (PREREG.md): allows the s1 config and study seeds; needs FREEZE.md and a "
                        "clean git tree")
    return p


def resolve_cli_configs(args: argparse.Namespace, rule: str) -> tuple["ModelConfig", TB.TrainConfig, dict, Path | None]:
    """Configs of a CLI call: ``(mcfg, tcfg, rule_config_from_file_or_ckpt, resume_path)``.

    With --resume the model, train and rule configs come from the checkpoint
    (``--seed`` is ignored with a note); otherwise from ``--config``. Then
    --steps, --log-every, --ckpt-every and --amp are applied. Raises
    ValueError on a usage error (the caller prints it and exits with 2).
    The rule's own flags are applied by the caller.
    """
    from ..model.config import ModelConfig

    out = Path(args.out)
    resume_path = TB._resolve_resume(args.resume, out)
    if resume_path is not None:
        if not resume_path.exists():
            raise ValueError(f"no checkpoint to resume at {resume_path}")
        payload = TB._load_payload(resume_path)
        ck_rule = payload.get("rule", "bp")
        if ck_rule != rule:
            raise ValueError(f"{resume_path} was written by rule {ck_rule!r}; this trainer is {rule!r}")
        if args.config is not None:
            print("note: --resume uses the model, train and rule config stored in the checkpoint")
        mcfg = ModelConfig.from_dict(payload["model_config"])
        tcfg = TB.TrainConfig.from_dict(dict(payload["train_config"]))
        rule_cfg = dict(payload.get("rule_config") or {})
        if args.seed is not None and args.seed != tcfg.seed:
            print("note: --seed is ignored on resume (the checkpoint's seed and RNG states are used)")
        TB.resume_run_dir(out, int(payload["step"]), args.branch)
        del payload
    else:
        if args.config is None:
            raise ValueError("--config is required unless --resume is given")
        if args.branch is not None:
            raise ValueError("--branch applies with --resume only")
        mcfg, tcfg, rule_cfg = load_rule_run_config(args.config, args.seed, rule)
    if args.steps is not None:
        tcfg.steps = int(args.steps)
    if args.log_every is not None:
        tcfg.log_every = int(args.log_every)
    if args.ckpt_every is not None:
        tcfg.ckpt_every = int(args.ckpt_every)
    if args.amp:
        tcfg.amp = "fp16"
    tcfg.validate()
    return mcfg, tcfg, rule_cfg, resume_path


def finite_or_none(x: float) -> float | None:
    """``x`` when finite, else None (for JSON records)."""
    return x if math.isfinite(x) else None
