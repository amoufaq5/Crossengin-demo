"""Editable associative memory carrying CrossEngin's evidence model.

Each entry pairs a key code with a value code (hypervectors, see ``ucm.hv``)
and carries the provenance / belief metadata of a CrossEngin atom:

* Beta belief as integer milli pseudo-counts (alpha, beta), prior (1.0, 1.0)
  -- src/kg/atom_store.nova:39-113.
* Source authority tier A/B/C with evidence increments 3.0 / 1.5 / 0.6
  -- src/learning/source_authority.nova:25-46.
* Evidence grade (FORMAL pins the belief; others weight observations)
  -- src/kg/atom_store.nova:232-238, 506-527.
* Licence code (UNKNOWN / PROPRIETARY are not clean)
  -- src/kg/atom_store.nova:240-246, src/kg/licenses.nova:64-73.
* Promotion state CANDIDATE / PROMOTED / QUARANTINED / CONTESTED / REJECTED
  -- src/learning/promotion.nova:15-29, 178-195.
* "Learned enough" strength/mean thresholds
  -- src/learning/confidence_thresholds.nova:28-53.
* Retraction cascading through ``derived_from`` with an audit log
  -- retraction log modelled on src/kg/atom_store.nova:593-668.

Arithmetic on alpha/beta is integer milli (1.0 == 1000) exactly as in NOVA, so
``mean_milli`` matches ``bel_mean`` bit for bit. Float accessors (``alpha``,
``beta``, ``mean``, ``strength``) divide by 1000.

Storage tiers:
* codes: a growable numpy memmap on disk -- packed bits for bipolar
  memories, float16 for real memories (``path=None`` keeps plain numpy
  arrays in RAM instead). Real memories also keep a float32 RAM cache (one
  row per slot). Bipolar memories keep no other copy (PREREG.md Amendment
  3): their codes are exactly +1/-1, so every accessor decodes the packed
  rows (``hv.unpack_bits``) to the identical float32 codes the float32 cache
  of before held, at 1/32 of its RAM. Every accessor (``get``, ``read``,
  ``history``) returns float32 codes as before; ``codes`` returns the codes
  of many entries at once (int8 +1/-1 for bipolar, float32 for real) for
  ``MemoryBank.from_memory``.
* metadata, history, evidence log, retraction log: sqlite3 (``meta.sqlite``
  in the memory directory, or ``:memory:`` when ``path=None``), mirrored by an
  in-RAM dict for fast reads. An in-RAM memory keeps its entries' metadata in
  that dict only (an ``entries`` table is read back only when an on-disk
  memory is reopened); its history, evidence and retraction logs stay in
  sqlite.

Crash safety: every mutation is one sqlite transaction, committed before the
method returns, so a process that dies without ``close()`` reopens with every
completed mutation. Codes are copy-on-write: new or changed codes go to a slot
that no committed entry references, the memmaps are flushed, and only then
does the sqlite transaction that points the entry at the new slot commit; the
old slot is zeroed after the commit. A crash at any point therefore leaves
the committed metadata pointing at the codes it describes. Rows that no
committed entry references (left by a crash between the code write and the
commit, or between the commit and the zeroing) are zeroed when the memory is
reopened. If a mutation raises, the sqlite transaction is rolled back and the
in-RAM state restored, so a call that raises changes nothing.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import heapq
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import numpy as np
import torch

from . import hv

# ---- belief constants (src/kg/atom_store.nova:39-41, node_pool_manager.nova:35)
FP_SCALE = 1000            # milli fixed point: 1.0 == 1000
BEL_PRIOR = 1000           # uniform prior alpha0 = beta0 = 1.0   (atom_store.nova:40)
BEL_FORMAL_PIN = 999000    # FORMAL pin -> mean ~0.999           (atom_store.nova:41)

# ---- source authority tiers (src/learning/source_authority.nova:26-28)
TIER_A = 1                 # user / primary references
TIER_B = 2                 # established encyclopedias
TIER_C = 3                 # everything else (default for unknown sources)
_TIER_NAMES = {TIER_A: "A", TIER_B: "B", TIER_C: "C"}

# ---- evidence grades (src/kg/atom_store.nova:233-238)
GRADE_UNKNOWN = 0
GRADE_FORMAL = 1           # machine-checkable proof; requires proof_ref
GRADE_EMPIRICAL_STRONG = 2
GRADE_EMPIRICAL_WEAK = 3
GRADE_TESTIMONIAL = 4
GRADE_CONTESTED = 5
_GRADE_NAMES = {GRADE_UNKNOWN: "unknown", GRADE_FORMAL: "formal",
                GRADE_EMPIRICAL_STRONG: "empirical_strong", GRADE_EMPIRICAL_WEAK: "empirical_weak",
                GRADE_TESTIMONIAL: "testimonial", GRADE_CONTESTED: "contested"}

# ---- licence codes (src/kg/atom_store.nova:242-246)
LICENSE_UNKNOWN = 0        # unresolved -> not commercial-clean
LICENSE_OWNER = 1          # user-taught
LICENSE_OPEN = 2           # public domain / permissive
LICENSE_CC_BY_SA = 3       # attribution + share-alike
LICENSE_PROPRIETARY = 4    # encumbered -> not commercial-clean
_LICENSE_NAMES = {LICENSE_UNKNOWN: "unknown", LICENSE_OWNER: "owner", LICENSE_OPEN: "open",
                  LICENSE_CC_BY_SA: "cc_by_sa", LICENSE_PROPRIETARY: "proprietary"}

# ---- promotion states (src/learning/promotion.nova:16-20)
STATE_UNGOVERNED = -1      # no cand_state recorded: trusted-usable (promotion.nova:186-192)
STATE_CANDIDATE = 0
STATE_PROMOTED = 1
STATE_QUARANTINED = 2
STATE_CONTESTED = 3
STATE_REJECTED = 4
_STATE_NAMES = {STATE_UNGOVERNED: "ungoverned", STATE_CANDIDATE: "candidate",
                STATE_PROMOTED: "promoted", STATE_QUARANTINED: "quarantined",
                STATE_CONTESTED: "contested", STATE_REJECTED: "rejected"}

# ---- promotion / conflict thresholds (promotion.nova:32-33, source_authority.nova:208-218)
CAND_STRONG_CORROBORATION = 2   # independent sources for EMPIRICAL_STRONG
CAND_HIGH_CONF = 800            # milli mean above which an entry is protected
HARD_CONFLICT_STRENGTH = 20000  # milli alpha+beta of a hard-conflict loser
HARD_CONFLICT_MEAN = 800        # milli mean of a hard-conflict loser

# ---- "learned enough" thresholds (src/learning/confidence_thresholds.nova:29-32)
CT_LOW_STRENGTH = 12000    # alpha+beta >= 12
CT_LOW_MEAN = 750          # mean >= 0.75
CT_HIGH_STRENGTH = 20000   # alpha+beta >= 20
CT_HIGH_MEAN = 850         # mean >= 0.85

PROOF_NONE = -1            # PROV_NONE (atom_store.nova:229)


def tier_weight(tier: int) -> int:
    """Evidence weight (milli) of a source tier (source_authority.nova:35-39)."""
    if tier == TIER_A:
        return 1000
    if tier == TIER_B:
        return 500
    return 200


def tier_increment(tier: int) -> int:
    """Alpha/beta increment (milli) for one observation from ``tier``
    (source_authority.nova:42-46; = weight x 3)."""
    if tier == TIER_A:
        return 3000
    if tier == TIER_B:
        return 1500
    return 600


def grade_weight(grade: int) -> int:
    """Observation weight (milli) of an evidence grade (atom_store.nova:508-514).

    FORMAL is pinned rather than accumulated, so it has no entry here and
    falls through to the GRADE_UNKNOWN weight like in NOVA.
    """
    if grade == GRADE_EMPIRICAL_STRONG:
        return 1000
    if grade == GRADE_EMPIRICAL_WEAK:
        return 400
    if grade == GRADE_TESTIMONIAL:
        return 250
    if grade == GRADE_CONTESTED:
        return 250
    return 600


def licence_clean(licence: int) -> bool:
    """True for commercial-clean built-in licences (licenses.nova:68-73)."""
    return licence in (LICENSE_OWNER, LICENSE_OPEN, LICENSE_CC_BY_SA)


def assign_grade(corroboration: int, formally_proven: bool = False) -> int:
    """Grade from corroboration count (promotion.nova:54-66), proof already checked.

    formally_proven means a VERIFIED proof exists (caller's responsibility).
    """
    if formally_proven:
        return GRADE_FORMAL
    if corroboration >= CAND_STRONG_CORROBORATION:
        return GRADE_EMPIRICAL_STRONG
    if corroboration >= 1:
        return GRADE_EMPIRICAL_WEAK
    return GRADE_TESTIMONIAL


def bel_mean_milli(alpha_milli: int, beta_milli: int) -> int:
    """Posterior mean alpha/(alpha+beta) in milli, integer division
    (atom_store.nova:53-57); 500 when the total is not positive."""
    total = alpha_milli + beta_milli
    if total <= 0:
        return 500
    return alpha_milli * FP_SCALE // total


def bel_evidence(alpha_milli: int, beta_milli: int) -> int:
    """Whole observations beyond the (1, 1) prior (atom_store.nova:63-67)."""
    beyond = (alpha_milli + beta_milli) - 2 * BEL_PRIOR
    if beyond < 0:
        return 0
    return beyond // FP_SCALE


def tier_name(tier: int) -> str:
    """'A' / 'B' / 'C' for a tier code."""
    return _TIER_NAMES.get(tier, "?")


def grade_name(grade: int) -> str:
    """Name of an evidence grade (atom_store.nova:398-405)."""
    return _GRADE_NAMES.get(grade, "unknown")


def licence_name(licence: int) -> str:
    """Name of a licence code."""
    return _LICENSE_NAMES.get(licence, "unknown")


def state_name(state: int) -> str:
    """Name of a promotion state (promotion.nova:22-29)."""
    return _STATE_NAMES.get(state, "unknown")


def _norm_tier(tier: int | str) -> int:
    """Accept 1/2/3 or 'A'/'B'/'C' (any case) and return the tier code."""
    if isinstance(tier, str):
        lookup = {"A": TIER_A, "B": TIER_B, "C": TIER_C}
        key = tier.strip().upper()
        if key not in lookup:
            raise ValueError(f"unknown tier {tier!r}")
        return lookup[key]
    tier = int(tier)
    if tier not in _TIER_NAMES:
        raise ValueError(f"unknown tier {tier!r}")
    return tier


def _named_code(value: int | str, names: dict[int, str], what: str) -> int:
    """Accept an integer code or its name and return the integer code."""
    if isinstance(value, str):
        for code, nm in names.items():
            if nm == value.strip().lower():
                return code
        raise ValueError(f"unknown {what} {value!r}")
    value = int(value)
    if value not in names:
        raise ValueError(f"unknown {what} {value!r}")
    return value


@dataclass
class Entry:
    """One memory entry: codes plus CrossEngin atom metadata.

    alpha_milli / beta_milli are integer milli pseudo-counts. ``created`` and
    ``updated`` are values of the memory's logical clock (incremented on every
    mutation); ``version`` counts mutations of this entry (atom_store.nova:
    487-493). ``key`` / ``value`` are filled in by ``AssociativeMemory.get``.
    """

    id: int
    slot: int
    label: str
    kind: str
    source: str
    tier: int
    grade: int
    licence: int
    state: int
    alpha_milli: int
    beta_milli: int
    derived_from: list[int]
    created: int
    updated: int
    version: int
    code_version: int
    source_pointer: Any
    retracted: bool
    proof_ref: int
    key: torch.Tensor | None = field(default=None, repr=False, compare=False)
    value: torch.Tensor | None = field(default=None, repr=False, compare=False)

    @property
    def alpha(self) -> float:
        """Support pseudo-count in observation units."""
        return self.alpha_milli / FP_SCALE

    @property
    def beta(self) -> float:
        """Contradiction pseudo-count in observation units."""
        return self.beta_milli / FP_SCALE

    @property
    def mean_milli(self) -> int:
        """Posterior mean in integer milli (identical to NOVA bel_mean)."""
        return bel_mean_milli(self.alpha_milli, self.beta_milli)

    @property
    def mean(self) -> float:
        """Posterior mean alpha/(alpha+beta) in [0, 1] (0.5 if total <= 0)."""
        total = self.alpha_milli + self.beta_milli
        return 0.5 if total <= 0 else self.alpha_milli / total

    @property
    def strength(self) -> float:
        """Total evidence mass alpha+beta in observation units (atom_store.nova:60)."""
        return (self.alpha_milli + self.beta_milli) / FP_SCALE

    def metadata(self) -> dict[str, Any]:
        """JSON-serialisable dict of every field except the codes."""
        d = dataclasses.asdict(dataclasses.replace(self, key=None, value=None))
        d.pop("key")
        d.pop("value")
        return d


@dataclass
class Hit:
    """One ``read`` result: entry id, cosine score, label, value code, mean."""

    id: int
    score: float
    label: str
    value: torch.Tensor = field(repr=False)
    mean: float


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
    source TEXT NOT NULL, tier INTEGER NOT NULL, grade INTEGER NOT NULL, licence INTEGER NOT NULL,
    state INTEGER NOT NULL, alpha_milli INTEGER NOT NULL, beta_milli INTEGER NOT NULL,
    derived_from TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
    version INTEGER NOT NULL, code_version INTEGER NOT NULL, source_pointer TEXT,
    retracted INTEGER NOT NULL, proof_ref INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER NOT NULL, version INTEGER NOT NULL, snapshot TEXT NOT NULL,
    key_blob BLOB NOT NULL, value_blob BLOB NOT NULL, PRIMARY KEY (id, version));
CREATE TABLE IF NOT EXISTS evidence (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id INTEGER NOT NULL, clock INTEGER NOT NULL,
    sign INTEGER NOT NULL, tier INTEGER, mode TEXT NOT NULL,
    d_alpha INTEGER NOT NULL, d_beta INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS retractions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, clock INTEGER NOT NULL, id INTEGER NOT NULL,
    root INTEGER NOT NULL);
"""

