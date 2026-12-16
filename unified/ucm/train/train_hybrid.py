"""Hybrid trainer, arm D of the S1 learning-rule study (owner: S1.2 arm D and harness).

Usage::

    python -m ucm.train.train_hybrid --config smoke --data /path/to/ucm_data --out runs/dev-hybrid-smoke \\
        [--steps 300] [--device cpu|cuda] [--seed 900] [--resume [PATH]] [--amp] \\
        [--log-every 10] [--ckpt-every 100] [--eta-init 0.05] [--lambda-init 0.95] [--study]

Arm D (``experiments/s1/PREREG.md`` section 2) is backpropagation for the
slow weights, exactly as arm A, plus the online Hebbian plastic layer:

* The training loop is ``train_bp.train`` itself. This module does not copy
  it: ``run_backprop`` configures the model, wraps the call and annotates
  the run directory afterwards. Data, split guard, optimizer (AdamW over
  ``parameter_groups``), warm-up + cosine schedule, global-norm clip,
  GradScaler under fp16, checkpoints, exact resume, branches, Ctrl-C and
  crash handling are therefore those of arm A by construction.
* ``hybrid_model_config`` sets the plastic-layer fields of the registered
  arm: ``plastic = True``, ``plastic_eta`` 0.05 and ``plastic_lambda`` 0.95
  at init, ``plastic_learnable = True`` (eta via softplus, lambda via
  sigmoid; 2 scalar parameters per level, in the no-decay AdamW group) and
  ``plastic_grad_through_F = True``, so eta and lambda are learned by
  backprop through the F recurrence inside each truncated-BPTT chunk.
* F lives in ``CoreState``: it is carried across chunks, detached at the
  truncated-BPTT boundary and reset with the row (``train_bp`` does this for
  every arm). At evaluation the plastic layer keeps learning online in every
  stream and session (``SessionState``, ``read_text``, ``text_nll``,
  ``rollout_physics``), because those paths run the same plastic update.
  ``moment_gain`` stays 0, as in every arm.

Observation added around ``train_bp.train`` (it never changes a batch or an
update):

* Batch digest (gate G3): ``TB.build_batcher`` is wrapped for the duration
  of the call so that every drawn batch updates a running sha256
  (``local_rules.batch_digest``, the same digest arms B and C record). The
  digest rides in the loader state of every checkpoint (key
  ``"batch_sha256"`` of ``checkpoint["loaders"]``), so it survives resume
  and the interrupt roll-back of ``train_bp``. Checkpoints of this trainer
  are resumed with this trainer (``train_bp`` itself would refuse the extra
  loader key).
* HARD RULE (PREREG.md section 9, ``local_rules.check_hard_rule``): without
  ``study`` the ``s1`` config, study seeds and seeds below 900 are refused
  before anything is written. Every printed line of a dev run starts with
  "[dev/smoke, not study]".
* Run directory: the ``train_bp`` layout, plus ``rule.json`` (written
  before training: {"rule", "rule_config", "label", "study",
  "freeze_sha256"}), and afterwards ``config.json`` and ``manifest.json``
  gain "rule", "rule_config", "label", "study", "freeze_sha256",
  "batch_sha256", "peak_mem_mb" (CUDA only) and "plastic_rates" (the
  current eta and lambda per level, from ``last.pt``); config.json gets
  "rule", "rule_config" and, in a dev run, "label". In a dev run
  ``logs/train.jsonl`` and ``logs/moments.jsonl`` start with the header
  record ``{"header": true, "label": "dev/smoke, not study"}``.

``run_backprop(rule="bp", ...)`` is the same wrapper without the plastic
configuration; the S1 harness (``ucm.experiments_s1``) runs arm A through it
so that A also records the batch digest. ``bp_step`` is the backprop update
as a ``local_rules`` step function (used by the harness for the adaptation
steps of arms A and D, section 3.4 of PREREG.md).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

from . import local_rules as LR
from . import train_bp as TB
from .train_bp import TrainConfig

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    from ..model.config import ModelConfig
    from ..model.model import UnifiedModel

#: Rule name of arm D in manifests, configs and the harness.
RULE = "hybrid"

#: Rules this wrapper runs (arm A "bp" without plastic changes, arm D "hybrid").
BP_FAMILY = ("bp", "hybrid")

#: Key of the running batch digest inside the loader state of a checkpoint.
DIGEST_KEY = "batch_sha256"

#: Side file of the rule, written before training starts.
RULE_FILE = "rule.json"

DEV_LABEL = LR.DEV_LABEL


@dataclass
class HybridConfig:
    """Plastic-layer settings of arm D (PREREG.md section 2).

    eta_init: fast-weight learning rate at init (dimensionless, > 0).
    lambda_init: per-step retention of F at init, in (0, 1).
    learnable: eta and lambda are parameters (softplus / sigmoid).
    grad_through_F: backprop through the F recurrence (needed for eta and
        lambda to receive gradient).
    """

    eta_init: float = 0.05
    lambda_init: float = 0.95
    learnable: bool = True
    grad_through_F: bool = True

    @classmethod
    def from_dict(cls, d: Mapping[str, Any] | None) -> "HybridConfig":
        """Inverse of ``to_dict``; unknown keys raise ValueError."""
        d = dict(d or {})
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(d) - names)
        if unknown:
            raise ValueError(f"unknown HybridConfig field(s): {unknown}; expected {sorted(names)}")
        return cls(**d).validate()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dict."""
        return {"eta_init": float(self.eta_init), "lambda_init": float(self.lambda_init),
                "learnable": bool(self.learnable), "grad_through_F": bool(self.grad_through_F)}

    def validate(self) -> "HybridConfig":
        """Check ranges and return ``self``."""
        if not (math.isfinite(float(self.eta_init)) and float(self.eta_init) > 0.0):
            raise ValueError("invalid HybridConfig: eta_init must be > 0 (the plastic layer is on in arm D)")
        if not 0.0 < float(self.lambda_init) < 1.0:
            raise ValueError("invalid HybridConfig: lambda_init must be in (0, 1)")
        if bool(self.learnable) and not bool(self.grad_through_F):
            raise ValueError("invalid HybridConfig: learnable eta/lambda need grad_through_F (else they get no "
                             "gradient); the fixed-rate variant (PREREG.md K3) sets learnable False")
        return self

    def registered(self) -> bool:
        """True for the registered arm D settings (0.05 / 0.95, learnable, gradient through F)."""
        return self.to_dict() == HybridConfig().to_dict()


