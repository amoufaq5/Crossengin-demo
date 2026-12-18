"""Training data streams for Stage 1.1 (owner: TRAIN).

Every loader is deterministic given its seed, yields CPU tensors in the
batch layout of INTERFACES_S11.md section 3, and has ``state_dict`` /
``load_state_dict`` so a resumed run continues with exactly the batches it
would have seen.

* ``ByteStreamLoader``     -- B contiguous byte streams over the documents
  of one wiki split (``wiki/shards/*.bin`` read with ``numpy.memmap``),
  documents joined with the 0x1E separator, titles in
  ``eval/adaptation_exclude_titles.txt`` skipped. Consecutive batches of a
  row continue where the previous one ended (overlap of one patch, the
  previous target patch becomes the next first input patch), so the core
  state can be carried (truncated BPTT).
* ``PhysicsEpisodeLoader`` -- B rows walking through simulator episodes in
  windows of ``seq_len`` steps; a row moves to its next episode (seeded
  order) when one ends and then has ``reset`` True.
* ``AlignmentLoader``      -- sentence -> fact pairs from
  ``align/alignments.jsonl`` (only split == "train" and role == "train",
  so heldout and adaptation facts never supervise the binding head) plus
  template questions built from ``eval/facts_train.jsonl`` with
  ``evalsets.TEMPLATES`` / ``COMPOSITIONS`` (any question text that occurs
  in an eval file is dropped).
* ``MixedBatcher``         -- one dict with every enabled stream per step.

Split guard (leakage rules of INTERFACES_S11.md section 9):

* the text stream of a training run reads the ``"train"`` wiki split only
  (``train_bp`` checks it) and never an adaptation title
  (``SplitGuardError`` if one slips through the filter);
* alignment sentences are kept only when ``split == "train"``,
  ``role == "train"`` and the triple (s, p, o) is in ``facts_train.jsonl``
  (this also drops symmetric facts listed in ``facts_withheld.jsonl``);
  question examples come from ``facts_train.jsonl`` only;
* the subjects of heldout and adaptation material (``marked_articles.tsv``
  and the subject column of ``facts_heldout.jsonl`` /
  ``facts_adaptation.jsonl``) are read for one purpose only: to assert that
  no training example has such a subject (``SplitGuardError``);
* ``check_data_manifest`` rejects a data directory whose manifest reports
  ``leakage_ok: false``.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

import numpy as np
import torch

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    from ..reason import Codebooks

#: Seeds of the physics dataset splits (added to the run's ``base_seed``).
PHYSICS_SPLIT_SEEDS: dict[str, int] = {"train": 1101, "val": 1102, "test": 1103}

#: Seed offsets of the loaders, added to the run seed.
LOADER_SEED_OFFSETS: dict[str, int] = {"text": 11, "phys": 22, "align": 33}

#: Eval files whose question texts may never appear as training questions.
EVAL_QUESTION_FILES = ("qa_1hop.jsonl", "qa_2hop.jsonl", "qa_unknown.jsonl", "adaptation.jsonl",
                       "edit_pairs.jsonl")

#: Document separator byte of the wiki shards.
DOC_SEPARATOR = 0x1E

#: Version of the physics npz cache layout (part of the cache key).
PHYSICS_CACHE_VERSION = 1


class SplitGuardError(AssertionError):
    """Raised when heldout or adaptation material would enter a training stream."""


# --------------------------------------------------------------------------- small helpers

def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Every JSON object of a JSONL file (empty list if the file is missing)."""
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _perm(seed: int, epoch: int, n: int) -> np.ndarray:
    """Seeded permutation of ``range(n)`` for one epoch (int64 ``[n]``)."""
    return np.random.default_rng([int(seed) & 0xFFFFFFFF, int(epoch)]).permutation(int(n))


class _PermCache:
    """Per-epoch permutations, computed on demand (a few epochs kept)."""

    def __init__(self, seed: int, n: int, keep: int = 4):
        self.seed, self.n, self.keep = int(seed), int(n), int(keep)
        self._cache: dict[int, np.ndarray] = {}

    def __call__(self, epoch: int) -> np.ndarray:
        p = self._cache.get(epoch)
        if p is None:
            if len(self._cache) >= self.keep:
                self._cache.pop(min(self._cache))
            p = self._cache[epoch] = _perm(self.seed, epoch, self.n)
        return p


def load_exclude_titles(data_dir: str | Path) -> set[str]:
    """Titles in ``<data>/eval/adaptation_exclude_titles.txt`` (empty set if missing)."""
    path = Path(data_dir) / "eval" / "adaptation_exclude_titles.txt"
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def eval_question_texts(data_dir: str | Path) -> set[str]:
    """Every "question" string of the files in ``EVAL_QUESTION_FILES``."""
    out: set[str] = set()
    for name in EVAL_QUESTION_FILES:
        for rec in _read_jsonl(Path(data_dir) / "eval" / name):
            q = rec.get("question")
            if isinstance(q, str) and q:
                out.add(q)
    return out


