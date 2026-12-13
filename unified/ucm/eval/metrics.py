"""Metric functions for Stage 1.1 (owner: REASON).

Functions here are pure: they take predictions / results already produced
by the model or the reasoner and return plain dicts of floats and ints
(JSON-serialisable after ``jsonable``, which writes NaN as null). Model
calls live in ``ucm.eval.run``.

Units: bits per byte (bits); rollout errors are root-mean-square errors in m
(positions) and m/s (velocities) over existing balls; accuracies and rates
are fractions in [0, 1]; times in s; throughput in bytes/s or steps/s;
MACs are multiply-accumulates (1 MAC = 2 FLOPs).
"""

from __future__ import annotations

import math
import unicodedata
import warnings
from typing import Any, Mapping, Sequence

import numpy as np

#: Default rollout horizons in simulator steps (20 added to the S1.1 list
#: because the Stage 1.1 brief reports horizons 1 / 5 / 20).
DEFAULT_HORIZONS = (1, 5, 10, 20, 25, 50)

NAN = float("nan")

#: Groups of ``qa_scores(...)["by_marked"]``.
MARKED_GROUPS = ("marked_heldout", "marked_adaptation", "unmarked")


# --------------------------------------------------------------------------- helpers

def _rate(num: float, den: float) -> float:
    """num / den, NaN for an empty denominator."""
    return float(num) / float(den) if den else NAN


def jsonable(obj: Any) -> Any:
    """Recursively convert ``obj`` to JSON-ready Python values: NaN and
    infinities become None (JSON null), numpy scalars and arrays become
    Python numbers and lists, tuples become lists, dict keys become str."""
    if isinstance(obj, Mapping):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [jsonable(v) for v in obj.tolist()]
    if isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if hasattr(obj, "item") and callable(obj.item) and getattr(obj, "ndim", 1) == 0:  # 0-d torch tensor
        return jsonable(obj.item())
    return obj


# --------------------------------------------------------------------------- text

def bits_per_byte(nll_nats: float, n_bytes: int) -> float:
    """Total next-byte negative log-likelihood in nats over ``n_bytes`` bytes
    -> bits per byte, ``nll_nats / (n_bytes * ln 2)``. Returns NaN for 0 bytes."""
    if not n_bytes:
        return NAN
    return float(nll_nats) / (float(n_bytes) * math.log(2.0))


def unigram_bpb(train_bytes: np.ndarray, eval_bytes: np.ndarray, alpha: float = 1.0) -> float:
    """Baseline bits per byte of a byte-unigram model.

    train_bytes, eval_bytes: uint8 ``[n]``. The model is the byte frequency
    of ``train_bytes`` with add-``alpha`` smoothing over the 256 byte values;
    the result is its cross-entropy on ``eval_bytes`` in bits per byte.
    Returns NaN when ``eval_bytes`` is empty.
    """
    ev = np.asarray(eval_bytes, dtype=np.uint8).ravel()
    if ev.size == 0:
        return NAN
    counts = np.bincount(np.asarray(train_bytes, dtype=np.uint8).ravel(), minlength=256).astype(np.float64)
    prob = (counts + float(alpha)) / (counts.sum() + 256.0 * float(alpha))
    return float(-np.log2(prob[ev]).mean())


# --------------------------------------------------------------------------- QA

def normalize_answer(text: str) -> str:
    """Comparison form of an answer: NFC, case-folded, surrounding
    whitespace and a trailing period removed, inner whitespace collapsed."""
    t = unicodedata.normalize("NFC", str(text)).casefold().strip()
    if t.endswith("."):
        t = t[:-1]
    return " ".join(t.split())


def is_correct(predicted: str, gold: Sequence[str]) -> bool:
    """True if ``normalize_answer(predicted)`` equals that of any gold answer
    (gold ``["unknown"]`` is matched by an abstention text "unknown")."""
    p = normalize_answer(predicted)
    return any(p == normalize_answer(g) for g in gold)


def _is_unknown_gold(record: Mapping[str, Any]) -> bool:
    """Gold answer list is exactly ``["unknown"]``."""
    ans = list(record.get("answers") or [])
    return len(ans) == 1 and normalize_answer(ans[0]) == "unknown"


def _subject_ok(pred: Mapping[str, Any]) -> bool:
    """False only when the prediction says its answer came from a subject
    other than the record's (``"subject_ok": False``); missing = True."""
    v = pred.get("subject_ok")
    return True if v is None else bool(v)