def hybrid_model_config(mcfg: "ModelConfig", hcfg: HybridConfig | None = None) -> "ModelConfig":
    """Copy of ``mcfg`` with the plastic-layer fields of arm D; every other
    field (the shared architecture) is unchanged."""
    from ..model.config import ModelConfig

    h = (hcfg or HybridConfig()).validate()
    d = mcfg.to_dict()
    d.update(plastic=True, plastic_eta=float(h.eta_init), plastic_lambda=float(h.lambda_init),
             plastic_learnable=bool(h.learnable), plastic_grad_through_F=bool(h.grad_through_F))
    return ModelConfig.from_dict(d)


def plastic_rates(model: "UnifiedModel") -> dict[str, dict[str, float]]:
    """Current eta and lambda of every level's plastic layer: {"l<l>": {"eta", "lambda"}}."""
    out: dict[str, dict[str, float]] = {}
    for l, level in enumerate(model.core.levels):
        pl = getattr(level, "plastic", None)
        if pl is not None:
            out[f"l{l}"] = {"eta": float(pl.eta.detach()), "lambda": float(pl.lam.detach())}
    return out


# --------------------------------------------------------------------------- observation helpers

class DigestBatcher:
    """Wraps a ``MixedBatcher``: every ``next_batch`` updates the running
    batch digest; ``state_dict`` / ``load_state_dict`` carry the digest
    under ``DIGEST_KEY`` so it is checkpointed and rolled back with the
    loaders. Every other attribute is the wrapped batcher's."""

    def __init__(self, inner: Any):
        self._inner = inner
        self.digest: str | None = None

    def next_batch(self) -> dict[str, Any]:
        batch = self._inner.next_batch()
        self.digest = LR.batch_digest(self.digest, batch)
        return batch

    def state_dict(self) -> dict[str, Any]:
        out = dict(self._inner.state_dict())
        out[DIGEST_KEY] = self.digest
        return out

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        st = dict(state)
        self.digest = st.pop(DIGEST_KEY, None)
        self._inner.load_state_dict(st)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@contextlib.contextmanager
