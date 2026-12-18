"""Evaluation CLI for Stage 1.1 checkpoints (owner: REASON).

Usage::

    python -m ucm.eval.run --ckpt runs/smoke1/ckpt/last.pt --data /path/to/ucm_data \\
        --out runs/smoke1/eval [--suite all] [--device cpu] [--seed 0] \\
        [--max-items 200] [--max-bytes 200000] [--parse template,learned] \\
        [--conditions train,open_book] [--horizons 1,5,10,20,25,50] [--episodes 64] \\
        [--warmup 8] [--split val] [--amp]

Suites (``--suite`` takes a comma list; "all" = every suite):

* ``bpb``     -- bits per byte on the val split (``--split`` to change),
  contiguous streams with carried state, up to ``--max-bytes`` bytes.
* ``qa``      -- 1-hop, 2-hop and unknown sets, for each parse method
  ("template" = oracle, "learned") and memory condition: "train" (memory =
  facts_train, the leakage-controlled default; heldout facts never enter it)
  and "open_book" (facts_train + facts_heldout written at test time, which
  measures retrieval and parsing, not knowledge). Reports ``answerable`` per
  item for the condition (at least one complete support path is in that
  condition's memory, ``is_answerable``). Before the learned parse runs,
  its thresholds are calibrated on training questions built from
  facts_train (never eval questions; ``calibrate_learned_parse``) and the
  calibration is reported under ``qa[cond]["learned"]["calibration"]``. An
  answer counts as correct only when it came from the record's own subject
  (``subject_ok``).
* ``physics`` -- rollouts on the physics test split (``ucm.train.data.
  load_physics_split("test", ...)``) after ``--warmup`` teacher-forced
  steps, against constant-velocity and ballistic baselines.
* ``edit``    -- edit immediacy on ``edit_pairs.jsonl`` (edit, ask, revert).
* ``adapt``   -- adaptation set before/after writing ``facts_adaptation``,
  plastic-session bpb on adaptation articles (read first half, score second
  half; fresh state vs session), and forgetting on reference questions
  answerable from the train memory (gold = every true object in the memory
  in use) and on val bpb. The "after" val bpb starts from the adaptation
  session: the state (h and fast weights F) after ``read_text`` of the
  adaptation articles with the adapted memory bank; "after_no_fast" is the
  same with ``reset_fast_weights``.
* ``stats``   -- parameters, active column fraction, MACs per byte,
  throughput, seconds per step, peak memory.

Outputs go to ``--out``, or to ``<out>/eval`` when ``--out`` is a training
run directory (it holds ``manifest.json`` and ``ckpt/``), so results always
land in ``runs/<name>/eval/`` as INTERFACES_S11.md section 6 lays out:
``eval.json`` (all suite results plus checkpoint step,
config, data manifest sha256, seed, device, wall times; the same content is
also written as ``metrics.json``) and ``qa_predictions.jsonl`` (one line per
question, parse and condition, with the answer and its trace). Prints one
summary line per suite. Deterministic for a fixed ``--seed``; no network.
NaN values are written as JSON null.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

import numpy as np
import torch

from . import metrics

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    from ..memory import AssociativeMemory
    from ..model.core import MemoryBank
    from ..model.model import UnifiedModel
    from ..reason import Codebooks, LabelIndex, Reasoner, ReasonerConfig

SUITES = ("bpb", "qa", "physics", "edit", "adapt", "stats")
QA_SETS = {"1hop": "qa_1hop.jsonl", "2hop": "qa_2hop.jsonl", "unknown": "qa_unknown.jsonl"}
CONDITIONS = ("train", "open_book")
PARSES = ("template", "learned")
DOC_SEP = 0x1E


@dataclass
class EvalContext:
    """Everything the suites share, built once by ``load_context``.

    model (eval mode, on ``device``), cfg dict, ckpt payload metadata,
    data_dir, codebooks (``make_codebooks(cfg.hv_dim, cfg.hv_seed, cfg.hv_kind)``),
    labels (``LabelIndex.from_data_dir``), train_memory (in-RAM
    AssociativeMemory built from ``eval/facts_train.jsonl``), bank
    (``MemoryBank.from_memory(train_memory)``), device, seed, out_dir.
    ``ckpt_meta["model_config"]`` holds the cfg dict; ``extra`` holds
    "train_triples" (the (s, p, o) triples in ``train_memory``) and "amp".
    """

    model: "UnifiedModel"
    ckpt_meta: dict[str, Any]
    data_dir: Path
    codebooks: "Codebooks"
    labels: "LabelIndex"
    train_memory: "AssociativeMemory"
    bank: "MemoryBank"
    device: str
    seed: int
    out_dir: Path
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def cfg(self) -> dict[str, Any]:
        """Model config dict (``ModelConfig.to_dict()``)."""
        return self.ckpt_meta.get("model_config") or {}


# --------------------------------------------------------------------------- setup

def build_parser() -> argparse.ArgumentParser:
    """Argument parser for the CLI documented in the module docstring."""
    p = argparse.ArgumentParser(prog="python -m ucm.eval.run", description="Evaluate a Stage 1.1 checkpoint.")
    p.add_argument("--ckpt", required=True, help="checkpoint file (runs/<name>/ckpt/last.pt)")
    p.add_argument("--data", required=True, help="prepared data directory (python -m ucm.data.prepare)")
    p.add_argument("--out", required=True, help="output directory for eval.json and qa_predictions.jsonl")
    p.add_argument("--suite", default="all", help=f"comma list of {','.join(SUITES)} or 'all'")
    p.add_argument("--device", default="cpu", choices=("cpu", "cuda"))
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--max-items", type=int, default=None, help="seeded sample size per QA / edit / adaptation set")
    p.add_argument("--max-bytes", type=int, default=200_000, help="val bytes scored by the bpb suite")
    p.add_argument("--parse", default="template,learned", help="comma list of template,learned")
    p.add_argument("--conditions", default="train,open_book", help="comma list of train,open_book")
    p.add_argument("--horizons", default=",".join(map(str, metrics.DEFAULT_HORIZONS)),
                   help="rollout horizons in simulator steps")
    p.add_argument("--episodes", type=int, default=64, help="physics test episodes")
    p.add_argument("--warmup", type=int, default=8, help="teacher-forced physics steps before the rollout")
    p.add_argument("--split", default="val", help="wiki split of the bpb suite")
    p.add_argument("--unigram-train-bytes", type=int, default=2_000_000,
                   help="train-split bytes that fit the byte-unigram bpb baseline (0 = off)")
    p.add_argument("--max-articles", type=int, default=16, help="adaptation articles for the session bpb")
    p.add_argument("--amp", action="store_true", help="fp16 autocast on CUDA (ignored on CPU)")
    return p


def _seed_all(seed: int) -> None:
    """Seed python, numpy and torch."""
    random.seed(seed)
    np.random.seed(seed % 2**32)
    torch.manual_seed(seed)


def _sha256_file(path: Path) -> str | None:
    """sha256 of a file, None when it does not exist."""
    if not path.exists():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_memory(ctx_or_cb: "EvalContext | Codebooks", data_dir: Path, files: Sequence[str],
                 labels: "LabelIndex | None" = None) -> tuple["AssociativeMemory", set[tuple[str, str, str]]]:
    """In-RAM memory with the facts of ``files`` (names under ``<data>/eval``,
    written in order; each file is streamed, ``reason.iter_facts_jsonl``).
    Returns (memory, triples in memory incl. inverses)."""
    from ..memory import AssociativeMemory
    from ..reason import build_memory_from_facts, iter_facts_jsonl

    cb = ctx_or_cb.codebooks if isinstance(ctx_or_cb, EvalContext) else ctx_or_cb
    if isinstance(ctx_or_cb, EvalContext) and labels is None:
        labels = ctx_or_cb.labels
    mem = AssociativeMemory(cb.dim, cb.kind)
    triples: set[tuple[str, str, str]] = set()
    for name in files:
        written = build_memory_from_facts(iter_facts_jsonl(Path(data_dir) / "eval" / name), mem, cb,
                                          source_file=f"eval/{name}", labels=labels)
        triples |= set(written)
    return mem, triples


def build_context(model: Any, cfg: Mapping[str, Any], data_dir: str | Path, out_dir: str | Path,
                  device: str = "cpu", seed: int = 0, ckpt_meta: Mapping[str, Any] | None = None,
                  make_bank: bool = True, amp: bool = False) -> EvalContext:
    """``EvalContext`` around an already built ``model`` (used by
    ``load_context`` and by tests with a stand-in model). ``make_bank``
    False leaves ``bank`` None (no ``MemoryBank`` is built)."""
    from ..reason import LabelIndex, make_codebooks

    _seed_all(seed)
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = dict(ckpt_meta or {})
    meta["model_config"] = dict(cfg)
    cb = make_codebooks(int(cfg["hv_dim"]), int(cfg.get("hv_seed", 0)), str(cfg.get("hv_kind", "bipolar")))
    labels = LabelIndex.from_data_dir(data_dir)
    mem, triples = build_memory(cb, data_dir, ["facts_train.jsonl"], labels)
    bank = None
    if make_bank:
        from ..model.core import MemoryBank
        bank = MemoryBank.from_memory(mem, device=device)
    return EvalContext(model=model, ckpt_meta=meta, data_dir=data_dir, codebooks=cb, labels=labels,
                       train_memory=mem, bank=bank, device=device, seed=seed, out_dir=out_dir,
                       extra={"train_triples": triples, "amp": bool(amp and device == "cuda")})


def load_context(ckpt: str | Path, data_dir: str | Path, out_dir: str | Path, device: str = "cpu",
                 seed: int = 0, amp: bool = False) -> EvalContext:
    """Load the checkpoint (``UnifiedModel.load_checkpoint``), seed torch /
    numpy / random, build codebooks, labels, the train memory and its bank."""
    from ..model.model import UnifiedModel

    _seed_all(seed)
    model, payload = UnifiedModel.load_checkpoint(str(ckpt), map_location=device)
    model = model.to(device).eval()
    meta = {k: payload.get(k) for k in ("format", "format_version", "ucm_version", "step", "git", "data",
                                        "created_utc", "train_config")}
    meta["ckpt"] = str(ckpt)
    return build_context(model, payload["model_config"], data_dir, out_dir, device=device, seed=seed,
                         ckpt_meta=meta, amp=amp)


def resolve_out_dir(out: str | Path) -> Path:
    """Directory the eval writes to: ``<out>/eval`` when ``out`` is a
    training run directory (it holds ``manifest.json`` and ``ckpt/``, see
    INTERFACES_S11.md section 6), else ``out`` itself."""
    out = Path(out)
    if (out / "manifest.json").is_file() and (out / "ckpt").is_dir():
        return out / "eval"
    return out


def make_reasoner(ctx: EvalContext, memory: "AssociativeMemory | None" = None,
                  bank: "MemoryBank | None" = None, config: "ReasonerConfig | None" = None) -> "Reasoner":
    """``Reasoner`` over ``memory`` (default ``ctx.train_memory``) with the
    context's model, codebooks, labels and bank (``bank`` overrides it; the
    learned parse uses the train bank in every condition, so parsing is the
    same whatever memory is read) and ``config`` (default thresholds)."""
    from ..reason import Reasoner

    return Reasoner(memory if memory is not None else ctx.train_memory, ctx.codebooks, ctx.labels,
                    model=ctx.model, config=config, bank=bank if bank is not None else ctx.bank)


@contextlib.contextmanager
def _autocast(ctx: EvalContext) -> Iterator[None]:
    """fp16 autocast on CUDA when ``ctx.extra["amp"]``; no-op otherwise."""
    if ctx.extra.get("amp") and str(ctx.device).startswith("cuda"):
        with torch.autocast("cuda", dtype=torch.float16):
            yield
    else:
        yield


def _sample(rows: list[dict], max_items: int | None, seed: int, tag: str) -> list[dict]:
    """Seeded sample of ``max_items`` rows, kept in file order."""
    if max_items is None or len(rows) <= max_items:
        return list(rows)
    rng = random.Random(f"{seed}|{tag}")
    keep = sorted(rng.sample(range(len(rows)), max_items))
    return [rows[i] for i in keep]


def _read_jsonl(path: Path) -> list[dict]:
    """JSONL rows ([] when the file is missing)."""
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def read_marked(data_dir: Path) -> dict[str, str]:
    """``eval/marked_articles.tsv`` as subject QID -> role."""
    path = Path(data_dir) / "eval" / "marked_articles.tsv"
    out: dict[str, str] = {}
    if not path.exists():
        return out
    with open(path, encoding="utf-8") as f:
        f.readline()
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3:
                out[parts[1]] = parts[2]
    return out


def support_triples(rec: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """Facts a QA record needs: "support" (2-hop) or (subject, property, o)
    for every gold answer id (1-hop, adaptation, edit pairs); [] for unknown."""
    if rec.get("support"):
        return [tuple(t) for t in rec["support"]]  # type: ignore[misc]
    if rec.get("subject") and rec.get("property") and rec.get("answer_ids"):
        return [(rec["subject"], rec["property"], o) for o in rec["answer_ids"]]
    return []


def triple_index(triples: set[tuple[str, str, str]]) -> dict[tuple[str, str], set[str]]:
    """(subject, property) -> set of objects of ``triples``."""
    out: dict[tuple[str, str], set[str]] = {}
    for s, p, o in triples:
        out.setdefault((s, p), set()).add(o)
    return out


def chain_objects(index: Mapping[tuple[str, str], set[str]], subject: str, properties: Sequence[str]) -> set[str]:
    """Final objects of every complete path ``subject -p1-> x -p2-> ...``
    over ``index`` (``triple_index``) that the reasoner may follow: every
    intermediate object is a QID that is not the subject or an earlier
    object, and for 2 or more hops the final object is not the subject."""
    paths: list[list[str]] = [[subject]]
    for i, p in enumerate(properties):
        last = i == len(properties) - 1
        nxt = []
        for path in paths:
            for o in sorted(index.get((path[-1], p), ())):
                if not last and (not o.startswith("Q") or o in path):
                    continue
                if last and len(properties) >= 2 and o == subject:
                    continue
                nxt.append(path + [o])
        paths = nxt
    return {path[-1] for path in paths}


def is_answerable(rec: Mapping[str, Any], triples: set[tuple[str, str, str]],
                  index: Mapping[tuple[str, str], set[str]] | None = None) -> bool:
    """True when ``rec`` is answerable from the facts actually available to
    the evaluated condition, ``triples`` (its memory, inverses included):
    at least one complete support path is present.

    * 1-hop records (``property``): some (subject, property, o) with o in
      ``answer_ids``.
    * 2-hop records (``properties`` [p1, p2]): some bridge x with
      (subject, p1, x) and (x, p2, c) for a gold c (``chain_objects``).
    * Records with only ``support``: every support triple (strict).
    * Gold-unknown records (no answer ids): False.

    ``index`` is ``triple_index(triples)``, built when not given.
    """
    gold = set(rec.get("answer_ids") or [])
    subj = rec.get("subject")
    if gold and subj and (rec.get("properties") or rec.get("property")):
        props = list(rec.get("properties") or [rec["property"]])
        idx = index if index is not None else triple_index(triples)
        return bool(chain_objects(idx, subj, props) & gold)
    sup = support_triples(rec)
    return bool(sup) and all(t in triples for t in sup)


# --------------------------------------------------------------------------- bpb

def _split_bytes(data_dir: Path, split: str, max_bytes: int, exclude: set[str]) -> np.ndarray:
    """First ``max_bytes`` bytes of ``split``: documents in index order,
    excluded titles skipped, each followed by 0x1E. uint8 ``[n]``."""
    wiki = Path(data_dir) / "wiki"
    chunks: list[bytes] = []
    total = 0
    handles: dict[str, Any] = {}
    try:
        with open(wiki / "index.jsonl", encoding="utf-8") as f:
            for line in f:
                if total >= max_bytes:
                    break
                e = json.loads(line)
                if e.get("split") != split or e.get("title") in exclude:
                    continue
                fh = handles.get(e["shard"])
                if fh is None:
                    fh = handles[e["shard"]] = open(wiki / "shards" / e["shard"], "rb")
                fh.seek(int(e["offset"]))
                doc = fh.read(int(e["length"])) + bytes([DOC_SEP])
                chunks.append(doc)
                total += len(doc)
    finally:
        for fh in handles.values():
            fh.close()
    return np.frombuffer(b"".join(chunks)[:max_bytes], dtype=np.uint8)


def _exclude_titles(data_dir: Path) -> set[str]:
    """Adaptation titles that training text never contains."""
    p = Path(data_dir) / "eval" / "adaptation_exclude_titles.txt"
    return set(p.read_text(encoding="utf-8").splitlines()) - {""} if p.exists() else set()


def stream_bpb(ctx: EvalContext, data: np.ndarray, rows: int, chunk_patches: int,
               bank: "MemoryBank | None", state: Any = None) -> dict[str, Any]:
    """Score ``data`` (uint8) as ``rows`` contiguous streams with carried
    state through ``model.text_nll`` in chunks of ``chunk_patches`` patches
    (one-patch overlap between chunks). ``state`` is the initial state of
    the ``rows`` streams (a ``CoreState``, e.g. a session's; None = fresh).
    Returns {"bytes", "nll_nats", "bpb"}."""
    P = int(ctx.cfg["patch_bytes"])
    rows = max(1, int(rows))
    n_patch = len(data) // (rows * P)
    if n_patch < 2:
        return {"bytes": 0, "nll_nats": 0.0, "bpb": float("nan")}
    arr = torch.from_numpy(data[: rows * n_patch * P].astype(np.int64).reshape(rows, n_patch * P))
    nll, nb, pos = 0.0, 0, 0
    while pos < n_patch - 1:
        T = min(int(chunk_patches), n_patch - 1 - pos)
        chunk = arr[:, pos * P:(pos + T + 1) * P].to(ctx.device)
        with torch.no_grad(), _autocast(ctx):
            nll_b, nb_b, state = ctx.model.text_nll(chunk, state=state, memory=bank)
        nll += float(nll_b.double().sum())
        nb += int(nb_b.sum())
        pos += T
    return {"bytes": nb, "nll_nats": nll, "bpb": metrics.bits_per_byte(nll, nb)}


def eval_bpb(ctx: EvalContext, split: str = "val", max_bytes: int = 200_000, rows: int = 8,
             chunk_patches: int = 128, bank: "MemoryBank | None" = None, use_bank: bool = True,
             unigram_train_bytes: int = 0, state: Any = None) -> dict[str, Any]:
    """Bits per byte over the first ``max_bytes`` bytes of ``split`` (shards
    read in index order, adaptation titles skipped), cut into ``rows``
    contiguous streams. The text stream reads ``bank`` (default the train
    bank, as in training) and starts from ``state`` (``rows`` rows; None =
    fresh). Returns {"split", "bytes", "bpb", "wall_s"}; with
    ``unigram_train_bytes`` > 0 also the byte-unigram baseline
    {"unigram_bpb", "unigram_train_bytes"} on the same scored bytes."""
    t0 = time.perf_counter()
    exclude = _exclude_titles(ctx.data_dir)
    data = _split_bytes(ctx.data_dir, split, max_bytes, exclude)
    res = stream_bpb(ctx, data, rows, chunk_patches, (bank if bank is not None else ctx.bank) if use_bank else None,
                     state=state)
    out = {"split": split, "bytes": res["bytes"], "bpb": res["bpb"], "nll_nats": res["nll_nats"],
           "rows": rows, "wall_s": time.perf_counter() - t0}
    if unigram_train_bytes > 0:
        out.update(_unigram_baseline(ctx, data, rows, unigram_train_bytes, exclude))
    return out


def _unigram_baseline(ctx: EvalContext, data: np.ndarray, rows: int, train_bytes: int,
                      exclude: set[str]) -> dict[str, Any]:
    """Byte-unigram baseline on exactly the bytes ``stream_bpb`` scores
    (each row without its first patch), fitted on the first ``train_bytes``
    bytes of the train split. Returns {"unigram_bpb", "unigram_train_bytes"}."""
    P = int(ctx.cfg["patch_bytes"])
    rows = max(1, int(rows))
    n_patch = len(data) // (rows * P)
    scored = data[: rows * n_patch * P].reshape(rows, n_patch * P)[:, P:] if n_patch >= 2 else data[:0]
    train = _split_bytes(ctx.data_dir, "train", int(train_bytes), exclude)
    return {"unigram_bpb": metrics.unigram_bpb(train, scored), "unigram_train_bytes": int(train.size)}


# --------------------------------------------------------------------------- QA

def _qa_run(ctx: EvalContext, reasoner: "Reasoner", records: Sequence[dict], parse: str,
            triples: set[tuple[str, str, str]], condition: str, out_f: Any | None) -> tuple[list[dict], list[bool]]:
    """Answer ``records`` and write prediction lines. Returns (predictions, answerable).

    ``subject_ok`` of a prediction: None for an abstention or a record
    without a subject, else whether the answering chain started at the
    record's subject (``trace["answer_subject"]``). ``correct`` follows
    ``metrics.qa_scores``: a wrong-subject answer is never correct."""
    preds, answerable = [], []
    index = triple_index(triples)
    for rec in records:
        with _autocast(ctx):
            ans = reasoner.answer(rec["question"], parse=parse)
        subj = rec.get("subject")
        subject_ok = None if ans.abstained or not subj else ans.trace.get("answer_subject") == subj
        pred = {"text": ans.text, "answers": ans.answers, "answer_ids": ans.answer_ids,
                "confidence": ans.confidence, "abstained": ans.abstained, "subject_ok": subject_ok}
        ok = is_answerable(rec, triples, index)
        preds.append(pred)
        answerable.append(ok)
        if out_f is not None:
            gold = rec.get("answers") or []
            correct = ans.abstained if gold == ["unknown"] else (
                not ans.abstained and metrics.is_correct(ans.text, gold) and subject_ok is not False)
            line = {"id": rec.get("id"), "condition": condition, "parse": parse, "question": rec["question"],
                    "gold": gold, "text": ans.text, "answers": ans.answers, "confidence": ans.confidence,
                    "abstained": ans.abstained, "correct": bool(correct), "answerable": ok,
                    "subject_ok": subject_ok, "trace": ans.trace}
            out_f.write(json.dumps(metrics.jsonable(line), ensure_ascii=False, sort_keys=True) + "\n")
    return preds, answerable


def _condition_memory(ctx: EvalContext, condition: str) -> tuple["AssociativeMemory", set[tuple[str, str, str]]]:
    """Memory and its triples for a QA condition."""
    if condition == "train":
        return ctx.train_memory, ctx.extra["train_triples"]
    if condition == "open_book":
        return build_memory(ctx, ctx.data_dir, ["facts_train.jsonl", "facts_heldout.jsonl"])
    raise ValueError(f"unknown condition {condition!r}")


def parse_calibration_examples(ctx: EvalContext, n: int = 400) -> list[tuple[str, str, list[str]]]:
    """Training questions with their true parse, for ``calibrate_learned_parse``.

    Built like the align stream's question pool: one ``TEMPLATES`` question
    per (subject, property) of ``facts_train`` and one ``COMPOSITIONS``
    question per subject and composition whose two hops are both in
    ``facts_train``, with the subject label of facts_train. Any text that
    is an eval question (``train.data.eval_question_texts``) is dropped, so
    nothing is tuned on eval questions. Returns a seeded sample of up to
    ``n`` (question, subject, relations), half 1-hop and half 2-hop when
    both exist."""
    from ..data.evalsets import COMPOSITIONS, TEMPLATES
    from ..train.data import eval_question_texts

    by_sp: dict[tuple[str, str], list[str]] = {}
    label: dict[str, str] = {}
    for f in _read_jsonl(ctx.data_dir / "eval" / "facts_train.jsonl"):
        s, p, o = str(f["subject"]), str(f["property"]), str(f["object"])
        by_sp.setdefault((s, p), []).append(o)
        if f.get("subject_label") and s not in label:
            label[s] = str(f["subject_label"])
    banned = eval_question_texts(ctx.data_dir)
    seen: set[str] = set()
    ones: list[tuple[str, str, list[str]]] = []
    twos: list[tuple[str, str, list[str]]] = []

    def add(pool: list, q: str, s: str, rels: list[str]) -> None:
        if q in banned or q in seen:
            return
        seen.add(q)
        pool.append((q, s, rels))

    for (s, p) in sorted(by_sp):
        if p in TEMPLATES and label.get(s):
            add(ones, TEMPLATES[p].format(s=label[s]), s, [p])
    for s in sorted({sp[0] for sp in by_sp}):
        if not label.get(s):
            continue
        for p1, p2, tpl in COMPOSITIONS:
            if any(x.startswith("Q") and by_sp.get((x, p2)) for x in by_sp.get((s, p1), [])):
                add(twos, tpl.format(s=label[s]), s, [p1, p2])
    n2 = min(len(twos), n // 2)
    n1 = min(len(ones), n - n2)
    n2 = min(len(twos), n - n1)
    return _sample(ones, n1, ctx.seed, "calib1") + _sample(twos, n2, ctx.seed, "calib2")


def calibrate_learned_parse(ctx: EvalContext, n: int = 400, far: float = 0.01) -> dict[str, Any]:
    """``reason.calibrate_parse_thresholds`` of the context's model on
    ``parse_calibration_examples`` (train questions only) at false-accept
    rate ``far``. Raises what ``parse_codes`` raises for a model that has
    none."""
    from ..reason import calibrate_parse_thresholds

    examples = parse_calibration_examples(ctx, n)
    with _autocast(ctx):
        return calibrate_parse_thresholds(make_reasoner(ctx), examples, far=far)


def eval_qa(ctx: EvalContext, parses: Sequence[str] = ("template", "learned"),
            conditions: Sequence[str] = ("train", "open_book"), max_items: int | None = None,
            sets: Sequence[str] = ("1hop", "2hop", "unknown"), calibrate: bool = True,
            calibration_items: int = 400, calibration_far: float = 0.01) -> dict[str, Any]:
    """QA suite; returns {condition: {parse: {set: qa_scores(...)}}} and
    writes ``qa_predictions.jsonl``. Item order is file order; ``max_items``
    takes a seeded sample per set. Each parse also gets an "all" entry over
    the three sets together. A parse the model cannot run (e.g. no
    ``parse_codes``) is reported as {"skipped": reason}.

    With ``calibrate`` the learned-parse thresholds come from
    ``calibrate_learned_parse`` (``calibration_items`` train questions,
    false-accept rate ``calibration_far``) and the calibration is stored as
    ``[cond]["learned"]["calibration"]``; otherwise the analytic noise
    ceilings of ``ReasonerConfig`` apply."""
    from ..reason import calibrated_config

    marked = read_marked(ctx.data_dir)
    data = {s: _sample(_read_jsonl(ctx.data_dir / "eval" / QA_SETS[s]), max_items, ctx.seed, s) for s in sets}
    out: dict[str, Any] = {}
    calib: dict[str, Any] | None = None
    calib_skip = ""
    if "learned" in parses and calibrate:
        try:
            calib = calibrate_learned_parse(ctx, calibration_items, calibration_far)
        except (NotImplementedError, RuntimeError, AttributeError) as exc:
            calib_skip = f"{type(exc).__name__}: {exc}"
    with open(ctx.out_dir / "qa_predictions.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for cond in conditions:
            mem, triples = _condition_memory(ctx, cond)
            reasoners = {"template": make_reasoner(ctx, mem),
                         "learned": make_reasoner(ctx, mem, config=calibrated_config(None, calib) if calib else None)}
            out[cond] = {}
            for parse in parses:
                reasoner = reasoners[parse]
                res: dict[str, Any] = {}
                all_r, all_p, all_a = [], [], []
                if parse == "learned" and calib_skip:
                    out[cond][parse] = {"skipped": calib_skip}
                    continue
                try:
                    for s in sets:
                        preds, ans = _qa_run(ctx, reasoner, data[s], parse, triples, cond, f)
                        res[s] = metrics.qa_scores(data[s], preds, marked, ans)
                        all_r += data[s]
                        all_p += preds
                        all_a += ans
                except (NotImplementedError, RuntimeError, AttributeError) as exc:
                    if parse == "template":
                        raise
                    out[cond][parse] = {"skipped": f"{type(exc).__name__}: {exc}"}
                    continue
                res["all"] = metrics.qa_scores(all_r, all_p, marked, all_a)
                if parse == "learned":
                    res["thresholds"] = reasoner.thresholds()
                    if calib is not None:
                        res["calibration"] = calib
                out[cond][parse] = res
    return out


# --------------------------------------------------------------------------- physics

def _phys_params(arrays: Mapping[str, np.ndarray], sl: slice, device: str) -> dict[str, torch.Tensor]:
    """Model ``params`` dict (INTERFACES_S11.md section 3) of episodes ``sl``."""
    f = lambda k: torch.as_tensor(np.asarray(arrays[k][sl]), dtype=torch.float32, device=device)  # noqa: E731
    return {"radius": f("radius"), "mass": f("mass"), "box": torch.stack([f("width"), f("height")], dim=-1),
            "gravity": f("gravity"), "restitution": f("restitution"), "friction": f("friction"), "dt": f("dt")}


def eval_physics(ctx: EvalContext, n_episodes: int = 64, warmup: int = 8,
                 horizons: Sequence[int] = metrics.DEFAULT_HORIZONS,
                 arrays: Mapping[str, np.ndarray] | None = None, batch: int = 64) -> dict[str, Any]:
    """Rollout errors of the model, constant velocity and ballistic baselines
    (``metrics.compare_rollouts``) plus one-step obs MSE and value RMSE.

    ``arrays`` (``generate_dataset`` layout) replaces the test split when
    given. The model sees obs 0..warmup teacher-forced and rolls out
    max(horizons) steps open loop; errors are in m and m/s. The teacher-
    forced one-step errors come from ``model.forward`` diagnostics
    ("phys/pos_rmse_m", "phys/vel_rmse_mps", "phys/value_rmse_m").
    """
    t0 = time.perf_counter()
    H = int(max(horizons))
    steps = int(warmup) + H
    if arrays is None:
        from ..train.data import load_physics_split
        arrays = load_physics_split("test", n_episodes, steps, cache_dir=ctx.out_dir / "cache")
    E = min(int(n_episodes), int(np.asarray(arrays["obs"]).shape[0]))
    obs = np.asarray(arrays["obs"][:E], dtype=np.float64)
    if obs.shape[1] < steps + 1:
        raise ValueError(f"episodes have {obs.shape[1] - 1} steps, need warmup + max(horizons) = {steps}")
    mask = np.asarray(arrays["mask"][:E], dtype=bool)
    actions = np.asarray(arrays["actions"][:E], dtype=np.float64)
    preds = []
    for b0 in range(0, E, batch):
        sl = slice(b0, min(E, b0 + batch))
        with torch.no_grad(), _autocast(ctx):
            p = ctx.model.rollout_physics(
                torch.as_tensor(obs[sl, :warmup + 1], dtype=torch.float32, device=ctx.device),
                torch.as_tensor(actions[sl, :warmup + H], dtype=torch.float32, device=ctx.device),
                torch.as_tensor(mask[sl], device=ctx.device), _phys_params(arrays, sl, ctx.device), H)
        preds.append(p.detach().float().cpu().numpy().astype(np.float64))
    pred = np.concatenate(preds) * mask[:, None, :, None]
    true = obs[:, warmup:warmup + H + 1]
    cv = metrics.constant_velocity_rollout(obs[:, warmup], np.asarray(arrays["dt"][:E]), H, mask)
    bparams = {k: np.asarray(arrays[k][:E]) for k in ("radius", "mass", "width", "height", "gravity",
                                                      "restitution", "friction", "dt", "substeps") if k in arrays}
    bal = metrics.ballistic_rollout(obs[:, warmup], bparams, H, mask, actions=actions[:, warmup:warmup + H])
    out = metrics.compare_rollouts(true, mask, {"model": pred, "constant_velocity": cv, "ballistic": bal}, horizons)
    out.update({"episodes": E, "warmup": int(warmup), "horizon": H})
    out["teacher_forced"] = _teacher_forced(ctx, arrays, E)
    out["wall_s"] = time.perf_counter() - t0
    return out


def _teacher_forced(ctx: EvalContext, arrays: Mapping[str, np.ndarray], E: int) -> dict[str, Any]:
    """One-step (teacher-forced) errors from ``model.forward`` diagnostics."""
    try:
        from ..train.data import physics_value_targets
        obs = np.asarray(arrays["obs"][:E], dtype=np.float64)
        gamma = float(ctx.cfg.get("value_gamma", 0.9))
        vt = physics_value_targets(obs, np.asarray(arrays["width"][:E]), np.asarray(arrays["height"][:E]), gamma)
        T = obs.shape[1] - 1
        dev = ctx.device
        phys = {"obs": torch.as_tensor(obs, dtype=torch.float32, device=dev),
                "mask": torch.as_tensor(np.asarray(arrays["mask"][:E], dtype=bool), device=dev),
                "actions": torch.as_tensor(np.asarray(arrays["actions"][:E]), dtype=torch.float32, device=dev),
                "params": _phys_params(arrays, slice(0, E), dev),
                "value_target": torch.as_tensor(vt, dtype=torch.float32, device=dev),
                "valid": torch.ones(E, T, dtype=torch.bool, device=dev),
                "reset": torch.ones(E, dtype=torch.bool, device=dev)}
        with torch.no_grad(), _autocast(ctx):
            res = ctx.model.forward({"phys": phys}, state=None, memory=None)
        d = res.diagnostics
        return {k: float(d[f"phys/{k}"]) for k in ("pos_rmse_m", "vel_rmse_mps", "value_rmse_m") if f"phys/{k}" in d} \
            | {"obs_mse": float(res.losses["phys"]) if "phys" in res.losses else float("nan")}
    except (NotImplementedError, AttributeError, KeyError, TypeError) as exc:
        return {"skipped": f"{type(exc).__name__}: {exc}"}


# --------------------------------------------------------------------------- edits

def eval_edit(ctx: EvalContext, max_items: int | None = None) -> dict[str, Any]:
    """Edit immediacy: for each pair, answer (pre), ``Reasoner.edit_fact``
    to the new object, answer (post), revert. Template parse. Returns
    ``metrics.edit_immediacy`` plus the number of pairs skipped because no
    entry matched. Reverting restores every edited entry's codes and
    metadata (as new versions; ``history`` keeps the edits)."""
    t0 = time.perf_counter()
    pairs = _sample(_read_jsonl(ctx.data_dir / "eval" / "edit_pairs.jsonl"), max_items, ctx.seed, "edit")
    reasoner = make_reasoner(ctx)
    mem = ctx.train_memory
    results, skipped, reverted = [], 0, 0
    for pr in pairs:
        pre = reasoner.answer(pr["question"], parse="template")
        live = [i for i in reasoner.find_entries(pr["subject"], pr["property"], pr["old_object"])
                if not mem.get(i).retracted]
        if not live:
            skipped += 1
            continue
        touched = [live[0]] + reasoner.inverse_entries(live[0])
        snaps = {i: mem.get(i) for i in touched}
        reasoner.edit_fact(pr["subject"], pr["property"], pr["old_object"], pr["new_object"])
        post = reasoner.answer(pr["question"], parse="template")
        for i, e in snaps.items():
            mem.edit(i, key=e.key, value=e.value, label=e.label, source_pointer=e.source_pointer,
                     source=e.source, tier=e.tier, licence=e.licence)
        reasoner.refresh_index(list(snaps))
        reverted += 1
        results.append({"id": pr.get("id"), "old_answer": pr["old_answer"], "new_answer": pr["new_answer"],
                        "pre": pre.to_dict(), "post": post.to_dict()})
    out = metrics.edit_immediacy(results)
    out.update({"skipped_no_entry": skipped, "reverted": reverted, "wall_s": time.perf_counter() - t0})
    return out


# --------------------------------------------------------------------------- adaptation

def _reference_questions(ctx: EvalContext, max_items: int | None) -> list[dict]:
    """Questions answerable from the train memory: one template question per
    (subject, property) of ``facts_train`` whose subject label resolves to
    that subject first, plus the 2-hop items whose support is all in the
    train memory. Seeded sample of ``max_items`` (default 200) of each."""
    from ..data.evalsets import TEMPLATES

    groups: dict[tuple[str, str], dict] = {}
    for f in _read_jsonl(ctx.data_dir / "eval" / "facts_train.jsonl"):
        key = (f["subject"], f["property"])
        g = groups.setdefault(key, {"id": f"ref-{f['subject']}-{f['property']}", "kind": "ref1",
                                    "subject": f["subject"], "property": f["property"],
                                    "subject_label": f.get("subject_label", ""), "answers": [], "answer_ids": []})
        lab = ctx.labels.label(f["object"]) if f["object"].startswith("Q") else f["object"]
        lab = lab or f.get("object_label", "")
        if lab and lab not in g["answers"]:
            g["answers"].append(lab)
            g["answer_ids"].append(f["object"])
    one = []
    for (s, p), g in groups.items():
        sl = ctx.labels.label(s) or g["subject_label"]
        if not sl or not g["answers"] or p not in TEMPLATES or ctx.labels.lookup(sl)[:1] != [s]:
            continue
        g["question"] = TEMPLATES[p].format(s=sl)
        one.append(g)
    n = 200 if max_items is None else max_items
    triples = ctx.extra["train_triples"]
    two = [r for r in _read_jsonl(ctx.data_dir / "eval" / "qa_2hop.jsonl") if is_answerable(r, triples)]
    return _sample(one, n, ctx.seed, "ref1") + _sample(two, n, ctx.seed, "ref2")


def _with_true_gold(ctx: EvalContext, refs: Sequence[dict], triples: set[tuple[str, str, str]]) -> list[dict]:
    """Reference records whose gold is every true object available in the
    memory in use: the record's own gold plus every final object of a
    complete path ``subject -property(ies)->`` over ``triples``
    (``chain_objects``). A true fact that adaptation writes add (e.g. the
    symmetric inverse of a P47 fact) is then scored as an answer, not as
    forgetting."""
    from ..reason import display_of_literal

    index = triple_index(triples)
    out = []
    for r in refs:
        props = list(r.get("properties") or ([r["property"]] if r.get("property") else []))
        ids = list(r.get("answer_ids") or [])
        answers = list(r.get("answers") or [])
        if props and r.get("subject"):
            for o in sorted(chain_objects(index, r["subject"], props) - set(ids)):
                ids.append(o)
                answers.append(ctx.labels.label(o) or display_of_literal(o))
        out.append({**r, "answer_ids": ids, "answers": answers})
    return out


def adaptation_session(ctx: EvalContext, texts: Sequence[bytes], rows: int,
                       bank: "MemoryBank | None") -> Any:
    """Session of ``rows`` rows that has read every text of ``texts`` in
    order with ``read_text`` (h and fast weights F carried, memory
    ``bank``): the plastic state after adaptation."""
    sess = ctx.model.new_session(rows, device=ctx.device)
    with _autocast(ctx):
        for t in texts:
            ctx.model.read_text(sess, t, memory=bank)
    return sess


def _adaptation_texts(ctx: EvalContext, max_articles: int, max_bytes: int) -> list[bytes]:
    """Raw bytes (first ``max_bytes``) of up to ``max_articles`` adaptation
    articles (titles in ``adaptation_exclude_titles.txt``), index order."""
    exclude = _exclude_titles(ctx.data_dir)
    wiki = ctx.data_dir / "wiki"
    out: list[bytes] = []
    if not exclude or not (wiki / "index.jsonl").exists():
        return out
    with open(wiki / "index.jsonl", encoding="utf-8") as f:
        for line in f:
            if len(out) >= max_articles:
                break
            e = json.loads(line)
            if e.get("title") not in exclude:
                continue
            with open(wiki / "shards" / e["shard"], "rb") as fh:
                fh.seek(int(e["offset"]))
                out.append(fh.read(min(int(e["length"]), max_bytes)))
    return out


def session_bpb(ctx: EvalContext, texts: Sequence[bytes], bank: "MemoryBank | None" = None) -> dict[str, Any]:
    """Plastic-session bpb on ``texts``: each text is split at a patch
    boundary in the middle; "bpb_session" scores the second half after
    ``read_text`` of the first half in one session (h and fast weights F
    carried), "bpb_session_no_fast" the same after ``reset_fast_weights``,
    "bpb_fresh" the second half in a fresh session."""
    P = int(ctx.cfg["patch_bytes"])
    tot = {"fresh": [0.0, 0], "session": [0.0, 0], "session_no_fast": [0.0, 0]}
    n = 0
    for t in texts:
        half = (len(t) // (2 * P)) * P
        if half < 2 * P:
            continue
        a, b = t[:half], t[half:]
        with _autocast(ctx):
            s = ctx.model.new_session(1, device=ctx.device)
            ctx.model.read_text(s, a, memory=bank)
            r = ctx.model.read_text(s, b, memory=bank)
            s2 = ctx.model.new_session(1, device=ctx.device)
            ctx.model.read_text(s2, a, memory=bank)
            s2.reset_fast_weights()
            r2 = ctx.model.read_text(s2, b, memory=bank)
            f = ctx.model.read_text(ctx.model.new_session(1, device=ctx.device), b, memory=bank)
        for k, res in (("session", r), ("session_no_fast", r2), ("fresh", f)):
            tot[k][0] += float(res["nll_nats"])
            tot[k][1] += int(res["n_bytes"])
        n += 1
    out: dict[str, Any] = {f"bpb_{k}": metrics.bits_per_byte(v[0], v[1]) for k, v in tot.items()}
    out.update({"articles": n, "bytes_scored": tot["fresh"][1]})
    return out


def eval_adaptation(ctx: EvalContext, max_items: int | None = None,
                    max_articles: int = 16, article_bytes: int = 4096, bpb_bytes: int = 50_000) -> dict[str, Any]:
    """Adaptation and forgetting (see module docstring). Works on a copy of
    the train memory so later suites see the original.

    QA on ``adaptation.jsonl`` (template parse) before and right after
    ``facts_adaptation`` is written to the copy (no retraining); the
    plastic-session bpb on up to ``max_articles`` adaptation articles
    (``article_bytes`` each); forgetting = reference QA (questions
    answerable from the train memory, scored against every true object in
    the memory in use, ``_with_true_gold``) and val bpb (``bpb_bytes``
    bytes) before vs after. "Before" is the train memory and a fresh state;
    "after" is the adapted memory (its bank) and the adaptation session
    (``adaptation_session``: the state after reading every adaptation
    article, fast weights carried), so forgetting covers both the writes
    and the plastic session; "after_no_fast" zeroes F of that session
    (``reset_fast_weights``) to separate the fast weights from h.
    """
    t0 = time.perf_counter()
    marked = read_marked(ctx.data_dir)
    recs = _sample(_read_jsonl(ctx.data_dir / "eval" / "adaptation.jsonl"), max_items, ctx.seed, "adapt")
    refs = _reference_questions(ctx, max_items)
    mem2, triples2 = build_memory(ctx, ctx.data_dir, ["facts_train.jsonl", "facts_adaptation.jsonl"])
    r0, r1 = make_reasoner(ctx), make_reasoner(ctx, mem2)
    p0, a0 = _qa_run(ctx, r0, recs, "template", ctx.extra["train_triples"], "train", None)
    p1, a1 = _qa_run(ctx, r1, recs, "template", triples2, "adapted", None)
    before = metrics.qa_scores(recs, p0, marked, a0)
    after = metrics.qa_scores(recs, p1, marked, a1)
    refs0 = _with_true_gold(ctx, refs, ctx.extra["train_triples"])
    refs1 = _with_true_gold(ctx, refs, triples2)
    q0, qa0 = _qa_run(ctx, r0, refs0, "template", ctx.extra["train_triples"], "train", None)
    q1, qa1 = _qa_run(ctx, r1, refs1, "template", triples2, "adapted", None)
    ref_before = metrics.qa_scores(refs0, q0, marked, qa0)
    ref_after = metrics.qa_scores(refs1, q1, marked, qa1)

    texts = _adaptation_texts(ctx, max_articles, article_bytes)
    session: dict[str, Any]
    try:
        session = session_bpb(ctx, texts, ctx.bank)
    except (NotImplementedError, AttributeError) as exc:
        session = {"skipped": f"{type(exc).__name__}: {exc}"}
    bpb0: dict[str, Any] = {}
    bpb1: dict[str, Any] = {}
    bpb1_nf: dict[str, Any] = {}
    rows = 8
    try:
        bpb0 = eval_bpb(ctx, "val", bpb_bytes, rows=rows)
        bank2 = None
        if ctx.bank is not None:
            from ..model.core import MemoryBank
            bank2 = MemoryBank.from_memory(mem2, device=ctx.device)
        sess = adaptation_session(ctx, texts, rows, bank2)
        sess_nf = copy.deepcopy(sess)
        sess_nf.reset_fast_weights()
        bpb1 = eval_bpb(ctx, "val", bpb_bytes, rows=rows, bank=bank2, use_bank=ctx.bank is not None,
                        state=sess.core)
        bpb1_nf = eval_bpb(ctx, "val", bpb_bytes, rows=rows, bank=bank2, use_bank=ctx.bank is not None,
                           state=sess_nf.core)
        bpb1["session_articles"] = len(texts)
    except (NotImplementedError, AttributeError) as exc:
        bpb0 = bpb1 = bpb1_nf = {"skipped": f"{type(exc).__name__}: {exc}"}
    after_ad = dict(after)
    after_ad.update({k: v for k, v in session.items() if k.startswith("bpb_")})
    return {"adaptation": metrics.adaptation(before, after_ad),
            "forgetting": metrics.forgetting({"qa": ref_before, "bpb": bpb0.get("bpb")},
                                             {"qa": ref_after, "bpb": bpb1.get("bpb"),
                                              "bpb_no_fast": bpb1_nf.get("bpb")}),
            "qa_before": before, "qa_after": after, "reference_before": ref_before, "reference_after": ref_after,
            "session": session, "val_bpb_before": bpb0, "val_bpb_after": bpb1,
            "val_bpb_after_no_fast": bpb1_nf,
            "memory_entries_before": len(ctx.train_memory), "memory_entries_after": len(mem2),
            "wall_s": time.perf_counter() - t0}


# --------------------------------------------------------------------------- compute

def _count_hook_macs(model: torch.nn.Module, run: Any) -> int:
    """MACs of every ``nn.Linear`` / ``nn.Conv1d`` call while ``run()`` executes."""
    total = [0]

    def lin(mod: torch.nn.Linear, inp: tuple, _out: Any) -> None:
        x = inp[0]
        total[0] += int(x.numel() // max(1, x.shape[-1])) * mod.in_features * mod.out_features

    def conv(mod: torch.nn.Conv1d, _inp: tuple, out: torch.Tensor) -> None:
        k = mod.kernel_size[0]
        total[0] += int(out.numel()) * (mod.in_channels // mod.groups) * k

    hooks = []
    for m in model.modules():
        if isinstance(m, torch.nn.Linear):
            hooks.append(m.register_forward_hook(lin))
        elif isinstance(m, torch.nn.Conv1d):
            hooks.append(m.register_forward_hook(conv))
    try:
        run()
    finally:
        for h in hooks:
            h.remove()
    return total[0]


def _peak_mem_bytes(device: str) -> int | None:
    """Peak allocated CUDA memory, or the process peak RSS on CPU (bytes)."""
    if str(device).startswith("cuda") and torch.cuda.is_available():
        return int(torch.cuda.max_memory_allocated())
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss) * (1 if sys.platform == "darwin" else 1024)
    except (ImportError, OSError):  # pragma: no cover - non-POSIX
        return None


def eval_stats(ctx: EvalContext, seq_patches: int = 128, batch: int = 4, repeats: int = 3) -> dict[str, Any]:
    """``metrics.compute_stats`` with measured throughput of ``forward`` on
    random bytes (seeded) on ``ctx.device``.

    Adds "s_per_step_forward" (no-grad forward of one [batch, seq_patches]
    text chunk, s), "s_per_step_train" (forward + backward, no optimizer
    step, s), "macs_per_patch_analytic" (``metrics.analytic_macs_per_patch``
    parts) and "macs_per_patch_measured" (Linear/Conv1d MACs counted with
    hooks during one forward, divided by the patches)."""
    cfg = ctx.cfg
    model = ctx.model
    P, T = int(cfg["patch_bytes"]), int(seq_patches)
    params = sum(p.numel() for p in model.parameters())
    by_mod = {name: sum(p.numel() for p in m.parameters()) for name, m in model.named_children()}
    g = torch.Generator().manual_seed(ctx.seed)
    data = torch.randint(0, 256, (batch, (T + 1) * P), generator=g).to(ctx.device)
    text_batch = {"text": {"bytes": data, "reset": torch.ones(batch, dtype=torch.bool, device=ctx.device)}}
    sync = (lambda: torch.cuda.synchronize()) if str(ctx.device).startswith("cuda") else (lambda: None)  # noqa: E731
    if str(ctx.device).startswith("cuda"):
        torch.cuda.reset_peak_memory_stats()

    def fwd() -> Any:
        with torch.no_grad(), _autocast(ctx):
            return model.forward(text_batch, state=None, memory=ctx.bank)

    fwd()  # warm-up
    sync()
    t0 = time.perf_counter()
    for _ in range(repeats):
        fwd()
    sync()
    wall = time.perf_counter() - t0
    was_training = model.training
    t_train = float("nan")
    try:
        model.train()
        t1 = time.perf_counter()
        for _ in range(repeats):
            with _autocast(ctx):
                out = model.forward(text_batch, state=None, memory=ctx.bank)
            out.loss.backward()
            model.zero_grad(set_to_none=True)
        sync()
        t_train = (time.perf_counter() - t1) / repeats
    finally:
        model.train(was_training)
    entries = len(ctx.bank) if ctx.bank is not None else len(ctx.train_memory)
    analytic = metrics.analytic_macs_per_patch(cfg, entries)
    measured = _count_hook_macs(model, fwd) / float(batch * T)
    k, M = int(cfg["top_k_columns"]), int(cfg["n_columns"])
    out = metrics.compute_stats(params, by_mod, k / M, analytic["total"], P, wall, batch * T * P * repeats,
                                _peak_mem_bytes(ctx.device), len(ctx.train_memory))
    out.update({"s_per_step_forward": wall / repeats, "s_per_step_train": t_train,
                "macs_per_patch_analytic": analytic, "macs_per_patch_measured": measured,
                "batch": batch, "seq_patches": T, "device": ctx.device})
    return out


# --------------------------------------------------------------------------- CLI

def _summary(name: str, res: Mapping[str, Any]) -> str:
    """One printed line per suite."""
    f = lambda v: "nan" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.4g}"  # noqa: E731
    if name == "bpb":
        return (f"bpb: {f(res.get('bpb'))} bits/byte over {res.get('bytes')} bytes ({res.get('split')}); "
                f"unigram baseline {f(res.get('unigram_bpb'))}")
    if name == "qa":
        parts = []
        for cond, by_parse in res.items():
            for parse, by_set in by_parse.items():
                if "skipped" in by_set:
                    parts.append(f"{cond}/{parse}: skipped")
                    continue
                parts.append(f"{cond}/{parse}: " + " ".join(
                    f"{s}={f(v.get('accuracy'))}" for s, v in by_set.items()
                    if isinstance(v, Mapping) and "accuracy" in v))
        return "qa: " + "; ".join(parts)
    if name == "physics":
        hs = list(res.get("model", {}).get("pos_rmse_m", {}))
        return "physics pos_rmse_m model/cv: " + " ".join(
            f"h{h}={f(res['model']['pos_rmse_m'][h])}/{f(res['constant_velocity']['pos_rmse_m'][h])}" for h in hs)
    if name == "edit":
        return f"edit: success {f(res.get('edit_success_rate'))} over {res.get('n')} pairs"
    if name == "adapt":
        a, g = res.get("adaptation", {}), res.get("forgetting", {})
        return (f"adapt: accuracy {f(a.get('accuracy_before'))} -> {f(a.get('accuracy_after'))}, "
                f"session bpb gain {f(a.get('bpb_gain'))}, reference accuracy drop {f(g.get('qa_accuracy_drop'))}")
    if name == "stats":
        return (f"stats: params {res.get('params')}, MACs/byte {f(res.get('macs_per_byte'))}, "
                f"{f(res.get('throughput_bytes_per_s'))} bytes/s, {f(res.get('s_per_step_train'))} s/train step")
    return f"{name}: done"


def run_suites(ctx: EvalContext, suites: Sequence[str], args: argparse.Namespace,
               log: Any = print) -> dict[str, Any]:
    """Run ``suites`` on ``ctx`` and write ``eval.json`` / ``metrics.json``.
    Returns the eval dict (before NaN -> null conversion)."""
    parses = [p for p in args.parse.split(",") if p]
    conds = [c for c in args.conditions.split(",") if c]
    horizons = tuple(int(h) for h in args.horizons.split(",") if h)
    results: dict[str, Any] = {}
    wall: dict[str, float] = {}
    for name in suites:
        t0 = time.perf_counter()
        if name == "bpb":
            res = eval_bpb(ctx, args.split, args.max_bytes, unigram_train_bytes=getattr(args, "unigram_train_bytes", 0))
        elif name == "qa":
            res = eval_qa(ctx, parses, conds, args.max_items)
        elif name == "physics":
            res = eval_physics(ctx, args.episodes, args.warmup, horizons)
        elif name == "edit":
            res = eval_edit(ctx, args.max_items)
        elif name == "adapt":
            res = eval_adaptation(ctx, args.max_items, args.max_articles)
        elif name == "stats":
            res = eval_stats(ctx)
        else:  # pragma: no cover - validated in main
            raise ValueError(name)
        wall[name] = time.perf_counter() - t0
        results[name] = res
        log(_summary(name, res))
    out = {"ckpt": str(args.ckpt), "step": ctx.ckpt_meta.get("step"), "model_config": ctx.cfg,
           "data": {"dir": str(ctx.data_dir), "manifest_sha256": _sha256_file(ctx.data_dir / "manifest.json")},
           "seed": ctx.seed, "device": ctx.device, "suites": results, "wall_s": wall,
           "args": {k: v for k, v in vars(args).items()}}
    text = json.dumps(metrics.jsonable(out), indent=2, sort_keys=True, allow_nan=False)
    for fname in ("eval.json", "metrics.json"):
        tmp = ctx.out_dir / (fname + ".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, ctx.out_dir / fname)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code (0 on success)."""
    args = build_parser().parse_args(argv)
    suites = list(SUITES) if args.suite == "all" else [s for s in args.suite.split(",") if s]
    unknown = [s for s in suites if s not in SUITES]
    if unknown:
        print(f"unknown suite(s): {', '.join(unknown)}; choose from {', '.join(SUITES)}", file=sys.stderr)
        return 2
    for p in args.parse.split(","):
        if p and p not in PARSES:
            print(f"unknown parse {p!r}; choose from {', '.join(PARSES)}", file=sys.stderr)
            return 2
    for c in args.conditions.split(","):
        if c and c not in CONDITIONS:
            print(f"unknown condition {c!r}; choose from {', '.join(CONDITIONS)}", file=sys.stderr)
            return 2
    if args.amp and args.device != "cuda":
        print("note: --amp applies on CUDA only; running fp32 on CPU")
    out_dir = resolve_out_dir(args.out)
    if out_dir != Path(args.out):
        print(f"note: {args.out} is a training run directory; writing the eval to {out_dir}")
    ctx = load_context(args.ckpt, args.data, out_dir, device=args.device, seed=args.seed, amp=args.amp)
    run_suites(ctx, suites, args)
    print(f"wrote {ctx.out_dir / 'eval.json'}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