def _abstained(pred: Mapping[str, Any]) -> bool:
    """Prediction is an abstention (flag, or text "unknown" without a flag)."""
    if "abstained" in pred:
        return bool(pred["abstained"])
    return normalize_answer(pred.get("text", "")) == "unknown"


def _block(items: Sequence[tuple[bool, bool, bool]]) -> dict[str, Any]:
    """Metrics over (gold_unknown, abstained, correct) triples."""
    n = len(items)
    n_correct = sum(c for _, _, c in items)
    n_abst = sum(a for _, a, _ in items)
    n_unk = sum(u for u, _, _ in items)
    n_ans = n - n_abst
    n_correct_ans = sum(c for _, a, c in items if not a)
    n_abst_unk = sum(1 for u, a, _ in items if u and a)
    p = _rate(n_abst_unk, n_abst)
    r = _rate(n_abst_unk, n_unk)
    if math.isnan(p) or math.isnan(r):
        f1 = NAN
    else:
        f1 = 0.0 if p + r == 0 else 2 * p * r / (p + r)
    return {"n": n, "n_correct": n_correct, "n_answered": n_ans, "n_abstained": n_abst, "n_gold_unknown": n_unk,
            "accuracy": _rate(n_correct, n), "coverage": _rate(n_ans, n),
            "selective_accuracy": _rate(n_correct_ans, n_ans),
            "abstain_precision": p, "abstain_recall": r, "abstain_f1": f1}


def qa_scores(records: Sequence[Mapping[str, Any]], predictions: Sequence[Mapping[str, Any]],
              marked: Mapping[str, str] | None = None,
              answerable: Sequence[bool] | None = None) -> dict[str, Any]:
    """Score QA predictions against eval records.

    records: eval-set rows (``qa_1hop`` / ``qa_2hop`` / ``qa_unknown`` /
      ``adaptation``: keys id, kind, subject, answers, ...).
    predictions: same order; keys "text" (str), "abstained" (bool),
      "confidence" (float), optionally "answers" (list[str]) and
      "subject_ok" (bool: the answer came from the chain of the record's
      own subject; None or missing = not known).
    marked: subject QID -> role ("heldout" / "adaptation") from
      ``eval/marked_articles.tsv`` (subjects whose article is marked in the
      training shards).
    answerable: per record, True when the question is answerable from the
      facts actually available to the evaluated condition: at least one
      complete support path is in that condition's memory (1-hop: some
      (subject, property, o) with o a gold answer id; 2-hop: some bridge x
      with (subject, p1, x) and (x, p2, c) for a gold c). Gold-unknown items
      are never answerable. ``ucm.eval.run.is_answerable`` computes it.
      None = not reported.

    Correctness: a gold-``unknown`` item is correct iff the prediction
    abstained; any other item is correct iff the prediction did not abstain,
    its "text" matches one of the gold answers (``is_correct``) and it was
    not derived from a wrong subject (``"subject_ok"`` is not False). An
    answer whose text matches but whose subject is wrong (a learned parse
    that cleaned up to another entity sharing the object) is coincidental
    and counted in "n_coincidental", never as correct.

    Returns {"n", "accuracy" (correct / n; an abstention on a gold-unknown
    item is correct), "coverage" (answered / n), "selective_accuracy"
    (correct among answered), "abstain_precision" (abstained on gold-unknown
    / abstained), "abstain_recall" (abstained on gold-unknown / gold-unknown),
    "abstain_f1", "n_coincidental", "by_kind": {kind: same metrics},
    "by_marked": {"marked_heldout", "marked_adaptation", "unmarked": same
    metrics}, and when ``answerable`` is given "n_answerable", "answerable":
    metrics on answerable items and "effective_abstain_precision" /
    "effective_abstain_recall", where the items that should be abstained on
    ("should abstain") are gold-unknown OR not answerable under the
    condition, and every other item is "should answer"}.
    Rates with an empty denominator are NaN (JSON: null). Count keys
    (n_correct, n_answered, n_abstained, n_gold_unknown) are added.
    """
    if len(records) != len(predictions):
        raise ValueError("records and predictions must have the same length")
    if answerable is not None and len(answerable) != len(records):
        raise ValueError("answerable must have one entry per record")
    marked = marked or {}
    items: list[tuple[bool, bool, bool]] = []
    n_coinc = 0
    for rec, pred in zip(records, predictions):
        unk = _is_unknown_gold(rec)
        abst = _abstained(pred)
        text_ok = not unk and not abst and is_correct(pred.get("text", ""), rec.get("answers") or [])
        corr = abst if unk else (text_ok and _subject_ok(pred))
        n_coinc += int(text_ok and not _subject_ok(pred))
        items.append((unk, abst, corr))
    out = _block(items)
    out["n_coincidental"] = n_coinc

    kinds: dict[str, list[int]] = {}
    groups: dict[str, list[int]] = {g: [] for g in MARKED_GROUPS}
    for i, rec in enumerate(records):
        kinds.setdefault(str(rec.get("kind", "")), []).append(i)
        role = marked.get(rec.get("subject") or "")
        groups["marked_" + role if role in ("heldout", "adaptation") else "unmarked"].append(i)
    out["by_kind"] = {k: _block([items[i] for i in idx]) for k, idx in sorted(kinds.items())}
    out["by_marked"] = {g: _block([items[i] for i in groups[g]]) for g in MARKED_GROUPS}

    if answerable is not None:
        ans = [bool(a) for a in answerable]
        out["n_answerable"] = sum(ans)
        out["answerable"] = _block([it for it, a in zip(items, ans) if a])
        should = [u or not a for (u, _, _), a in zip(items, ans)]
        n_abst = sum(a for _, a, _ in items)
        hit = sum(1 for (_, a, _), s in zip(items, should) if a and s)
        out["effective_abstain_precision"] = _rate(hit, n_abst)
        out["effective_abstain_recall"] = _rate(hit, sum(should))
    return out