def observe_batches() -> Iterator[dict[str, Any]]:
    """While active, ``train_bp.build_batcher`` returns a ``DigestBatcher``.
    Yields a dict whose "batcher" entry is the wrapper of the last batcher built."""
    holder: dict[str, Any] = {"batcher": None}
    original = TB.build_batcher

    def build(*args: Any, **kwargs: Any) -> DigestBatcher:
        holder["batcher"] = DigestBatcher(original(*args, **kwargs))
        return holder["batcher"]

    TB.build_batcher = build
    try:
        yield holder
    finally:
        TB.build_batcher = original


class PrefixWriter(io.TextIOBase):
    """Text stream that starts every line written to ``target`` with ``prefix``."""

    def __init__(self, target: Any, prefix: str):
        self.target, self.prefix, self._bol = target, prefix, True

    def write(self, s: str) -> int:
        out = []
        for part in s.splitlines(keepends=True):
            if self._bol and part.strip("\n"):
                out.append(self.prefix)
            out.append(part)
            self._bol = part.endswith("\n")
        self.target.write("".join(out))
        return len(s)

    def flush(self) -> None:
        self.target.flush()


def label_output(study: bool) -> contextlib.AbstractContextManager:
    """Redirect stdout so that every printed line of a dev run starts with the dev label."""
    if study:
        return contextlib.nullcontext()
    return contextlib.redirect_stdout(PrefixWriter(sys.stdout, f"[{DEV_LABEL}] "))


def _read_json(path: Path) -> dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return d if isinstance(d, dict) else {}


def _annotate(out: Path, rule: str, rule_config: Mapping[str, Any], guard: Mapping[str, Any],
              digest: str | None, peak_mb: float | None) -> None:
    """Add the rule fields to ``config.json`` and ``manifest.json`` of ``out``."""
    if not (out / "manifest.json").exists():
        return
    rates: dict[str, Any] | None = None
    last = out / "ckpt" / "last.pt"
    if last.exists():
        try:
            from ..model.model import UnifiedModel
            rates = plastic_rates(UnifiedModel.load_checkpoint(str(last))[0])
        except (OSError, RuntimeError, ValueError, KeyError):
            rates = None
    cfg = _read_json(out / "config.json")
    if cfg:
        cfg.update(rule=rule, rule_config=dict(rule_config))
        if not guard["study"]:
            cfg["label"] = guard["label"]
        TB._atomic_write_text(out / "config.json", json.dumps(cfg, sort_keys=True, indent=2) + "\n")
    man = _read_json(out / "manifest.json")
    old_peak = man.get("peak_mem_mb")
    if peak_mb is not None and isinstance(old_peak, (int, float)) and man.get("resumed_from"):
        peak_mb = max(float(old_peak), float(peak_mb))
    man.update(rule=rule, rule_config=dict(rule_config), label=guard["label"], study=guard["study"],
               freeze_sha256=guard["freeze_sha256"], batch_sha256=digest, peak_mem_mb=peak_mb,
               plastic_rates=rates)
    if cfg:
        man["config"] = cfg
    TB.write_manifest(out, man)


# --------------------------------------------------------------------------- training

def _run_dir_of(out_dir: Path, resume: str | None, branch: str | None) -> Path:
    """Directory ``train_bp.train`` will write to (``<out>/branches/<branch>`` on a branch)."""
    if resume is not None and branch is not None:
        return out_dir / "branches" / branch
    return out_dir