_ENTRY_COLUMNS = ("id", "slot", "label", "kind", "source", "tier", "grade", "licence", "state",
                  "alpha_milli", "beta_milli", "derived_from", "created", "updated", "version",
                  "code_version", "source_pointer", "retracted", "proof_ref")


def _interned(obj: Any) -> Any:
    """``obj`` (a JSON value) with every string, dict key included, replaced
    by its ``sys.intern`` copy: an equal value whose repeated strings (the
    keys of every ``source_pointer``, its file name, the fact's QIDs) are
    shared between entries instead of stored once per entry (host RAM of a
    study-size memory, PREREG.md Amendment 3)."""
    if isinstance(obj, str):
        return sys.intern(obj)
    if isinstance(obj, dict):
        return {(sys.intern(k) if isinstance(k, str) else k): _interned(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_interned(v) for v in obj]
    return obj


#: Rows per block when code rows are decoded or gathered (bounds the temporaries).
_DECODE_ROWS = 16384


class _CodeArray:
    """Growable row store for one code table (keys or values).

    Rows are packed bits (uint8, ceil(dim/8) bytes) for bipolar memories and
    float16 (dim values) for real memories. With a ``filename`` the rows live
    in a numpy memmap that grows by doubling; otherwise in a numpy array.
    """

    def __init__(self, dim: int, kind: str, filename: str | None, capacity: int = 16):
        """Open (or create) the row store; ``capacity`` is the initial row count."""
        self.dim = dim
        self.kind = kind
        self.filename = filename
        if kind == "bipolar":
            self.dtype = np.dtype(np.uint8)
            self.width = (dim + 7) // 8
        else:
            self.dtype = np.dtype(np.float16)
            self.width = dim
        self.row_bytes = self.width * self.dtype.itemsize
        if filename is None:
            self.arr = np.zeros((capacity, self.width), dtype=self.dtype)
        else:
            if not os.path.exists(filename) or os.path.getsize(filename) == 0:
                with open(filename, "wb") as f:
                    f.truncate(capacity * self.row_bytes)
            rows = os.path.getsize(filename) // self.row_bytes
            self.arr = np.memmap(filename, dtype=self.dtype, mode="r+", shape=(rows, self.width))

    @property
    def capacity(self) -> int:
        """Number of rows currently allocated."""
        return self.arr.shape[0]

    def ensure(self, rows: int) -> None:
        """Grow (by doubling) until at least ``rows`` rows are allocated."""
        if rows <= self.capacity:
            return
        new_cap = max(self.capacity, 1)
        while new_cap < rows:
            new_cap *= 2
        if self.filename is None:
            grown = np.zeros((new_cap, self.width), dtype=self.dtype)
            grown[: self.capacity] = self.arr
            self.arr = grown
        else:
            self.arr.flush()
            del self.arr
            with open(self.filename, "r+b") as f:
                f.truncate(new_cap * self.row_bytes)
            self.arr = np.memmap(self.filename, dtype=self.dtype, mode="r+", shape=(new_cap, self.width))

    def encode(self, vec: torch.Tensor) -> np.ndarray:
        """Convert a ``(dim,)`` code to its stored row form."""
        if self.kind == "bipolar":
            return hv.to_bits(vec)
        return vec.detach().cpu().numpy().astype(np.float16)

    def decode(self, rows: np.ndarray, dtype: torch.dtype = torch.float32,
               out: torch.Tensor | None = None) -> torch.Tensor:
        """Convert stored rows ``(n, width)`` back to codes ``(n, dim)``:
        float32 (the values ``hv.from_bits`` gives) or, for bipolar rows,
        int8 (+1/-1). With ``out`` (a contiguous CPU tensor of that shape and
        dtype) the codes are written into it with no temporary."""
        if self.kind == "bipolar":
            return hv.unpack_bits(rows, self.dim, dtype=dtype, out=out)
        codes = torch.from_numpy(np.asarray(rows, dtype=np.float32))
        if out is None:
            return codes
        out.copy_(codes)
        return out

    def put(self, slot: int, row: np.ndarray) -> None:
        """Write one encoded row at ``slot``."""
        self.ensure(slot + 1)
        self.arr[slot] = row

    def zero(self, slot: int) -> None:
        """Clear the row at ``slot``."""
        if slot < self.capacity:
            self.arr[slot] = 0

    def scrub(self, referenced: set[int]) -> list[int]:
        """Zero every non-zero row whose slot is not in ``referenced``; return
        the slots zeroed (orphans left by an interrupted mutation)."""
        cap = self.capacity
        if cap == 0:
            return []
        mask = np.ones(cap, dtype=bool)
        idx = [s for s in referenced if 0 <= s < cap]
        mask[idx] = False
        nonzero = np.asarray(self.arr).view(np.uint8).any(axis=1)
        dirty = np.nonzero(mask & nonzero)[0]
        for s in dirty:
            self.arr[int(s)] = 0
        if len(dirty):
            self.flush()
        return [int(s) for s in dirty]

    def flush(self) -> None:
        """Flush the memmap to disk (no-op in RAM mode)."""
        if isinstance(self.arr, np.memmap):
            self.arr.flush()

    def close(self) -> None:
        """Flush and drop the memmap handle."""
        self.flush()
        self.arr = None  # type: ignore[assignment]


class AssociativeMemory:
    """Editable key -> value hypervector memory with CrossEngin evidence semantics.

    Create a new memory with ``AssociativeMemory(dim, kind, path)``; reopen an
    existing on-disk memory with ``AssociativeMemory(path=path)`` (dim/kind
    are read back; passing different ones raises). ``path`` is a directory
    holding ``meta.sqlite``, ``keys.bin`` and ``values.bin``.
    """

    def __init__(self, dim: int | None = None, kind: str | None = None, path: str | None = None,
                 code_version: int = 0):
        """Open or create the memory. See class docstring for arguments."""
        self.path = path
        if path is not None:
            os.makedirs(path, exist_ok=True)
            self._db = sqlite3.connect(os.path.join(path, "meta.sqlite"))
        else:
            self._db = sqlite3.connect(":memory:")
        try:
            self._open(dim, kind, path, code_version)
        except BaseException:
            self._db.close()
            raise

    def _open(self, dim: int | None, kind: str | None, path: str | None, code_version: int) -> None:
        """Load or initialise metadata, code arrays and RAM caches (see ``__init__``)."""
        self._db.executescript(_SCHEMA)
        stored = dict(self._db.execute("SELECT key, value FROM meta").fetchall())
        if stored:
            sdim, skind = int(stored["dim"]), stored["kind"]
            if dim is not None and int(dim) != sdim:
                raise ValueError(f"memory at {path} has dim {sdim}, not {dim}")
            if kind is not None and kind != skind:
                raise ValueError(f"memory at {path} has kind {skind!r}, not {kind!r}")
            self.dim, self.kind = sdim, skind
            self.code_version = int(stored["code_version"])
            self._clock = int(stored["clock"])
            self._next_id = int(stored["next_id"])
            self._next_slot = int(stored["next_slot"])
        else:
            if dim is None or kind is None:
                raise ValueError("dim and kind are required to create a new memory")
            if kind not in hv.KINDS:
                raise ValueError(f"kind must be one of {hv.KINDS}")
            self.dim, self.kind = int(dim), kind
            self.code_version = int(code_version)
            self._clock = 0
            self._next_id = 1
            self._next_slot = 0
            self._save_meta()
            self._db.commit()

        kfile = os.path.join(path, "keys.bin") if path is not None else None
        vfile = os.path.join(path, "values.bin") if path is not None else None
        self._keys = _CodeArray(self.dim, self.kind, kfile)
        self._values = _CodeArray(self.dim, self.kind, vfile)

        # RAM caches: metadata dict, reverse derivation index and, for real
        # memories only, float32 code rows (bipolar memories decode their
        # packed rows exactly instead; PREREG.md Amendment 3).
        self._entries: dict[int, Entry] = {}
        self._children: dict[int, set[int]] = {}
        self._cached = self.kind != "bipolar"
        cap = max(self._keys.capacity, self._next_slot, 1) if self._cached else 0
        self._key_cache = torch.zeros(cap, self.dim)
        self._value_cache = torch.zeros(cap, self.dim)
        for row in self._db.execute(f"SELECT {', '.join(_ENTRY_COLUMNS)} FROM entries"):
            e = self._row_to_entry(row)
            self._entries[e.id] = e
        self._rebuild_children()
        # Rows no committed entry references are orphans of an interrupted
        # mutation (see module docstring): zero them and reuse their slots.
        referenced = {e.slot for e in self._entries.values()}
        self._keys.scrub(referenced)
        self._values.scrub(referenced)
        self._free_slots: list[int] = [s for s in range(self._next_slot) if s not in referenced]
        heapq.heapify(self._free_slots)
        if self._cached and self._next_slot:
            n = self._next_slot
            self._key_cache[:n] = self._keys.decode(self._keys.arr[:n])
            self._value_cache[:n] = self._values.decode(self._values.arr[:n])
        self._closed = False

    # ---- lifecycle ------------------------------------------------------

    def close(self) -> None:
        """Flush codes and metadata to disk and release file handles."""
        if self._closed:
            return
        self._save_meta()
        self._db.commit()
        self._keys.close()
        self._values.close()
        self._db.close()
        self._closed = True

    def __enter__(self) -> "AssociativeMemory":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __len__(self) -> int:
        """Number of stored entries (including retracted ones; not deleted ones)."""
        return len(self._entries)

    def __contains__(self, entry_id: object) -> bool:
        return entry_id in self._entries

    def ids(self) -> list[int]:
        """All stored entry ids in ascending order."""
        return sorted(self._entries)

    # ---- internal helpers ----------------------------------------------

    def _save_meta(self) -> None:
        """Write dim/kind/counters to the sqlite meta table (no commit)."""
        items = {"dim": self.dim, "kind": self.kind, "code_version": self.code_version,
                 "clock": self._clock, "next_id": self._next_id, "next_slot": self._next_slot}
        self._db.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                             [(k, str(v)) for k, v in items.items()])

    def _tick(self) -> int:
        """Advance and return the logical mutation clock (cf. atom_store.nova:634-637)."""
        self._clock += 1
        return self._clock

    def _row_to_entry(self, row: tuple) -> Entry:
        """Build an Entry from an ``entries`` row (column order = _ENTRY_COLUMNS)."""
        d = dict(zip(_ENTRY_COLUMNS, row))
        d["derived_from"] = json.loads(d["derived_from"])
        d["source_pointer"] = None if d["source_pointer"] is None else _interned(json.loads(d["source_pointer"]))
        d["retracted"] = bool(d["retracted"])
        return Entry(**d)

    def _persist(self, e: Entry) -> None:
        """Upsert an entry's metadata row (no commit). An in-RAM memory
        (``path=None``) keeps no such row: its ``entries`` table is never read
        back (only reopening an on-disk memory reads it), so the RAM dict is
        its one copy (about 230 bytes of RAM less per entry; PREREG.md
        Amendment 3). History, evidence and retraction rows are kept."""
        if self.path is None:
            return
        d = e.metadata()
        d["derived_from"] = json.dumps(d["derived_from"])
        d["source_pointer"] = None if d["source_pointer"] is None else json.dumps(d["source_pointer"])
        d["retracted"] = int(d["retracted"])
        cols = ", ".join(_ENTRY_COLUMNS)
        marks = ", ".join("?" for _ in _ENTRY_COLUMNS)
        self._db.execute(f"INSERT OR REPLACE INTO entries ({cols}) VALUES ({marks})",
                         [d[c] for c in _ENTRY_COLUMNS])

    def _commit(self) -> None:
        """Flush the memmaps, then commit sqlite, so committed metadata never
        points at codes that have not reached the file."""
        self._keys.flush()
        self._values.flush()
        self._save_meta()
        self._db.commit()

    def _rebuild_children(self) -> None:
        """Rebuild the reverse derivation index from the entries."""
        self._children = {}
        for e in self._entries.values():
            for p in e.derived_from:
                self._children.setdefault(p, set()).add(e.id)

    @contextlib.contextmanager
    def _atomic(self, ids: Iterable[int] = ()):
        """Run a mutation as one transaction. On any exception the sqlite
        transaction is rolled back, the entries ``ids`` (and counters, free
        slots and the derivation index) are restored to their state at entry,
        and code rows written to newly allocated slots are zeroed."""
        saved = {}
        for i in ids:
            e = self._entries.get(i)
            saved[i] = None if e is None else dataclasses.replace(e, derived_from=list(e.derived_from))
        counters = (self._clock, self._next_id, self._next_slot, self.code_version)
        free = list(self._free_slots)
        try:
            yield
        except BaseException:
            self._db.rollback()
            allocated = (set(free) - set(self._free_slots)) | set(range(counters[2], self._next_slot))
            for i, e in saved.items():
                if e is None:
                    self._entries.pop(i, None)
                else:
                    self._entries[i] = e
            self._clock, self._next_id, self._next_slot, self.code_version = counters
            self._free_slots = free
            self._rebuild_children()
            self._zero_slots(allocated)
            raise

    def _alloc_slot(self) -> int:
        """Return a code slot no entry references (lowest free slot first)."""
        if self._free_slots:
            return heapq.heappop(self._free_slots)
        slot = self._next_slot
        self._next_slot += 1
        return slot

    def _zero_slots(self, slots: Iterable[int]) -> None:
        """Zero code rows (disk and RAM cache) and flush."""
        slots = list(slots)
        for s in slots:
            self._keys.zero(s)
            self._values.zero(s)
            if self._cached and s < self._key_cache.shape[0]:
                self._key_cache[s] = 0
                self._value_cache[s] = 0
        if slots:
            self._keys.flush()
            self._values.flush()

    def _release_slots(self, slots: Iterable[int]) -> None:
        """Zero slots that committed metadata no longer references and make
        them reusable. Called only after the commit that dropped them."""
        slots = list(slots)
        self._zero_slots(slots)
        for s in slots:
            heapq.heappush(self._free_slots, s)

    @staticmethod
    def _norm_pointer(source_pointer: Any) -> Any:
        """Return ``source_pointer`` as it will read back from sqlite (a JSON
        round trip: tuples become lists, dict keys strings); raises if it is
        not JSON-serialisable."""
        if source_pointer is None:
            return None
        return _interned(json.loads(json.dumps(source_pointer)))

    def _check_code(self, vec: torch.Tensor, what: str) -> torch.Tensor:
        """Validate a code's shape (and bipolarity) and return it as float32."""
        vec = torch.as_tensor(vec, dtype=torch.float32).detach().cpu().reshape(-1)
        if vec.shape[0] != self.dim:
            raise ValueError(f"{what} has length {vec.shape[0]}, memory dim is {self.dim}")
        if self.kind == "bipolar" and not bool((vec.abs() == 1).all()):
            raise ValueError(f"{what} must be bipolar (+1/-1) for a bipolar memory")
        return vec

    def _store_codes(self, slot: int, key: torch.Tensor, value: torch.Tensor) -> None:
        """Write codes to the disk tier and, for a real memory, the RAM cache
        (cache holds the stored, i.e. float16-rounded, form so reopen gives
        identical codes; a bipolar memory reads its stored rows back)."""
        krow, vrow = self._keys.encode(key), self._values.encode(value)
        self._keys.put(slot, krow)
        self._values.put(slot, vrow)
        if not self._cached:
            return
        if slot >= self._key_cache.shape[0]:
            new_cap = max(self._key_cache.shape[0], 1)
            while new_cap <= slot:
                new_cap *= 2
            pad = new_cap - self._key_cache.shape[0]
            self._key_cache = torch.cat([self._key_cache, torch.zeros(pad, self.dim)])
            self._value_cache = torch.cat([self._value_cache, torch.zeros(pad, self.dim)])
        self._key_cache[slot] = self._keys.decode(krow[None, :])[0]
        self._value_cache[slot] = self._values.decode(vrow[None, :])[0]

    def _code_row(self, which: str, slot: int) -> torch.Tensor:
        """float32 copy of the key (``which="key"``) or value code at
        ``slot``: the cached row of a real memory, or the stored row of a
        bipolar memory decoded exactly (the same +1/-1 float32 values)."""
        if self._cached:
            cache = self._key_cache if which == "key" else self._value_cache
            return cache[slot].clone()
        store = self._keys if which == "key" else self._values
        return hv.unpack_row(store.arr[slot], self.dim)

    def _code_rows(self, which: str, slots: list[int], dtype: torch.dtype = torch.float32) -> torch.Tensor:
        """Codes at ``slots`` as one new ``[n, dim]`` tensor: float32, the
        same values as indexing a float32 cache (``cache[slots]``), or int8
        (+1/-1, bipolar memories only). Bipolar rows are decoded in blocks
        straight into the result, so no other copy of that size is made."""
        if self._cached:
            if dtype != torch.float32:
                raise ValueError("a real memory has float32 codes only")
            cache = self._key_cache if which == "key" else self._value_cache
            return cache[torch.tensor(slots, dtype=torch.long)]
        store = self._keys if which == "key" else self._values
        out = torch.empty(len(slots), self.dim, dtype=dtype)
        idx = np.asarray(slots, dtype=np.int64)
        for s0 in range(0, len(slots), _DECODE_ROWS):
            sl = idx[s0:s0 + _DECODE_ROWS]
            store.decode(store.arr[sl], dtype=dtype, out=out[s0:s0 + len(sl)])
        return out

    def codes(self, entry_ids: Iterable[int]) -> tuple[torch.Tensor, torch.Tensor]:
        """Stored key and value codes of ``entry_ids`` (in that order) as two
        ``[n, dim]`` tensors: int8 (+1/-1) for a bipolar memory, float32 for
        a real one (the codes ``get`` returns). Each is filled in blocks into
        one preallocated tensor (no per-entry or float32 copies of a bipolar
        memory). Raises KeyError for an unknown id."""
        slots = [self._entry(i).slot for i in entry_ids]
        dtype = torch.float32 if self._cached else torch.int8
        return self._code_rows("key", slots, dtype), self._code_rows("value", slots, dtype)

    def _entry(self, entry_id: int) -> Entry:
        """Return the cached metadata for ``entry_id`` or raise KeyError."""
        try:
            return self._entries[int(entry_id)]
        except KeyError:
            raise KeyError(f"no entry with id {entry_id}") from None

    def _snapshot(self, e: Entry) -> None:
        """Store the entry's current state (metadata + codes) in ``history``."""
        krow = self._keys.encode(self._code_row("key", e.slot))
        vrow = self._values.encode(self._code_row("value", e.slot))
        self._db.execute("INSERT OR REPLACE INTO history (id, version, snapshot, key_blob, value_blob) "
                         "VALUES (?, ?, ?, ?, ?)",
                         (e.id, e.version, json.dumps(e.metadata()), krow.tobytes(), vrow.tobytes()))

    def _touch(self, e: Entry) -> None:
        """Record a versioned mutation: snapshot old state, bump version and
        ``updated`` (atom_store.nova:487-493)."""
        self._snapshot(e)
        e.version += 1
        e.updated = self._tick()

    @staticmethod
    def _check_grade_proof(grade: int, proof_ref: int) -> None:
        """ADR-0087 invariant (atom_store.nova:407-414): FORMAL needs a proof ref."""
        if grade == GRADE_FORMAL and proof_ref == PROOF_NONE:
            raise ValueError("a FORMAL-graded entry must carry a proof_ref")

    def _check_parents(self, parents: Iterable[int], self_id: int | None = None) -> list[int]:
        """Validate derived_from ids: they must exist, not be retracted, not be self."""
        out = []
        for p in parents:
            p = int(p)
            if p == self_id:
                raise ValueError("an entry cannot be derived from itself")
            if p not in self._entries:
                raise ValueError(f"derived_from refers to unknown id {p}")
            if self._entries[p].retracted:
                raise ValueError(f"cannot derive from retracted entry {p}")
            out.append(p)
        return sorted(set(out))

    # ---- write / get ---------------------------------------------------

    def write(self, key: torch.Tensor, value: torch.Tensor | None = None, *, label: str = "",
              kind: str = "fact", source: str = "", tier: int | str = TIER_C,
              grade: int | str = GRADE_UNKNOWN, licence: int | str = LICENSE_UNKNOWN,
              state: int | str = STATE_UNGOVERNED, alpha: float = 1.0, beta: float = 1.0,
              derived_from: Iterable[int] = (), source_pointer: Any = None,
              proof_ref: int = PROOF_NONE) -> int:
        """Store one entry in a single shot and return its new id.

        key / value: ``(dim,)`` codes (value defaults to key: auto-associative).
        alpha / beta: initial pseudo-counts in observation units (default the
        Beta(1,1) prior, atom_store.nova:40,50); stored as integer milli.
        tier defaults to C (unknown source, source_authority.nova:102-114);
        grade/licence default to UNKNOWN (atom_store.nova:267-276); state
        defaults to UNGOVERNED (usable, promotion.nova:186-192).
        source_pointer: any JSON-serialisable locator used by ``reencode``.
        It is stored in JSON-normalised form (tuples become lists, dict keys
        strings), so it reads back the same before and after a reopen.
        """
        key = self._check_code(key, "key")
        value = key.clone() if value is None else self._check_code(value, "value")
        tier = _norm_tier(tier)
        grade = _named_code(grade, _GRADE_NAMES, "grade")
        licence = _named_code(licence, _LICENSE_NAMES, "licence")
        state = _named_code(state, _STATE_NAMES, "state")
        self._check_grade_proof(grade, int(proof_ref))
        parents = self._check_parents(derived_from)
        source_pointer = self._norm_pointer(source_pointer)  # raises early if not serialisable

        entry_id = self._next_id
        with self._atomic([entry_id]):
            self._next_id += 1
            slot = self._alloc_slot()
            now = self._tick()
            e = Entry(id=entry_id, slot=slot, label=str(label), kind=str(kind), source=str(source),
                      tier=tier, grade=grade, licence=licence, state=state,
                      alpha_milli=int(round(alpha * FP_SCALE)), beta_milli=int(round(beta * FP_SCALE)),
                      derived_from=parents, created=now, updated=now, version=0,
                      code_version=self.code_version, source_pointer=source_pointer,
                      retracted=False, proof_ref=int(proof_ref))
            self._store_codes(slot, key, value)
            self._entries[entry_id] = e
            for p in parents:
                self._children.setdefault(p, set()).add(entry_id)
            self._persist(e)
            self._commit()
        return entry_id

    def get(self, entry_id: int) -> Entry:
        """Return a copy of the entry with its key and value codes attached.
        Mutating the copy (including its ``source_pointer``) does not change
        the stored entry."""
        e = self._entry(entry_id)
        return dataclasses.replace(e, derived_from=list(e.derived_from),
                                   source_pointer=copy.deepcopy(e.source_pointer),
                                   key=self._code_row("key", e.slot),
                                   value=self._code_row("value", e.slot))

    # ---- evidence -------------------------------------------------------

    def _log_evidence(self, e: Entry, sign: int, tier: int | None, mode: str, d_alpha: int, d_beta: int) -> None:
        """Append one row to the evidence log and persist the entry
        (caller holds ``_atomic``)."""
        e.updated = self._tick()
        self._db.execute("INSERT INTO evidence (id, clock, sign, tier, mode, d_alpha, d_beta) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (e.id, e.updated, int(sign), tier, mode, d_alpha, d_beta))
        self._persist(e)
        self._commit()

    def _observable(self, entry_id: int) -> Entry:
        """Return the entry, refusing retracted ones: a retraction freezes
        the audit record, so it accepts no further evidence."""
        e = self._entry(entry_id)
        if e.retracted:
            raise ValueError(f"entry {entry_id} is retracted; observations are not allowed")
        return e

    def observe(self, entry_id: int, sign: int, tier: int | str | None = None) -> None:
        """Apply one observation weighted by source authority tier.

        sign > 0 adds ``tier_increment(tier)`` milli to alpha, otherwise to beta
        (bel_observe sign rule, atom_store.nova:69-77; increments from
        source_authority.nova:42-46). ``tier`` defaults to the entry's tier.
        A FORMAL entry is not accumulated: it is re-pinned on the observed
        side (bel_pin_formal, atom_store.nova:95-104, 521-525).
        Observations do not bump ``version`` (atom_observe, atom_store.nova:502).
        Raises ValueError on a retracted entry (its record is frozen for audit).
        """
        e = self._observable(entry_id)
        t = e.tier if tier is None else _norm_tier(tier)
        with self._atomic([e.id]):
            a0, b0 = e.alpha_milli, e.beta_milli
            if e.grade == GRADE_FORMAL:
                self._pin_formal(e, sign)
                mode = "formal_pin"
            else:
                inc = tier_increment(t)
                if sign > 0:
                    e.alpha_milli += inc
                else:
                    e.beta_milli += inc
                mode = "tier"
            self._log_evidence(e, sign, t, mode, e.alpha_milli - a0, e.beta_milli - b0)

    def observe_graded(self, entry_id: int, sign: int) -> None:
        """Apply one observation weighted by the entry's evidence grade
        (atom_observe_graded, atom_store.nova:521-527): FORMAL re-pins,
        other grades add ``grade_weight(grade)`` milli. Raises ValueError on
        a retracted entry."""
        e = self._observable(entry_id)
        with self._atomic([e.id]):
            a0, b0 = e.alpha_milli, e.beta_milli
            if e.grade == GRADE_FORMAL:
                self._pin_formal(e, sign)
                mode = "formal_pin"
            else:
                w = grade_weight(e.grade)
                if sign > 0:
                    e.alpha_milli += w
                else:
                    e.beta_milli += w
                mode = "grade"
            self._log_evidence(e, sign, None, mode, e.alpha_milli - a0, e.beta_milli - b0)

    @staticmethod
    def _pin_formal(e: Entry, sign: int) -> None:
        """Pin alpha/beta near-certain on the observed side (atom_store.nova:95-104)."""
        if sign > 0:
            e.alpha_milli, e.beta_milli = BEL_FORMAL_PIN, BEL_PRIOR
        else:
            e.alpha_milli, e.beta_milli = BEL_PRIOR, BEL_FORMAL_PIN

    def evidence_log(self, entry_id: int) -> list[dict[str, Any]]:
        """Return the observations applied to an entry, oldest first."""
        rows = self._db.execute("SELECT clock, sign, tier, mode, d_alpha, d_beta FROM evidence "
                                "WHERE id = ? ORDER BY seq", (int(entry_id),)).fetchall()
        return [dict(zip(("clock", "sign", "tier", "mode", "d_alpha", "d_beta"), r)) for r in rows]

    def mean(self, entry_id: int) -> float:
        """Posterior mean alpha/(alpha+beta) in [0, 1]."""
        return self._entry(entry_id).mean

    def mean_milli(self, entry_id: int) -> int:
        """Posterior mean in integer milli, identical to NOVA bel_mean."""
        return self._entry(entry_id).mean_milli

    def strength(self, entry_id: int) -> float:
        """Evidence mass alpha+beta in observation units (bel_strength / 1000)."""
        return self._entry(entry_id).strength

    def evidence(self, entry_id: int) -> int:
        """Whole observations beyond the prior (bel_evidence)."""
        e = self._entry(entry_id)
        return bel_evidence(e.alpha_milli, e.beta_milli)

    def learned_enough(self, entry_id: int, stakes: str = "low") -> bool:
        """Belief part of the "learned enough" check (confidence_thresholds.nova:40-53):
        strength >= 12 and mean >= 0.75 (low stakes) or >= 20 and >= 0.85 (high).
        The self-test and multi-source parts of ADR-0030 are outside the memory."""
        e = self._entry(entry_id)
        strength = e.alpha_milli + e.beta_milli
        if stakes == "high":
            return strength >= CT_HIGH_STRENGTH and e.mean_milli >= CT_HIGH_MEAN
        if stakes == "low":
            return strength >= CT_LOW_STRENGTH and e.mean_milli >= CT_LOW_MEAN
        raise ValueError("stakes must be 'low' or 'high'")

    def is_protected(self, entry_id: int) -> bool:
        """Protected from silent overwrite: user-taught licence or mean > 0.8
        (cand_is_protected, promotion.nova:37-41)."""
        e = self._entry(entry_id)
        return e.licence == LICENSE_OWNER or e.mean_milli > CAND_HIGH_CONF

    def is_high_confidence(self, entry_id: int) -> bool:
        """Would overturning this entry be a hard conflict on confidence grounds:
        alpha+beta >= 20 and mean > 0.8 (source_authority.nova:215-217)."""
        e = self._entry(entry_id)
        return (e.alpha_milli + e.beta_milli) >= HARD_CONFLICT_STRENGTH and e.mean_milli > HARD_CONFLICT_MEAN

    def govern(self, entry_id: int) -> int:
        """Mint-time governance of a fetched entry (govern_fetched_atom,
        promotion.nova:206-221) using the entry's own licence: unclean ->
        grade EMPIRICAL_WEAK, state QUARANTINED; clean -> grade TESTIMONIAL
        (owner) or EMPIRICAL_WEAK, one graded positive observation, PROMOTED.
        Returns the resulting state."""
        e = self._entry(entry_id)
        if not licence_clean(e.licence):
            self.edit(entry_id, grade=GRADE_EMPIRICAL_WEAK, state=STATE_QUARANTINED)
            return STATE_QUARANTINED
        grade = GRADE_TESTIMONIAL if e.licence == LICENSE_OWNER else GRADE_EMPIRICAL_WEAK
        self.edit(entry_id, grade=grade)
        self.observe_graded(entry_id, 1)
        self.edit(entry_id, state=STATE_PROMOTED)
        return STATE_PROMOTED

    # ---- read -----------------------------------------------------------

    @staticmethod
    def _readable(e: Entry, include_candidates: bool, include_contested: bool) -> bool:
        """Usability filter (cand_is_usable, promotion.nova:186-195): retracted,
        QUARANTINED and REJECTED are never readable; CANDIDATE and CONTESTED
        only on request."""
        if e.retracted:
            return False
        if e.state in (STATE_QUARANTINED, STATE_REJECTED):
            return False
        if e.state == STATE_CANDIDATE and not include_candidates:
            return False
        if e.state == STATE_CONTESTED and not include_contested:
            return False
        return True

    def readable(self, entry_id: int, include_candidates: bool = False, include_contested: bool = False) -> bool:
        """True when ``read`` with these flags could return this entry."""
        return self._readable(self._entry(entry_id), include_candidates, include_contested)

    def read(self, query: torch.Tensor, k: int = 1, include_candidates: bool = False,
             min_mean: float | None = None, include_contested: bool = False) -> list[Hit]:
        """Return the top-``k`` readable entries by cosine(query, key).

        Excludes retracted, quarantined and rejected entries always; candidates
        and contested entries unless asked; and entries whose mean is below
        ``min_mean`` when given. Ordered by score descending, ties by id
        ascending.
        """
        # Queries may be noisy (non-bipolar) even for a bipolar memory, so only
        # the length is checked here.
        q = torch.as_tensor(query, dtype=torch.float32).detach().cpu().reshape(-1)
        if q.shape[0] != self.dim:
            raise ValueError(f"query has length {q.shape[0]}, memory dim is {self.dim}")
        pool = [e for e in self._entries.values()
                if self._readable(e, include_candidates, include_contested)
                and (min_mean is None or e.mean >= min_mean)]
        if not pool or k <= 0:
            return []
        slots = [e.slot for e in pool]
        if not self._cached and hv.exact_bipolar_scores(q):
            # a +1/-1 query of a bipolar memory with K a power of 4 (the reasoner's key codes at the study's
            # K = 1024): the scores are exact numbers, so scoring the pool in blocks gives bit for bit the
            # scores of the one product over the whole pool, without its float32 copy (PREREG.md A3)
            scores = np.empty(len(slots), dtype=np.float32)
            for s0 in range(0, len(slots), hv.SCORE_BLOCK_ROWS):
                block = self._code_rows("key", slots[s0:s0 + hv.SCORE_BLOCK_ROWS])
                scores[s0:s0 + block.shape[0]] = hv.similarity_matrix(q[None, :], block, inplace=True)[0].numpy()
                del block
        else:
            # one new float32 [n, dim] tensor of the pool's keys (a bipolar memory decodes them from its packed
            # rows); a bipolar memory normalises it in place, so the read makes one float copy of the pool
            # instead of two, with every value and the matmul exactly as before (hv.similarity_matrix, A3)
            keys = self._code_rows("key", slots)
            scores = hv.similarity_matrix(q[None, :], keys, inplace=not self._cached)[0].numpy()
            del keys
        ids = np.array([e.id for e in pool])
        order = np.lexsort((ids, -scores))[:k]
        return [Hit(id=int(pool[i].id), score=float(scores[i]), label=pool[i].label,
                    value=self._code_row("value", pool[i].slot), mean=pool[i].mean) for i in order]

    # ---- edit / delete / retract --------------------------------------

    _EDITABLE = {"key", "value", "label", "kind", "source", "tier", "grade", "licence", "state",
                 "alpha", "beta", "derived_from", "source_pointer", "proof_ref", "code_version"}

    def edit(self, entry_id: int, **fields: Any) -> int:
        """Change fields of an entry as a new version; the old version is kept
        in ``history``. Editable: key, value, label, kind, source, tier, grade,
        licence, state, alpha, beta (observation units), derived_from,
        source_pointer, proof_ref, code_version. Returns the new version.
        """
        unknown = set(fields) - self._EDITABLE
        if unknown:
            raise ValueError(f"cannot edit fields {sorted(unknown)}")
        e = self._entry(entry_id)
        if e.retracted:
            raise ValueError(f"entry {entry_id} is retracted; edits are not allowed")
        new = dataclasses.replace(e, derived_from=list(e.derived_from))
        key = value = None
        if "key" in fields:
            key = self._check_code(fields.pop("key"), "key")
        if "value" in fields:
            value = self._check_code(fields.pop("value"), "value")
        if "tier" in fields:
            new.tier = _norm_tier(fields.pop("tier"))
        if "grade" in fields:
            new.grade = _named_code(fields.pop("grade"), _GRADE_NAMES, "grade")
        if "licence" in fields:
            new.licence = _named_code(fields.pop("licence"), _LICENSE_NAMES, "licence")
        if "state" in fields:
            new.state = _named_code(fields.pop("state"), _STATE_NAMES, "state")
        if "alpha" in fields:
            new.alpha_milli = int(round(fields.pop("alpha") * FP_SCALE))
        if "beta" in fields:
            new.beta_milli = int(round(fields.pop("beta") * FP_SCALE))
        if "derived_from" in fields:
            new.derived_from = self._check_parents(fields.pop("derived_from"), self_id=e.id)
            if self._would_cycle(e.id, new.derived_from):
                raise ValueError("derived_from would create a derivation cycle")
        if "source_pointer" in fields:
            new.source_pointer = self._norm_pointer(fields.pop("source_pointer"))
        for name in ("label", "kind", "source"):
            if name in fields:
                setattr(new, name, str(fields.pop(name)))
        for name in ("proof_ref", "code_version"):
            if name in fields:
                setattr(new, name, int(fields.pop(name)))
        self._check_grade_proof(new.grade, new.proof_ref)

        old_slot = None
        with self._atomic([e.id]):
            self._touch(e)  # snapshot the pre-edit state, bump version/updated
            new.version, new.updated = e.version, e.updated
            if key is not None or value is not None:
                # copy-on-write: new codes go to a fresh slot (see module docstring)
                k = key if key is not None else self._code_row("key", e.slot)
                v = value if value is not None else self._code_row("value", e.slot)
                new.slot = self._alloc_slot()
                self._store_codes(new.slot, k, v)
                old_slot = e.slot
            for p in e.derived_from:
                self._children.get(p, set()).discard(e.id)
            for p in new.derived_from:
                self._children.setdefault(p, set()).add(e.id)
            self._entries[e.id] = new
            self._persist(new)
            self._commit()
        if old_slot is not None:
            self._release_slots([old_slot])
        return new.version

    def _would_cycle(self, entry_id: int, parents: list[int]) -> bool:
        """True if ``entry_id`` is an ancestor of any of ``parents``."""
        stack, seen = list(parents), set()
        while stack:
            p = stack.pop()
            if p == entry_id:
                return True
            if p in seen or p not in self._entries:
                continue
            seen.add(p)
            stack.extend(self._entries[p].derived_from)
        return False

    def delete(self, entry_id: int) -> None:
        """Hard-delete an entry: metadata, history, evidence log and codes are
        removed. Ids are never reused. Children keep the id in their
        ``derived_from`` list as a record but are not otherwise affected.
        The code rows are zeroed on disk right after the metadata delete
        commits (a crash in between leaves an orphan row that is zeroed on
        reopen)."""
        e = self._entry(entry_id)
        with self._atomic([e.id]):
            self._tick()
            for p in e.derived_from:
                self._children.get(p, set()).discard(e.id)
            del self._entries[e.id]
            for table in ("entries", "history", "evidence"):
                self._db.execute(f"DELETE FROM {table} WHERE id = ?", (e.id,))
            self._commit()
        self._release_slots([e.slot])

    def retract(self, entry_id: int) -> list[int]:
        """Retract an entry and, transitively, every entry derived from it.

        Retracted entries stay stored for audit (``get``/``history`` still
        work) but are never readable, and their record is frozen: ``edit``,
        ``observe`` and ``observe_graded`` raise ValueError on them and
        ``reencode`` skips them. Each retraction is a versioned mutation
        and is logged with the shared clock value and the root id
        (cf. kg_log_retraction, atom_store.nova:639-652). Returns the sorted
        ids newly retracted (already-retracted entries are skipped).
        """
        root = self._entry(entry_id)
        order: list[int] = []
        queue, seen = [root.id], set()
        while queue:
            cur = queue.pop(0)
            if cur in seen or cur not in self._entries:
                continue
            seen.add(cur)
            if not self._entries[cur].retracted:
                order.append(cur)
            queue.extend(sorted(self._children.get(cur, ())))
        with self._atomic(order):
            clock = self._clock + 1
            for i in order:
                e = self._entries[i]
                self._touch(e)
                e.retracted = True
                self._persist(e)
                self._db.execute("INSERT INTO retractions (clock, id, root) VALUES (?, ?, ?)",
                                 (clock, e.id, root.id))
            self._commit()
        return sorted(order)

    def retraction_log(self) -> list[dict[str, int]]:
        """All retractions, oldest first, as dicts with clock, id, root."""
        rows = self._db.execute("SELECT clock, id, root FROM retractions ORDER BY seq").fetchall()
        return [dict(zip(("clock", "id", "root"), r)) for r in rows]

    def history(self, entry_id: int) -> list[dict[str, Any]]:
        """All versions of an entry, oldest first; the last item is the current
        state. Each item is the metadata dict plus ``key`` and ``value`` codes."""
        e = self._entry(entry_id)
        out = []
        for _ver, snap, kb, vb in self._db.execute(
                "SELECT version, snapshot, key_blob, value_blob FROM history WHERE id = ? ORDER BY version",
                (e.id,)):
            d = json.loads(snap)
            d["key"] = self._keys.decode(np.frombuffer(kb, dtype=self._keys.dtype)[None, :])[0]
            d["value"] = self._values.decode(np.frombuffer(vb, dtype=self._values.dtype)[None, :])[0]
            out.append(d)
        cur = e.metadata()
        cur["key"] = self._code_row("key", e.slot)
        cur["value"] = self._code_row("value", e.slot)
        out.append(cur)
        return out

    # ---- re-encoding -----------------------------------------------------

    def reencode(self, fn: Callable[[Any, Entry], Any], new_code_version: int) -> dict[str, list[int]]:
        """Re-encode every live entry that has a ``source_pointer``, atomically.

        ``fn(source_pointer, entry)`` returns a new key code, or a
        ``(key, value)`` pair; it receives copies, so it cannot change the
        memory. Each re-encoded entry gets a new version (history kept) and
        ``code_version = new_code_version``; the memory's ``code_version`` is
        set to ``new_code_version``. Entries without a source pointer cannot
        be re-derived, and retracted entries are frozen for audit: both are
        left unchanged (old codes, version and code_version) and reported as
        skipped. Returns ``{"reencoded": [...ids], "skipped": [...ids]}``.

        All-or-nothing: ``fn`` is called and its codes validated for every
        entry before anything is written. The new codes then go to fresh
        slots and one sqlite transaction switches every entry (slot, version,
        history snapshot, code_version) together with the memory's
        code_version. If ``fn`` raises, or the process dies at any point,
        the memory keeps its previous state and a retry is a clean re-run.
        """
        new_code_version = int(new_code_version)
        if new_code_version <= self.code_version:
            raise ValueError("new_code_version must be greater than the current code_version")
        todo: list[tuple[Entry, torch.Tensor, torch.Tensor]] = []
        skipped: list[int] = []
        for entry_id in self.ids():
            e = self._entries[entry_id]
            if e.source_pointer is None or e.retracted:
                skipped.append(entry_id)
                continue
            out = fn(copy.deepcopy(e.source_pointer), self.get(entry_id))
            key, value = out if isinstance(out, tuple) else (out, out)
            todo.append((e, self._check_code(key, "key"), self._check_code(value, "value")))
        old_slots: list[int] = []
        with self._atomic([e.id for e, _, _ in todo]):
            for e, key, value in todo:
                self._touch(e)  # snapshot (old codes) into history
                slot = self._alloc_slot()
                self._store_codes(slot, key, value)
                old_slots.append(e.slot)
                e.slot = slot
                e.code_version = new_code_version
                self._persist(e)
            self.code_version = new_code_version
            self._commit()
        self._release_slots(old_slots)
        return {"reencoded": [e.id for e, _, _ in todo], "skipped": skipped}