# --------------------------------------------------------------------------- physics

def _dt_array(dt: np.ndarray | float, E: int) -> np.ndarray:
    """dt as a float64 array of shape [E] (s)."""
    d = np.asarray(dt, dtype=np.float64)
    return np.full(E, float(d)) if d.ndim == 0 else d.reshape(E)


def constant_velocity_rollout(obs0: np.ndarray, dt: np.ndarray | float, horizon: int,
                              mask: np.ndarray | None = None) -> np.ndarray:
    """Constant-velocity baseline: x_{t+j} = x_t + j*dt*v_t, v unchanged.

    obs0 ``[E, N, 4]`` (m, m, m/s, m/s), dt ``[E]`` or scalar in s ->
    ``[E, horizon+1, N, 4]`` (index 0 = obs0). Padded balls stay 0.
    """
    obs0 = np.asarray(obs0, dtype=np.float64)
    E, N, _ = obs0.shape
    dt = _dt_array(dt, E)
    j = np.arange(horizon + 1, dtype=np.float64)
    out = np.repeat(obs0[:, None], horizon + 1, axis=1)
    out[..., :2] = obs0[:, None, :, :2] + (j[None, :, None, None] * dt[:, None, None, None]) * obs0[:, None, :, 2:]
    if mask is not None:
        out *= np.asarray(mask, dtype=bool)[:, None, :, None]
    return out


def _no_contact_world_cls():
    """``World`` subclass without ball-ball contacts (built lazily so this
    module imports nothing heavy at import time)."""
    from ..sim.physics2d import World

    class _NoContactWorld(World):
        """Gravity, drag and walls of ``World`` exactly, but balls pass
        through each other (ballistic baseline)."""

        def _resolve_ball_contacts(self) -> None:  # noqa: D401 - no contacts by design
            return None

    return _NoContactWorld