def run_backprop(rule: str, rule_config: Mapping[str, Any], mcfg: "ModelConfig", tcfg: TrainConfig,
                 data_dir: str | Path, out_dir: str | Path, device: str = "cpu", resume: str | None = None,
                 argv: Sequence[str] | None = None, stop_after: int | None = None, verbose: bool = True,
                 branch: str | None = None, study: bool = False,
                 freeze_path: str | Path | None = None, micro_batches: int = 1) -> dict[str, Any]:
    """``train_bp.train`` with the HARD RULE guard, the batch digest, the dev
    label and the rule annotations (module docstring). ``rule`` is "bp"
    (arm A) or "hybrid" (arm D); ``mcfg`` is used as given. Returns the
    ``train_bp.train`` summary plus "rule", "label", "batch_sha256" and
    "peak_mem_mb". Exceptions of the trainer are re-raised after the run
    directory is annotated."""
    import torch

    if rule not in BP_FAMILY:
        raise ValueError(f"run_backprop runs {BP_FAMILY}, not {rule!r}")
    mcfg.validate()
    tcfg.validate()
    guard = LR.check_hard_rule(mcfg, tcfg, study=study, freeze_path=freeze_path)
    out = Path(out_dir)
    resume_path = TB._resolve_resume(resume, out)
    if resume_path is not None and resume_path.exists():
        side = _read_json(out / RULE_FILE)
        if side and side.get("rule") != rule:
            raise ValueError(f"resume: {out} was trained with rule {side.get('rule')!r}; this run is {rule!r}")
        if TB._load_payload(resume_path).get("rule") not in (None, "bp"):
            raise ValueError(f"resume: {resume_path} was written by a local-rule trainer")
    run_dir = _run_dir_of(out, resume, branch)
    dev = torch.device(device)
    side = {"rule": rule, "rule_config": dict(rule_config), **guard}
    summary: dict[str, Any] | None = None
    with observe_batches() as obs, label_output(guard["study"]):
        if dev.type == "cuda" and torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats(dev)
        # the side file goes in before train_bp writes anything else there
        run_dir.mkdir(parents=True, exist_ok=True)
        TB._atomic_write_text(run_dir / RULE_FILE, json.dumps(side, sort_keys=True, indent=2) + "\n")
        if not guard["study"]:
            LR.write_log_headers(run_dir, guard["label"])     # dev numbers: first log record is the label
        try:
            summary = TB.train(mcfg, tcfg, data_dir, out, device=device, resume=resume, argv=argv,
                               stop_after=stop_after, verbose=verbose, branch=branch, micro_batches=micro_batches)
        finally:
            batcher = obs.get("batcher")
            digest = batcher.digest if batcher is not None else None
            peak = (float(torch.cuda.max_memory_allocated(dev)) / 2 ** 20
                    if dev.type == "cuda" and torch.cuda.is_available() else None)
            written = Path(summary["out"]) if summary is not None else run_dir
            _annotate(written, rule, rule_config, guard, digest, peak)
    summary.update(rule=rule, label=guard["label"], batch_sha256=digest, peak_mem_mb=peak)
    return summary


def _rule_config_on_resume(out_dir: Path, resume: str | None) -> dict[str, Any] | None:
    """Rule config of the run being resumed (``rule.json``), or None."""
    if resume is None:
        return None
    side = _read_json(Path(out_dir) / RULE_FILE)
    return dict(side["rule_config"]) if side.get("rule_config") is not None else None


def train(mcfg: "ModelConfig", tcfg: TrainConfig, data_dir: str | Path, out_dir: str | Path,
          hcfg: HybridConfig | Mapping[str, Any] | None = None, device: str = "cpu", resume: str | None = None,
          argv: Sequence[str] | None = None, stop_after: int | None = None, verbose: bool = True,
          branch: str | None = None, study: bool = False, freeze_path: str | Path | None = None,
          micro_batches: int = 1) -> dict[str, Any]:
    """Train arm D: ``hybrid_model_config(mcfg, hcfg)`` and ``run_backprop``
    with rule "hybrid". ``hcfg`` defaults to the resumed run's rule config,
    else to the registered ``HybridConfig()``. Same contract as
    ``train_bp.train``; the summary adds "rule", "label", "batch_sha256",
    "peak_mem_mb" and "plastic_rates"."""
    if hcfg is None:
        hcfg = _rule_config_on_resume(Path(out_dir), resume)
    h = hcfg if isinstance(hcfg, HybridConfig) else HybridConfig.from_dict(hcfg)
    h.validate()
    m = hybrid_model_config(mcfg, h)
    if verbose and not h.registered():
        print(("" if study else f"[{DEV_LABEL}] ")
              + f"note: hybrid settings differ from the registered arm D (PREREG.md section 2): {h.to_dict()}")
    summary = run_backprop(RULE, h.to_dict(), m, tcfg, data_dir, out_dir, device=device, resume=resume, argv=argv,
                           stop_after=stop_after, verbose=verbose, branch=branch, study=study,
                           freeze_path=freeze_path, micro_batches=micro_batches)
    summary["plastic_rates"] = _read_json(Path(summary["out"]) / "manifest.json").get("plastic_rates")
    return summary


# --------------------------------------------------------------------------- step function (harness)