def guarded_subjects(data_dir: str | Path) -> set[str]:
    """QIDs of heldout and adaptation subjects (never a training subject).

    Union of the ``qid`` column of ``eval/marked_articles.tsv`` and the
    ``subject`` field of ``eval/facts_heldout.jsonl`` and
    ``eval/facts_adaptation.jsonl``. Only the subject column is used, and only
    to assert that no training example is about such a subject.
    """
    root = Path(data_dir) / "eval"
    out: set[str] = set()
    marked = root / "marked_articles.tsv"
    if marked.exists():
        lines = marked.read_text(encoding="utf-8").splitlines()
        header = lines[0].split("\t") if lines else []
        col = header.index("qid") if "qid" in header else 1
        for line in lines[1:]:
            parts = line.split("\t")
            if len(parts) > col and parts[col]:
                out.add(parts[col])
    for name in ("facts_heldout.jsonl", "facts_adaptation.jsonl"):
        for rec in _read_jsonl(root / name):
            if rec.get("subject"):
                out.add(str(rec["subject"]))
    return out


def read_train_facts(data_dir: str | Path) -> list[dict[str, Any]]:
    """Rows of ``<data>/eval/facts_train.jsonl`` (the only facts a training
    stream or the training memory bank may use).

    Raises ``SplitGuardError`` if any row's subject is a heldout or
    adaptation subject (``guarded_subjects``).
    """
    facts = _read_jsonl(Path(data_dir) / "eval" / "facts_train.jsonl")
    guard = guarded_subjects(data_dir)
    bad = sorted({str(f["subject"]) for f in facts if str(f["subject"]) in guard})
    if bad:
        raise SplitGuardError(f"facts_train.jsonl holds heldout/adaptation subjects: {bad[:5]}")
    return facts


def check_data_manifest(data_dir: str | Path) -> dict[str, Any]:
    """Read ``<data>/manifest.json`` (empty dict if missing) and raise
    ``SplitGuardError`` when it reports ``steps.leakage_ok`` False."""
    path = Path(data_dir) / "manifest.json"
    if not path.exists():
        return {}
    man = json.loads(path.read_text(encoding="utf-8") or "{}")
    steps = man.get("steps") if isinstance(man, dict) else None
    if isinstance(steps, dict) and steps.get("leakage_ok") is False:
        raise SplitGuardError(f"{path}: leakage_ok is false; refusing to train on this data")
    return man if isinstance(man, dict) else {}


# --------------------------------------------------------------------------- text