def ballistic_rollout(obs0: np.ndarray, params: Mapping[str, np.ndarray], horizon: int,
                      mask: np.ndarray | None = None, actions: np.ndarray | None = None) -> np.ndarray:
    """Physics-aware baseline: gravity, drag and wall bounces with restitution
    (semi-implicit Euler with the episode's dt/substeps), but no ball-ball
    contacts. params: per-episode arrays as stored by
    ``ucm.sim.generate_dataset`` (radius, gravity, restitution, friction,
    width, height, dt, substeps; mass optional, default 1 kg). Same shapes
    as ``constant_velocity_rollout``.

    It runs ``ucm.sim.World`` itself with the contact step disabled, so it is
    exact for a single ball. ``actions`` ``[E, horizon, 3]`` (ball index,
    impulse x, impulse y in kg*m/s; index -1 none), when given, are applied
    like the simulator does (before the step's integration).
    """
    from ..sim.physics2d import PhysicsParams

    obs0 = np.asarray(obs0, dtype=np.float64)
    E, N, _ = obs0.shape
    m = np.ones((E, N), dtype=bool) if mask is None else np.asarray(mask, dtype=bool)
    out = np.zeros((E, horizon + 1, N, 4))
    cls = _no_contact_world_cls()

    def get(name: str, e: int, default: float | None = None) -> np.ndarray | float:
        if name in params:
            return np.asarray(params[name])[e]
        if default is None:
            raise KeyError(f"params needs {name!r}")
        return default

    for e in range(E):
        idx = np.nonzero(m[e])[0]
        out[e, 0, idx] = obs0[e, idx]
        if len(idx) == 0:
            continue
        radius = np.asarray(get("radius", e))[idx]
        mass = np.asarray(get("mass", e))[idx] if "mass" in params else np.ones(len(idx))
        mass = np.where(mass > 0, mass, 1.0)
        p = PhysicsParams(radius=radius, mass=mass, width=float(get("width", e)), height=float(get("height", e)),
                          gravity=float(get("gravity", e)), restitution=float(get("restitution", e)),
                          friction=float(get("friction", e)), dt=float(get("dt", e)),
                          substeps=int(get("substeps", e, 8)))
        w = cls.__new__(cls)
        w.params, w.seed, w.time, w.step_count = p, 0, 0.0, 0
        w.pos = obs0[e, idx, :2].copy()
        w.vel = obs0[e, idx, 2:].copy()
        w._inv_mass = 1.0 / p.mass
        w._energy_ref = 0.0
        remap = {int(b): k for k, b in enumerate(idx)}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for t in range(horizon):
                act = None
                if actions is not None:
                    a = np.asarray(actions[e, t], dtype=np.float64)
                    if int(a[0]) >= 0 and int(a[0]) in remap:
                        act = (remap[int(a[0])], float(a[1]), float(a[2]))
                out[e, t + 1, idx] = w.step(act)
    return out


def rollout_error(pred: np.ndarray, true: np.ndarray, mask: np.ndarray,
                  horizons: Sequence[int] = DEFAULT_HORIZONS) -> dict[str, Any]:
    """RMSE of a rollout at each horizon.

    pred, true ``[E, H+1, N, 4]`` (index 0 = start state), mask ``[E, N]``.
    Position RMSE = sqrt(mean over existing balls of |dx, dy|^2) in m;
    velocity RMSE the same over (vx, vy) in m/s (Euclidean per ball).
    Returns {"pos_rmse_m": {h: float}, "vel_rmse_mps": {h: float}} for each
    h in ``horizons`` with h <= H (keys are str(h) for JSON); NaN when no
    ball exists.
    """
    pred = np.asarray(pred, dtype=np.float64)
    true = np.asarray(true, dtype=np.float64)
    m = np.asarray(mask, dtype=bool)
    if pred.shape != true.shape:
        raise ValueError(f"pred {pred.shape} and true {true.shape} differ")
    H = pred.shape[1] - 1
    n = int(m.sum())
    pos: dict[str, float] = {}
    vel: dict[str, float] = {}
    for h in horizons:
        if h > H or h < 0:
            continue
        d = (pred[:, h] - true[:, h])[m]  # [n, 4]
        pos[str(h)] = float(np.sqrt((d[:, :2] ** 2).sum(-1).mean())) if n else NAN
        vel[str(h)] = float(np.sqrt((d[:, 2:] ** 2).sum(-1).mean())) if n else NAN
    return {"pos_rmse_m": pos, "vel_rmse_mps": vel, "n_balls": n, "n_episodes": int(pred.shape[0])}


def compare_rollouts(true: np.ndarray, mask: np.ndarray, rollouts: Mapping[str, np.ndarray],
                     horizons: Sequence[int] = DEFAULT_HORIZONS) -> dict[str, Any]:
    """``rollout_error`` for every named rollout (e.g. "model",
    "constant_velocity", "ballistic") plus "model_over_cv": ratio of model
    to constant-velocity position RMSE per horizon (< 1 = model better;
    NaN where the CV error is 0). "ballistic_over_cv" is added the same way
    when a "ballistic" rollout is given."""
    out: dict[str, Any] = {name: rollout_error(r, true, mask, horizons) for name, r in rollouts.items()}
    cv = out.get("constant_velocity")
    if cv is not None:
        for name in ("model", "ballistic"):
            if name in out:
                out[f"{name}_over_cv"] = {h: _rate(out[name]["pos_rmse_m"][h], v) if v == v else NAN
                                          for h, v in cv["pos_rmse_m"].items()}
    return out