def bp_step(ctx: "LR.StepContext", batch: dict[str, Any], carry: dict[str, Any] | None,
            with_diagnostics: bool) -> "LR.StepResult":
    """The backprop update of arms A and D as a ``local_rules`` step
    function: ``model(batch)`` under fp16 autocast when ``ctx.amp_on``,
    backward of ``out.loss`` (through ``ctx.scaler`` when there is one).
    Leaves the gradient in ``param.grad``; the caller clips and steps.
    A non-finite loss is returned without a backward pass."""
    import torch

    with TB._autocast(ctx.device, ctx.amp_on):
        res = ctx.model(batch, state=carry, memory=ctx.bank, with_diagnostics=with_diagnostics)
    loss = res.loss
    if bool(torch.isfinite(loss.detach())):
        if ctx.scaler is not None:
            ctx.scaler.scale(loss).backward()
        else:
            loss.backward()
    return LR.StepResult(loss=loss.detach(), losses={k: float(v.detach()) for k, v in res.losses.items()},
                         diagnostics=dict(res.diagnostics), state=res.state, moments=res.moments)


# --------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    """Argument parser: the ``train_bp`` options and --study
    (``local_rules.add_common_cli_args``) plus --eta-init and --lambda-init."""
    p = argparse.ArgumentParser(prog="python -m ucm.train.train_hybrid",
                                description="Train the unified model with backprop plus the online plastic "
                                            "layer (S1 arm D).")
    LR.add_common_cli_args(p)
    p.add_argument("--eta-init", type=float, default=None, help="plastic eta at init (registered 0.05)")
    p.add_argument("--lambda-init", type=float, default=None, help="plastic lambda at init (registered 0.95)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 0 on completion, 130 when interrupted and 2
    on a usage error (a HARD RULE refusal included)."""
    from ..model.config import ModelConfig

    args = build_parser().parse_args(argv)
    out = Path(args.out)
    try:
        resume_path = TB._resolve_resume(args.resume, out)
        if resume_path is not None:
            if not resume_path.exists():
                raise ValueError(f"no checkpoint to resume at {resume_path}")
            payload = TB._load_payload(resume_path)
            side = _read_json(out / RULE_FILE)
            if side.get("rule") != RULE:
                raise ValueError(f"{out} holds no hybrid run ({RULE_FILE} rule: {side.get('rule')!r})")
            if args.config is not None:
                print("note: --resume uses the model, train and rule config stored with the run")
            mcfg = ModelConfig.from_dict(payload["model_config"])
            tcfg = TrainConfig.from_dict(dict(payload["train_config"]))
            hcfg = HybridConfig.from_dict(side.get("rule_config"))
            if args.eta_init is not None or args.lambda_init is not None:
                print("note: --eta-init and --lambda-init are ignored on resume")
            TB.resume_run_dir(out, int(payload["step"]), args.branch)
            del payload
        else:
            if args.config is None:
                raise ValueError("--config is required unless --resume is given")
            if args.branch is not None:
                raise ValueError("--branch applies with --resume only")
            mcfg, tcfg, rule_cfg = LR.load_rule_run_config(args.config, args.seed, RULE)
            hcfg = HybridConfig.from_dict(rule_cfg)
            if args.eta_init is not None:
                hcfg.eta_init = float(args.eta_init)
            if args.lambda_init is not None:
                hcfg.lambda_init = float(args.lambda_init)
            hcfg.validate()
            if args.seed is None and not args.study and tcfg.seed < LR.DEV_SEED_MIN:
                print(f"[{DEV_LABEL}] note: config seed {tcfg.seed} is not a dev seed; using {LR.DEV_SEED_MIN}")
                tcfg.seed = LR.DEV_SEED_MIN
        if args.steps is not None:
            tcfg.steps = int(args.steps)
        if args.log_every is not None:
            tcfg.log_every = int(args.log_every)
        if args.ckpt_every is not None:
            tcfg.ckpt_every = int(args.ckpt_every)
        if args.amp:
            tcfg.amp = "fp16"
        tcfg.validate()
        LR.check_hard_rule(hybrid_model_config(mcfg, hcfg), tcfg, study=args.study)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    cmd = ["python", "-m", "ucm.train.train_hybrid", *(list(argv) if argv is not None else sys.argv[1:])]
    summary = train(mcfg, tcfg, args.data, out, hcfg=hcfg, device=args.device,
                    resume=str(resume_path) if resume_path is not None else None, argv=cmd,
                    branch=args.branch, study=args.study)
    return 0 if summary["status"] == "completed" else 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