class ByteStreamLoader:
    """B contiguous byte streams over one wiki split.

    Row b walks a seeded permutation of the split's documents (adaptation
    titles excluded), starting at position ``b * n_docs // B``; each document
    contributes its bytes followed by 0x1E. When a row exhausts the
    permutation it re-permutes with the next epoch seed and continues
    (no reset). ``reset`` is True only for every row of the first batch
    (and after ``load_state_dict`` of a fresh state).

    Per batch a row emits ``(T+1)*P`` bytes and advances by ``T*P`` bytes,
    so the last patch of one batch is the first patch of the next.
    """

    def __init__(self, data_dir: str | Path, split: str, batch_size: int, seq_patches: int,
                 patch_bytes: int, seed: int, exclude_titles: set[str] | None = None):
        """Open the split's shards (memmap) and build the document table from
        ``wiki/index.jsonl``. ``exclude_titles`` defaults to
        ``load_exclude_titles(data_dir)``."""
        if batch_size < 1 or seq_patches < 1 or patch_bytes < 1:
            raise ValueError("batch_size, seq_patches and patch_bytes must be >= 1")
        self.data_dir = Path(data_dir)
        self.split = str(split)
        self.B, self.T, self.P = int(batch_size), int(seq_patches), int(patch_bytes)
        self.seed = int(seed)
        self.exclude_titles = load_exclude_titles(data_dir) if exclude_titles is None else set(exclude_titles)
        wiki = self.data_dir / "wiki"
        docs: list[tuple[str, int, int]] = []          # (shard, offset, length)
        self.titles: list[str] = []
        self.n_excluded = 0
        for rec in _read_jsonl(wiki / "index.jsonl"):
            if rec.get("split") != self.split:
                continue
            if rec.get("title") in self.exclude_titles:
                self.n_excluded += 1
                continue
            docs.append((str(rec["shard"]), int(rec["offset"]), int(rec["length"])))
            self.titles.append(str(rec.get("title", "")))
        if not docs:
            raise ValueError(f"no documents of split {self.split!r} in {wiki / 'index.jsonl'}")
        bad = set(self.titles) & self.exclude_titles
        if bad:  # cannot happen after the filter above; kept as the split guard
            raise SplitGuardError(f"excluded titles in the {self.split!r} stream: {sorted(bad)[:5]}")
        self._maps: dict[str, np.memmap] = {}
        for shard in sorted({d[0] for d in docs}):
            path = wiki / "shards" / shard
            if path.stat().st_size == 0:
                self._maps[shard] = np.zeros(0, dtype=np.uint8)  # type: ignore[assignment]
            else:
                self._maps[shard] = np.memmap(path, dtype=np.uint8, mode="r")
        self.docs = docs
        self.n_docs = len(docs)
        self._perms = _PermCache(self.seed, self.n_docs)
        self._init_rows()

    # -- state
    def _init_rows(self) -> None:
        """Fresh state: row b at document index ``b * n_docs // B`` of epoch 0."""
        self.rows = [{"epoch": 0, "done": 0, "byte": 0} for _ in range(self.B)]
        self.batches = 0

    def _start(self, b: int) -> int:
        """Start position of row b in every epoch's permutation."""
        return b * self.n_docs // self.B

    def _doc_index(self, row: Mapping[str, int], b: int) -> int:
        """Index into ``self.docs`` of row b's current document."""
        perm = self._perms(int(row["epoch"]))
        return int(perm[(self._start(b) + int(row["done"])) % self.n_docs])

    def _doc_bytes(self, i: int) -> np.ndarray:
        """Bytes of document i followed by 0x1E (uint8, length + 1)."""
        shard, off, length = self.docs[i]
        body = np.asarray(self._maps[shard][off:off + length], dtype=np.uint8)
        return np.concatenate([body, np.array([DOC_SEPARATOR], dtype=np.uint8)])

    def _next_doc(self, row: dict[str, int]) -> dict[str, int]:
        """Row state at the start of its next document (next epoch after the last)."""
        row = dict(row)
        row["byte"] = 0
        row["done"] += 1
        if row["done"] >= self.n_docs:
            row["done"] = 0
            row["epoch"] += 1
        return row

    def _read(self, b: int, n: int) -> np.ndarray:
        """The next ``n`` bytes of row b from its position (state unchanged)."""
        row = dict(self.rows[b])
        out = np.empty(n, dtype=np.uint8)
        got = 0
        while got < n:
            doc = self._doc_bytes(self._doc_index(row, b))
            k = min(len(doc) - row["byte"], n - got)
            out[got:got + k] = doc[row["byte"]:row["byte"] + k]
            got += k
            row["byte"] += k
            if row["byte"] >= len(doc):
                row = self._next_doc(row)
        return out

    def _advance(self, b: int, n: int) -> None:
        """Move row b ``n`` bytes on (documents count length + 1 separator)."""
        row = dict(self.rows[b])
        while n > 0:
            size = self.docs[self._doc_index(row, b)][2] + 1
            k = min(size - row["byte"], n)
            row["byte"] += k
            n -= k
            if row["byte"] >= size:
                row = self._next_doc(row)
        self.rows[b] = row

    # -- API
    def next_batch(self) -> dict[str, torch.Tensor]:
        """{"bytes": long ``[B, (T+1)*P]`` (T = seq_patches, P = patch_bytes),
        "reset": bool ``[B]``}."""
        n = (self.T + 1) * self.P
        adv = self.T * self.P
        arr = np.stack([self._read(b, n) for b in range(self.B)])
        for b in range(self.B):
            self._advance(b, adv)
        reset = torch.full((self.B,), self.batches == 0, dtype=torch.bool)
        self.batches += 1
        return {"bytes": torch.from_numpy(arr.astype(np.int64)), "reset": reset}

    def __iter__(self) -> Iterator[dict[str, torch.Tensor]]:
        """Endless iterator over ``next_batch``."""
        while True:
            yield self.next_batch()

    @property
    def n_bytes(self) -> int:
        """Bytes in the split after exclusions (separators included)."""
        return int(sum(d[2] + 1 for d in self.docs))

    def state_dict(self) -> dict[str, Any]:
        """Positions, epochs and seeds of every row (JSON-serialisable)."""
        return {"kind": "bytes", "split": self.split, "seed": self.seed, "batch_size": self.B,
                "seq_patches": self.T, "patch_bytes": self.P, "n_docs": self.n_docs,
                "batches": int(self.batches), "rows": [dict(r) for r in self.rows]}

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        """Restore ``state_dict`` output."""
        for key, mine in (("split", self.split), ("batch_size", self.B), ("patch_bytes", self.P),
                          ("n_docs", self.n_docs), ("seed", self.seed)):
            if state.get(key) != mine:
                raise ValueError(f"ByteStreamLoader state has {key}={state.get(key)!r}, loader has {mine!r}")
        rows = state["rows"]
        if len(rows) != self.B:
            raise ValueError("ByteStreamLoader state has a different number of rows")
        self.rows = [{"epoch": int(r["epoch"]), "done": int(r["done"]), "byte": int(r["byte"])} for r in rows]
        self.batches = int(state.get("batches", 0))


# --------------------------------------------------------------------------- physics