# --------------------------------------------------------------------------- memory edits / adaptation

def _answers_of(ans: Mapping[str, Any]) -> list[str]:
    """Normalised answers of an Answer-like dict ("answers", else "text";
    an abstention has none)."""
    if _abstained(ans):
        return []
    lst = list(ans.get("answers") or [])
    if not lst and ans.get("text"):
        lst = [ans["text"]]
    return [normalize_answer(a) for a in lst]


def edit_immediacy(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Score memory edits answered immediately (no retraining).

    results: one dict per edit pair with keys "old_answer", "new_answer"
    (gold labels), "pre" and "post" (``Answer``-like dicts: "text",
    "answers", "abstained"). Returns {"n", "pre_old_rate" (the old object is
    among the pre answers), "post_new_rate" (new object among post answers),
    "post_old_gone_rate" (old object no longer among post answers),
    "edit_success_rate" (post_new and post_old_gone), "post_top_new_rate"
    (the new object is the post answer text)}.
    """
    n = len(results)
    pre_old = post_new = gone = ok = top = 0
    for r in results:
        old, new = normalize_answer(r["old_answer"]), normalize_answer(r["new_answer"])
        pre, post = _answers_of(r["pre"]), _answers_of(r["post"])
        a, b, c = old in pre, new in post, old not in post
        pre_old += a
        post_new += b
        gone += c
        ok += b and c
        top += (not _abstained(r["post"])) and normalize_answer(r["post"].get("text", "")) == new
    return {"n": n, "pre_old_rate": _rate(pre_old, n), "post_new_rate": _rate(post_new, n),
            "post_old_gone_rate": _rate(gone, n), "edit_success_rate": _rate(ok, n),
            "post_top_new_rate": _rate(top, n)}


def _num(d: Mapping[str, Any], key: str) -> float:
    """Float value of ``d[key]`` (NaN when absent or None)."""
    v = d.get(key)
    return NAN if v is None else float(v)


def adaptation(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Adaptation from new information.

    before / after: ``qa_scores`` results on the adaptation set before and
    after the adaptation facts are written to memory (and optionally the
    plastic-session bpb dicts with keys "bpb_fresh", "bpb_session").
    Returns {"accuracy_before", "accuracy_after", "accuracy_gain", and when
    present "bpb_fresh", "bpb_session", "bpb_gain" (fresh - session, bits)}.
    The bpb keys are read from ``after`` first, then ``before``.
    """
    a0, a1 = _num(before, "accuracy"), _num(after, "accuracy")
    out: dict[str, Any] = {"accuracy_before": a0, "accuracy_after": a1, "accuracy_gain": a1 - a0,
                           "coverage_before": _num(before, "coverage"), "coverage_after": _num(after, "coverage")}
    src = after if "bpb_fresh" in after or "bpb_session" in after else before
    if "bpb_fresh" in src or "bpb_session" in src:
        f, s = _num(src, "bpb_fresh"), _num(src, "bpb_session")
        out.update({"bpb_fresh": f, "bpb_session": s, "bpb_gain": f - s})
        if "bpb_session_no_fast" in src:
            out["bpb_session_no_fast"] = _num(src, "bpb_session_no_fast")
            out["bpb_gain_fast_weights"] = out["bpb_session_no_fast"] - s
    return out


def forgetting(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Forgetting of earlier knowledge after adaptation.

    before / after: dicts with "qa" (``qa_scores`` on a reference set of
    questions answerable from the train memory, gold = every true object in
    the memory in use) and optionally "bpb" (val bits per byte; "after" is
    scored from the state of the adaptation session with the adapted
    memory) and, in ``after``, "bpb_no_fast" (the same with the session's
    fast weights zeroed). Returns {"qa_accuracy_before", "qa_accuracy_after",
    "qa_accuracy_drop", "bpb_before", "bpb_after", "bpb_increase"} and,
    when "bpb_no_fast" is given, "bpb_after_no_fast" and
    "bpb_increase_no_fast" (NaN where a value is missing).
    """
    q0 = _num(before.get("qa") or {}, "accuracy")
    q1 = _num(after.get("qa") or {}, "accuracy")
    b0, b1 = _num(before, "bpb"), _num(after, "bpb")
    out = {"qa_accuracy_before": q0, "qa_accuracy_after": q1, "qa_accuracy_drop": q0 - q1,
           "bpb_before": b0, "bpb_after": b1, "bpb_increase": b1 - b0}
    if "bpb_no_fast" in after:
        bn = _num(after, "bpb_no_fast")
        out.update({"bpb_after_no_fast": bn, "bpb_increase_no_fast": bn - b0})
    return out


# --------------------------------------------------------------------------- compute

def analytic_macs_per_patch(cfg: Mapping[str, Any], memory_entries: int = 0) -> dict[str, float]:
    """Analytic multiply-accumulate estimate for one text patch (one core step).

    Counts the dense layers of the S1.1 design from ``ModelConfig`` fields
    (``INTERFACES_S11.md`` section 2): byte encoder (conv E->E with kernel
    ``byte_conv_kernel`` over P bytes, linear P*E -> D); per level l with
    input width u_l (D for l = 0, H + D for l = 1, 2H above): router u*M,
    gates a and b and W_x 3*u*H, top-down predictor H*td + td*Dl, plastic
    layer of the k active columns 2*k*C^2 (apply + update); the memory
    reader at ``mem_level`` (W_q H*K, scoring ``memory_entries``*K, the
    top-k mix k_mem*K, W_o K*H); readout L*H*D; byte head P*D*256.
    Gate nonlinearities, norms and small MLP hidden layers are left out, so
    it is a lower-bound estimate. Returns per-part MACs and "total".
    """
    D, K, P = int(cfg["d_model"]), int(cfg["hv_dim"]), int(cfg["patch_bytes"])
    E = int(cfg.get("byte_embed_dim", 16))
    kc = int(cfg.get("byte_conv_kernel", 3))
    L, M, C = int(cfg["n_levels"]), int(cfg["n_columns"]), int(cfg["column_width"])
    k = int(cfg["top_k_columns"])
    td = int(cfg.get("td_hidden", 64))
    H = M * C
    mem_level = int(cfg.get("memory_level", -1))
    mem_level = L // 2 if mem_level < 0 else mem_level
    k_mem = int(cfg.get("memory_top_k", 4))
    parts: dict[str, float] = {"byte_encoder": float(P * E * E * kc + P * E * D)}
    core = 0.0
    for lvl in range(L):
        u = D if lvl == 0 else (H + (D if lvl == 1 else H))
        tgt = D if lvl == 0 else H
        core += u * M + 3 * u * H + H * td + td * tgt
        if cfg.get("plastic", True):
            core += 2 * k * C * C
    parts["core"] = float(core)
    parts["memory_reader"] = float(H * K + int(memory_entries) * K + k_mem * K + K * H)
    parts["readout"] = float(L * H * D)
    parts["byte_head"] = float(P * D * 256)
    parts["total"] = float(sum(parts.values()))
    return parts


def compute_stats(n_params: int, n_params_by_module: Mapping[str, int], active_fraction: float,
                  macs_per_patch: float, patch_bytes: int, wall_s: float, bytes_processed: int,
                  peak_mem_bytes: int | None = None, memory_entries: int | None = None) -> dict[str, Any]:
    """Compute statistics: {"params", "params_by_module", "active_column_fraction"
    (k / M), "macs_per_patch", "macs_per_byte", "flops_per_byte" (2 x MACs),
    "throughput_bytes_per_s", "peak_mem_mb", "memory_entries"}. Measurement
    (timing, MAC counting) happens in ``ucm.eval.run``; this function only
    assembles and derives (NaN for a zero time or patch size)."""
    macs_per_byte = _rate(macs_per_patch, patch_bytes)
    return {"params": int(n_params), "params_by_module": {str(k): int(v) for k, v in n_params_by_module.items()},
            "active_column_fraction": float(active_fraction), "macs_per_patch": float(macs_per_patch),
            "macs_per_byte": macs_per_byte, "flops_per_byte": 2 * macs_per_byte,
            "throughput_bytes_per_s": _rate(bytes_processed, wall_s),
            "peak_mem_mb": NAN if peak_mem_bytes is None else float(peak_mem_bytes) / 2**20,
            "memory_entries": None if memory_entries is None else int(memory_entries)}