def _physics_cache_key(split: str, n_episodes: int, steps: int, action_prob: float, base_seed: int,
                       ranges: Mapping[str, Any] | None) -> str:
    """First 12 hex chars of sha256 over the JSON of the generation arguments."""
    args = {"split": split, "n_episodes": int(n_episodes), "steps": int(steps),
            "action_prob": float(action_prob), "base_seed": int(base_seed),
            "seed": int(base_seed) + PHYSICS_SPLIT_SEEDS[split],
            "ranges": {k: list(v) if isinstance(v, (tuple, list)) else v for k, v in sorted((ranges or {}).items())},
            "version": PHYSICS_CACHE_VERSION}
    return hashlib.sha256(json.dumps(args, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def load_physics_split(split: str, n_episodes: int, steps: int, cache_dir: str | Path | None,
                       action_prob: float = 0.1, base_seed: int = 0,
                       ranges: Mapping[str, Any] | None = None) -> dict[str, np.ndarray]:
    """Arrays of ``ucm.sim.generate_dataset(n_episodes, steps,
    seed=base_seed + PHYSICS_SPLIT_SEEDS[split], action_prob, ranges=ranges)``.

    Cached as ``<cache_dir>/physics_<split>_<sha12>.npz`` where sha12 is the
    first 12 hex chars of sha256 over the JSON of the arguments; a cache hit
    is returned without simulating. ``cache_dir`` None disables the cache.
    The npz is written atomically (temporary file, then ``os.replace``).
    """
    if split not in PHYSICS_SPLIT_SEEDS:
        raise ValueError(f"unknown physics split {split!r}; expected one of {sorted(PHYSICS_SPLIT_SEEDS)}")
    path = None
    if cache_dir is not None:
        key = _physics_cache_key(split, n_episodes, steps, action_prob, base_seed, ranges)
        path = Path(cache_dir) / f"physics_{split}_{key}.npz"
        if path.exists():
            with np.load(path, allow_pickle=False) as z:
                return {k: z[k] for k in z.files}
    from ..sim.physics2d import generate_dataset

    arrays = generate_dataset(int(n_episodes), int(steps), seed=int(base_seed) + PHYSICS_SPLIT_SEEDS[split],
                              action_prob=float(action_prob), ranges=ranges)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".npz")
        try:
            with os.fdopen(fd, "wb") as f:
                np.savez(f, **arrays)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
    return arrays


def physics_value_targets(obs: np.ndarray, width: np.ndarray, height: np.ndarray,
                          gamma: float) -> np.ndarray:
    """Value targets in m for every step of every episode.

    obs ``[E, T+1, N, 4]``; reward r_t = -||pos of ball 0 at t - box centre||
    (m, centre = (width/2, height/2)); target
    ``V_t = (1 - gamma) * sum_{k>=0} gamma^k r_{t+1+k}`` summed to the episode
    end (no bootstrap), shape ``[E, T]`` float32.
    """
    obs = np.asarray(obs, dtype=np.float64)
    E, T1 = obs.shape[:2]
    T = T1 - 1
    cx = np.asarray(width, dtype=np.float64).reshape(E, 1) / 2.0
    cy = np.asarray(height, dtype=np.float64).reshape(E, 1) / 2.0
    r = -np.sqrt((obs[:, :, 0, 0] - cx) ** 2 + (obs[:, :, 0, 1] - cy) ** 2)      # [E, T+1] m
    g = float(gamma)
    G = np.zeros((E, T), dtype=np.float64)
    acc = np.zeros(E, dtype=np.float64)
    for t in range(T - 1, -1, -1):
        acc = r[:, t + 1] + g * acc
        G[:, t] = acc
    return ((1.0 - g) * G).astype(np.float32)


class PhysicsEpisodeLoader:
    """B rows of physics windows of ``seq_len`` steps (see module docstring).

    Requires ``steps % seq_len == 0`` for the episodes in ``arrays`` so no
    window crosses an episode end (``valid`` is then all True).

    Row b walks a seeded permutation of the episodes (new permutation every
    epoch), starting at position ``b * E // B``; window w of an episode
    covers obs ``[w*T, (w+1)*T]`` (T+1 observations) and actions
    ``[w*T, (w+1)*T)``. ``reset`` is True on window 0 of every episode.
    """

    def __init__(self, arrays: Mapping[str, np.ndarray], batch_size: int, seq_len: int, seed: int,
                 value_gamma: float, max_balls: int | None = None):
        """Precompute value targets; seeded episode order per row.

        ``max_balls`` pads the ball axis to N (default: the arrays' N)."""
        obs = np.asarray(arrays["obs"])
        E, T1, n_arr = obs.shape[:3]
        steps = T1 - 1
        if batch_size < 1 or seq_len < 1:
            raise ValueError("batch_size and seq_len must be >= 1")
        if steps % seq_len:
            raise ValueError(f"episode steps {steps} must be a multiple of seq_len {seq_len}")
        N = n_arr if max_balls is None else int(max_balls)
        if N < n_arr:
            raise ValueError(f"max_balls {N} < balls in the data {n_arr}")
        pad = N - n_arr

        def padn(a: np.ndarray, axis: int) -> np.ndarray:
            if not pad:
                return a
            widths = [(0, 0)] * a.ndim
            widths[axis] = (0, pad)
            return np.pad(a, widths)

        self.B, self.T, self.seed = int(batch_size), int(seq_len), int(seed)
        self.E, self.N, self.steps = int(E), int(N), int(steps)
        self.windows = steps // seq_len
        self.obs = padn(obs.astype(np.float32), 2)                                   # [E, S+1, N, 4]
        self.mask = padn(np.asarray(arrays["mask"], dtype=bool), 1)                  # [E, N]
        self.actions = np.asarray(arrays["actions"], dtype=np.float32)               # [E, S, 3]
        self.radius = padn(np.asarray(arrays["radius"], dtype=np.float32), 1)
        self.mass = padn(np.asarray(arrays["mass"], dtype=np.float32), 1)
        self.box = np.stack([np.asarray(arrays["width"]), np.asarray(arrays["height"])], -1).astype(np.float32)
        self.scalars = {k: np.asarray(arrays[k], dtype=np.float32)
                        for k in ("gravity", "restitution", "friction", "dt")}
        self.value = physics_value_targets(obs, arrays["width"], arrays["height"], value_gamma)  # [E, S]
        self.value_gamma = float(value_gamma)
        self._perms = _PermCache(self.seed, self.E)
        self.rows = [{"epoch": 0, "done": 0, "window": 0} for _ in range(self.B)]
        self.batches = 0

    def _episode(self, b: int, row: Mapping[str, int]) -> int:
        """Episode index of row b's current position."""
        return int(self._perms(int(row["epoch"]))[(b * self.E // self.B + int(row["done"])) % self.E])

    def next_batch(self) -> dict[str, Any]:
        """{"obs": float32 ``[B, T+1, N, 4]``, "mask": bool ``[B, N]``,
        "actions": float32 ``[B, T, 3]``, "params": {"radius" [B, N],
        "mass" [B, N], "box" [B, 2], "gravity" [B], "restitution" [B],
        "friction" [B], "dt" [B]}, "value_target": float32 ``[B, T]``,
        "valid": bool ``[B, T]``, "reset": bool ``[B]``}."""
        T = self.T
        eps, starts, reset = [], [], []
        for b, row in enumerate(self.rows):
            eps.append(self._episode(b, row))
            starts.append(int(row["window"]) * T)
            reset.append(int(row["window"]) == 0)
            row["window"] += 1
            if row["window"] >= self.windows:
                row["window"] = 0
                row["done"] += 1
                if row["done"] >= self.E:
                    row["done"] = 0
                    row["epoch"] += 1
        self.batches += 1
        e = np.asarray(eps, dtype=np.int64)
        obs = np.stack([self.obs[i, s:s + T + 1] for i, s in zip(eps, starts)])
        act = np.stack([self.actions[i, s:s + T] for i, s in zip(eps, starts)])
        val = np.stack([self.value[i, s:s + T] for i, s in zip(eps, starts)])
        t = torch.from_numpy
        return {
            "obs": t(obs.copy()), "mask": t(self.mask[e].copy()), "actions": t(act.copy()),
            "params": {"radius": t(self.radius[e].copy()), "mass": t(self.mass[e].copy()),
                       "box": t(self.box[e].copy()),
                       **{k: t(v[e].copy()) for k, v in self.scalars.items()}},
            "value_target": t(val.copy()),
            "valid": torch.ones(self.B, T, dtype=torch.bool),
            "reset": torch.tensor(reset, dtype=torch.bool),
            "episode": torch.from_numpy(e.copy()),
        }

    def state_dict(self) -> dict[str, Any]:
        """Row positions and orders (JSON-serialisable)."""
        return {"kind": "phys", "seed": self.seed, "batch_size": self.B, "seq_len": self.T,
                "episodes": self.E, "steps": self.steps, "batches": int(self.batches),
                "rows": [dict(r) for r in self.rows]}

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        """Restore ``state_dict`` output."""
        for key, mine in (("seed", self.seed), ("batch_size", self.B), ("seq_len", self.T),
                          ("episodes", self.E), ("steps", self.steps)):
            if state.get(key) != mine:
                raise ValueError(f"PhysicsEpisodeLoader state has {key}={state.get(key)!r}, loader has {mine!r}")
        self.rows = [{"epoch": int(r["epoch"]), "done": int(r["done"]), "window": int(r["window"])}
                     for r in state["rows"]]
        self.batches = int(state.get("batches", 0))


# --------------------------------------------------------------------------- alignment

class AlignmentLoader:
    """Sentence / question -> (s, r1..rR, o) code targets for the binding head.

    Example kinds and targets (codes from ``ucm.reason``):
      "sentence"  (alignment record): s, r1 = property, r2.. =
                  NO_RELATION, o = object; o_mask 1; fact_code =
                  reason.fact_code(s, p, o); fact_mask 1.
      "question1" (TEMPLATES over facts_train): s, r1 = p, r2.. =
                  NO_RELATION, o = one object (seeded choice), o_mask 0
                  (the question does not contain it); fact_mask 0.
      "question2" (COMPOSITIONS over facts_train, both hops in facts_train):
                  s, r1 = p1, r2 = p2, o_mask 0, fact_mask 0.
    A batch draws question examples with probability ``question_ratio``.
    Texts are cut to ``max_bytes`` bytes and patched with
    ``ucm.model.encoders.bytes_to_patches``. A sentence whose subject or
    object mention (``subject_span`` / ``object_span``, character offsets)
    ends past ``max_bytes`` UTF-8 bytes, or, without spans, a sentence
    longer than ``max_bytes`` bytes, is dropped: its targets would name an
    entity that is not in the model's input (counted in
    ``stats["align_dropped_truncated"]``). Questions longer than
    ``max_bytes`` are dropped the same way (``questions_dropped_truncated``).

    Sampling: row j of batch i is a question when
    ``default_rng([seed, i]).random(B)[j] < question_ratio``; sentences and
    questions are each drawn in order from their own seeded per-epoch
    permutation, so the state is three counters.
    """

    def __init__(self, data_dir: str | Path, codebooks: "Codebooks", batch_size: int, patch_bytes: int,
                 max_bytes: int, seed: int, question_ratio: float = 0.5, relation_slots: int = 2):
        """Load and filter the records, build the question pool, fix the
        seeded sampling order."""
        from ..data.evalsets import COMPOSITIONS, TEMPLATES
        from ..reason import NO_RELATION, entity_label

        if batch_size < 1 or relation_slots < 1:
            raise ValueError("batch_size and relation_slots must be >= 1")
        if not 0.0 <= question_ratio <= 1.0:
            raise ValueError("question_ratio must be in [0, 1]")
        self.data_dir = Path(data_dir)
        self.cb = codebooks
        self.B, self.P, self.max_bytes = int(batch_size), int(patch_bytes), int(max_bytes)
        self.seed, self.R = int(seed), int(relation_slots)
        self.question_ratio = float(question_ratio)
        self._no_rel = NO_RELATION
        self._entity_label = entity_label
        rng = np.random.default_rng([self.seed & 0xFFFFFFFF, 7])

        facts = read_train_facts(self.data_dir)
        triples = {(str(f["subject"]), str(f["property"]), str(f["object"])) for f in facts}
        guard = guarded_subjects(self.data_dir)
        banned_q = eval_question_texts(self.data_dir)
        self.stats: dict[str, int] = {}

        # sentences: split == role == "train" and the triple is a train fact
        sents: list[dict[str, Any]] = []
        seen_sent: set[tuple[str, str, str, str]] = set()
        n_rec = n_split = n_fact = n_trunc = 0

        def fits(rec: Mapping[str, Any]) -> bool:
            """Every mention the targets rely on lies inside the first max_bytes bytes."""
            text = str(rec["sentence"])
            spans = [rec.get(k) for k in ("subject_span", "object_span")]
            if all(isinstance(sp, (list, tuple)) and len(sp) == 2 for sp in spans):
                return all(len(text[: int(sp[1])].encode("utf-8")) <= self.max_bytes for sp in spans)
            return len(text.encode("utf-8")) <= self.max_bytes
        for rec in _read_jsonl(self.data_dir / "align" / "alignments.jsonl"):
            n_rec += 1
            if rec.get("split") != "train" or rec.get("role") != "train":
                n_split += 1
                continue
            trip = (str(rec["subject"]), str(rec["property"]), str(rec["object"]))
            if trip not in triples:
                n_fact += 1
                continue
            if not fits(rec):
                n_trunc += 1
                continue
            key = (rec["sentence"],) + trip
            if key in seen_sent:
                continue
            seen_sent.add(key)
            sents.append({"kind": "sentence", "text": rec["sentence"], "s": trip[0],
                          "rels": [trip[1]], "o": trip[2]})
        self.stats.update(align_records=n_rec, align_dropped_split=n_split, align_dropped_not_train_fact=n_fact,
                          align_dropped_truncated=n_trunc)

        # questions over facts_train
        by_sp: dict[tuple[str, str], list[str]] = {}
        label: dict[str, str] = {}
        for f in facts:
            s, p, o = str(f["subject"]), str(f["property"]), str(f["object"])
            by_sp.setdefault((s, p), []).append(o)
            if f.get("subject_label") and s not in label:
                label[s] = str(f["subject_label"])
        questions: list[dict[str, Any]] = []
        seen_q: set[str] = set()
        n_banned = 0

        n_q_trunc = 0

        def add_q(ex: dict[str, Any]) -> None:
            nonlocal n_banned, n_q_trunc
            if ex["text"] in banned_q:
                n_banned += 1
                return
            if len(ex["text"].encode("utf-8")) > self.max_bytes:
                n_q_trunc += 1
                return
            if ex["text"] in seen_q:
                return
            seen_q.add(ex["text"])
            questions.append(ex)

        for (s, p) in sorted(by_sp):
            if p not in TEMPLATES or not label.get(s):
                continue
            objs = sorted(set(by_sp[(s, p)]))
            add_q({"kind": "question1", "text": TEMPLATES[p].format(s=label[s]), "s": s, "rels": [p],
                   "o": objs[int(rng.integers(len(objs)))]})
        if self.R >= 2:
            for s in sorted({sp[0] for sp in by_sp}):
                if not label.get(s):
                    continue
                for p1, p2, tpl in COMPOSITIONS:
                    finals = sorted({o for x in by_sp.get((s, p1), []) if x.startswith("Q")
                                     for o in by_sp.get((x, p2), [])})
                    if not finals:
                        continue
                    add_q({"kind": "question2", "text": tpl.format(s=label[s]), "s": s, "rels": [p1, p2],
                           "o": finals[int(rng.integers(len(finals)))]})
        self.stats.update(questions=len(questions), questions_dropped_eval_text=n_banned,
                          questions_dropped_truncated=n_q_trunc, sentences=len(sents))

        # split guard: no heldout / adaptation subject, no eval question text
        bad = sorted({ex["s"] for ex in sents + questions if ex["s"] in guard})
        if bad:
            raise SplitGuardError(f"heldout/adaptation subjects in the align stream: {bad[:5]}")
        if any(ex["text"] in banned_q for ex in questions):  # pragma: no cover - filtered above
            raise SplitGuardError("eval question text in the align stream")
        if not sents and not questions:
            raise ValueError(f"no alignment sentences or questions under {self.data_dir}")
        self.sentences, self.questions = sents, questions
        self._sperm = _PermCache(self.seed + 1, max(1, len(sents)))
        self._qperm = _PermCache(self.seed + 2, max(1, len(questions)))
        self.batches = 0
        self.sent_pos = 0
        self.q_pos = 0

    def __len__(self) -> int:
        """Number of distinct examples (sentences + questions)."""
        return len(self.sentences) + len(self.questions)

    def _code(self, book: str, label: str) -> torch.Tensor:
        """Codebook vector ``[K]``, float32 (book "e" entity, "r" relation).

        Not cached here: the codebook caches every vector itself (a bipolar
        one as packed bits, 1 bit per element) and ``get`` decodes exactly the
        float32 +1/-1 vector. A float32 cache here held about 5 KB per entity
        label the pools reach (about 1.3 GB at the study size; PREREG.md
        Amendment 3, A3.3) for the same values."""
        return (self.cb.entity if book == "e" else self.cb.relation).get(label).float()

    def _codes_of(self, book: str, labels: list[str]) -> torch.Tensor:
        """``torch.stack([self._code(book, l) for l in labels])``, ``[len, K]``
        float32: the same values, filled row by row by ``Codebook.get_many``
        (one decode of the batch's packed rows, no per-row tensors)."""
        return (self.cb.entity if book == "e" else self.cb.relation).get_many(labels)

    def _draw(self, question: bool) -> dict[str, Any]:
        """Next example of one pool (falls back to the other pool when empty)."""
        if question and not self.questions:
            question = False
        if not question and not self.sentences:
            question = True
        if question:
            n = len(self.questions)
            ex = self.questions[int(self._qperm(self.q_pos // n)[self.q_pos % n])]
            self.q_pos += 1
        else:
            n = len(self.sentences)
            ex = self.sentences[int(self._sperm(self.sent_pos // n)[self.sent_pos % n])]
            self.sent_pos += 1
        return ex

    def next_batch(self) -> dict[str, Any]:
        """{"patches": long ``[B, Ta, P]``, "n_patches": long ``[B]``,
        "s_code", "r1_code", ..., "rR_code", "o_code": float32 ``[B, K]``,
        "o_mask": float32 ``[B]``, "fact_code": float32 ``[B, K]``,
        "fact_mask": float32 ``[B]``, "kind": list[str]}."""
        from ..model.encoders import bytes_to_patches
        from ..reason import fact_code

        u = np.random.default_rng([self.seed & 0xFFFFFFFF, self.batches]).random(self.B)
        exs = [self._draw(bool(x < self.question_ratio)) for x in u]
        self.batches += 1
        patches, n = bytes_to_patches([ex["text"] for ex in exs], self.P, self.max_bytes)
        K = self.cb.dim
        out: dict[str, Any] = {"patches": patches, "n_patches": n}
        out["s_code"] = self._codes_of("e", [self._entity_label(ex["s"]) for ex in exs])
        for j in range(self.R):
            out[f"r{j + 1}_code"] = self._codes_of(
                "r", [ex["rels"][j] if j < len(ex["rels"]) else self._no_rel for ex in exs])
        out["o_code"] = self._codes_of("e", [self._entity_label(ex["o"]) for ex in exs])
        is_sent = [ex["kind"] == "sentence" for ex in exs]
        out["o_mask"] = torch.tensor(is_sent, dtype=torch.float32)
        fc = torch.zeros(len(exs), K)
        for i, ex in enumerate(exs):
            if is_sent[i]:
                fc[i] = fact_code(self.cb, ex["s"], ex["rels"][0], ex["o"]).float()
        out["fact_code"] = fc
        out["fact_mask"] = torch.tensor(is_sent, dtype=torch.float32)
        out["kind"] = [ex["kind"] for ex in exs]
        return out

    def state_dict(self) -> dict[str, Any]:
        """Sampling position and seed (JSON-serialisable)."""
        return {"kind": "align", "seed": self.seed, "batch_size": self.B, "n_sentences": len(self.sentences),
                "n_questions": len(self.questions), "batches": int(self.batches),
                "sent_pos": int(self.sent_pos), "q_pos": int(self.q_pos)}

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        """Restore ``state_dict`` output."""
        for key, mine in (("seed", self.seed), ("batch_size", self.B), ("n_sentences", len(self.sentences)),
                          ("n_questions", len(self.questions))):
            if state.get(key) != mine:
                raise ValueError(f"AlignmentLoader state has {key}={state.get(key)!r}, loader has {mine!r}")
        self.batches = int(state["batches"])
        self.sent_pos = int(state["sent_pos"])
        self.q_pos = int(state["q_pos"])


# --------------------------------------------------------------------------- mixing

class MixedBatcher:
    """Combines the enabled loaders into one batch dict per step.

    Any loader may be None (stream disabled). ``next_batch`` returns
    {"text": ..., "phys": ..., "align": ...} with only the enabled keys.
    """

    def __init__(self, text: ByteStreamLoader | None = None, phys: PhysicsEpisodeLoader | None = None,
                 align: AlignmentLoader | None = None):
        """Store the loaders."""
        self.loaders: dict[str, Any] = {k: v for k, v in (("text", text), ("phys", phys), ("align", align))
                                        if v is not None}
        if not self.loaders:
            raise ValueError("MixedBatcher needs at least one loader")
        self.batches = 0

    def next_batch(self) -> dict[str, Any]:
        """One mixed batch (CPU tensors)."""
        self.batches += 1
        return {k: ld.next_batch() for k, ld in self.loaders.items()}

    def state_dict(self) -> dict[str, Any]:
        """{"text": ..., "phys": ..., "align": ...} of the enabled loaders."""
        out: dict[str, Any] = {k: ld.state_dict() for k, ld in self.loaders.items()}
        out["batches"] = int(self.batches)
        return out

    def load_state_dict(self, state: Mapping[str, Any]) -> None:
        """Restore ``state_dict`` output."""
        missing = sorted(set(self.loaders) - set(state))
        extra = sorted(set(state) - set(self.loaders) - {"batches"})
        if missing or extra:
            raise ValueError(f"MixedBatcher state streams differ: missing {missing}, extra {extra}")
        for k, ld in self.loaders.items():
            ld.load_state_dict(state[k])
        self.batches = int(state.get("batches", 0))


def batch_to_device(batch: Mapping[str, Any], device: torch.device | str, non_blocking: bool = False) -> dict[str, Any]:
    """Recursively move every tensor in ``batch`` to ``device`` (lists of
    strings and other values are kept)."""
    def move(v: Any) -> Any:
        if isinstance(v, torch.Tensor):
            return v.to(device, non_blocking=non_blocking)
        if isinstance(v, Mapping):
            return {k: move(x) for k, x in v.items()}
        return v
    return {k: move(v) for k, v in batch.items()}


def split_batch_rows(batch: Mapping[str, Any], rows: Sequence[int]) -> dict[str, Any]:
    """Select rows of every tensor with a leading batch axis (for tests and
    for gradient accumulation).

    ``batch`` is either a mixed batch ({"text": {...}, ...}) or one stream's
    dict; tensors with ndim >= 1 and lists are indexed on axis 0 (0-d
    tensors and other values are kept).
    """
    idx = torch.as_tensor(list(rows), dtype=torch.long)
    ids = [int(i) for i in rows]

    def sel(v: Any) -> Any:
        if isinstance(v, torch.Tensor):
            return v.index_select(0, idx.to(v.device)) if v.dim() >= 1 else v
        if isinstance(v, Mapping):
            return {k: sel(x) for k, x in v.items()}
        if isinstance(v, list):
            return [v[i] for i in ids]
        return v
    return {k: sel(v) for k, v in batch.items()}
