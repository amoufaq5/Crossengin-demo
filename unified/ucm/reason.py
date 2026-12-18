"""Checked reasoning loop over the associative memory (owner: REASON).

Pipeline for one question:

1. **Parse** to ``(subject, [relation, ...], ?)``:

   * ``parse_template`` ("oracle parse") -- deterministic regexes built from
     ``ucm.data.evalsets.TEMPLATES`` and ``COMPOSITIONS``; the subject label
     is resolved to QIDs with ``LabelIndex``. Measures retrieval apart from
     parsing.
   * ``parse_learned`` ("learned parse") -- ``UnifiedModel.parse_codes``
     gives noisy subject / relation codes; they are cleaned up against the
     entity and relation codebooks (``ucm.hv.cleanup``). A relation slot
     that cleans up to ``NO_RELATION`` ends the chain. The parse is a gate
     of the checker: every slot used must clean up with cosine >=
     ``tau_parse`` (entity slot) or ``tau_parse_relation`` (relation slots)
     AND beat the second-best codebook item by ``tau_parse_margin``;
     otherwise the answer is "unknown" (reason ``below_tau_parse``). The
     thresholds default to the analytic noise ceiling of random codes
     (``parse_noise_ceiling``) and are calibrated on training questions by
     ``calibrate_parse_thresholds`` (false-accept rate of a wrongly parsed
     slot). The parse similarities are part of the confidence.

2. **Retrieve by key**, hop by hop: key = ``bundle(bind(R_subject, s),
   bind(R_relation, r))`` (``key_code``); ``AssociativeMemory.read(key, k)``
   returns readable entries only (retracted, quarantined, rejected never;
   candidates/contested only if configured). Each hit's value is cleaned up
   against the entity codebook to an entity label (QID or literal).

3. **Multi-hop** by chaining: the cleaned-up objects of hop i are the
   subjects of hop i+1 (all accepted branches, up to ``max_branch``).

4. **Check** each hop: accept an entry only if key similarity >= ``tau_key``
   AND value clean-up similarity >= ``tau_value`` AND the entry's belief mean
   >= ``belief_threshold``; the chain must be consistent (see
   ``Reasoner.answer_parse``); a learned parse must pass its parse gate.
   Otherwise the answer is ``"unknown"``.

5. Every answer carries a **trace** (entry ids, labels, sources, belief
   means, similarities, which check decided).

Codes: entity labels are QIDs (``"Q17"``) or ``"lit:" + value`` for literal
objects (``P1086`` atomic numbers); relation labels are property ids
(``"P17"``) plus ``NO_RELATION``; roles are ``hv.ROLE_SUBJECT`` /
``ROLE_RELATION`` / ``ROLE_OBJECT``. Codebook names and seeds are fixed
below so TRAIN (binding targets), MODEL (memory bank) and REASON agree.

Units: codes are float32 vectors of length K (dimensionless); similarities
are cosines in [-1, 1]; belief means and confidences are in [0, 1].
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping, Sequence

import numpy as np
import torch

from . import hv
from .data.evalsets import COMPOSITIONS, TEMPLATES
from .data.wikidata import PROPERTIES, SYMMETRIC_PROPERTIES, is_qid, qid_sort_key
from .memory import AssociativeMemory, tier_name

if TYPE_CHECKING:  # pragma: no cover - imports for type checkers only
    from .data.wikidata import Entity, Fact
    from .model.core import MemoryBank
    from .model.model import UnifiedModel

ENTITY_CODEBOOK = "ucm.entity"
RELATION_CODEBOOK = "ucm.relation"
ROLE_CODEBOOK = "ucm.role"
#: Relation label meaning "no (further) relation" in binding-head slots.
NO_RELATION = "NONE"
#: Prefix of entity labels for literal (non-QID) objects.
LITERAL_PREFIX = "lit:"
#: Answer text of an abstention (same string as ``ucm.data.evalsets.UNKNOWN``).
ANSWER_UNKNOWN = "unknown"

#: Decision reasons of an abstention, most specific first (used to pick the
#: reported reason when several branches or subject candidates end early).
_REASON_PRIORITY = ("chain_inconsistent", "below_belief", "below_tau_value", "below_tau_key", "no_entry")
#: Standard deviations above the expected noise maximum used by ``parse_noise_ceiling``.
PARSE_NOISE_Z = 4.0
#: Default margin (top-1 minus top-2 clean-up cosine) of a learned-parse slot, in units of 1/sqrt(K).
PARSE_MARGIN_SD = 2.0
_REJECT_REASON = {"key_sim": "below_tau_key", "value_sim": "below_tau_value", "belief": "below_belief"}


# --------------------------------------------------------------------------- codes

@dataclass
class Codebooks:
    """The three codebooks shared by memory, binding targets and reasoner.

    All have the same ``dim`` (= ``ModelConfig.hv_dim`` = memory dim), ``seed``
    (= ``ModelConfig.hv_seed``), ``kind`` and version 0.
    """

    entity: hv.Codebook
    relation: hv.Codebook
    role: hv.Codebook

    @property
    def dim(self) -> int:
        """Vector length K."""
        return self.entity.dim

    @property
    def kind(self) -> str:
        """Vector kind shared by the three codebooks ("bipolar" or "real")."""
        return self.entity.kind


def make_codebooks(dim: int, seed: int = 0, kind: str = "bipolar") -> Codebooks:
    """``Codebooks(Codebook(ENTITY_CODEBOOK, dim, seed, kind),
    Codebook(RELATION_CODEBOOK, ...), Codebook(ROLE_CODEBOOK, ...))``."""
    return Codebooks(entity=hv.Codebook(ENTITY_CODEBOOK, dim, seed, kind, version=0),
                     relation=hv.Codebook(RELATION_CODEBOOK, dim, seed, kind, version=0),
                     role=hv.Codebook(ROLE_CODEBOOK, dim, seed, kind, version=0))


def entity_label(obj: str) -> str:
    """Codebook label of a fact object: the QID itself, or ``LITERAL_PREFIX + obj``.

    Idempotent: a string that already starts with ``LITERAL_PREFIX`` is
    returned unchanged.
    """
    obj = str(obj)
    if is_qid(obj) or obj.startswith(LITERAL_PREFIX):
        return obj
    return LITERAL_PREFIX + obj


def display_of_literal(label: str) -> str:
    """Display text of a literal entity label (``"lit:79"`` -> ``"79"``)."""
    return label[len(LITERAL_PREFIX):] if label.startswith(LITERAL_PREFIX) else label


def key_code(cb: Codebooks, subject: str, relation: str) -> torch.Tensor:
    """Memory key ``bundle([bind(R_subject, E[subject]), bind(R_relation, Rel[relation])])``
    (``kind`` of the codebooks), shape ``[K]``. ``subject`` is an entity label.
    Similarity of keys: same (s, r) 1.0; one role shared ~0.5; none ~0 for
    "real" codes and ~0.25 for "bipolar" codes (both keys take the bundle
    tie-break vector on the ~half of coordinates where their two members
    disagree). ``tau_key = 0.8`` separates all three cases."""
    parts = torch.stack([hv.bind(cb.role.get(hv.ROLE_SUBJECT), cb.entity.get(subject)),
                         hv.bind(cb.role.get(hv.ROLE_RELATION), cb.relation.get(relation))])
    return hv.bundle(parts, kind=cb.kind)


def value_code(cb: Codebooks, obj: str) -> torch.Tensor:
    """Memory value: entity code ``E[entity_label(obj)]``, shape ``[K]``."""
    return cb.entity.get(entity_label(obj))


def fact_code(cb: Codebooks, subject: str, relation: str, obj: str) -> torch.Tensor:
    """``hv.fact_code`` of a triple with the shared codebooks, shape ``[K]``
    (input of ``FactEncoder`` in the align stream)."""
    return hv.fact_code(cb.entity.get(entity_label(subject)), cb.relation.get(relation),
                        cb.entity.get(entity_label(obj)), cb.role)


def _fact_fields(f: Mapping[str, str] | "Fact") -> tuple[str, str, str, str, str]:
    """(subject, subject_label, property, object, object_label) of a JSONL
    fact dict or a ``wikidata.Fact``."""
    if isinstance(f, Mapping):
        return (str(f["subject"]), str(f.get("subject_label", "") or ""), str(f["property"]),
                str(f["object"]), str(f.get("object_label", "") or ""))
    return f.subject_qid, f.subject_label, f.property, f.obj, f.object_label


# --------------------------------------------------------------------------- labels

class LabelIndex:
    """QID <-> label maps from the fact set and ``wikidata/entities.tsv``.

    ``label(qid)`` gives the display label; ``lookup(label)`` gives every
    entity label whose display label equals ``label`` (exact, then
    case-folded match), sorted by ``ucm.data.wikidata.qid_sort_key``.
    Literal objects have entity label ``"lit:<value>"`` and display label
    ``<value>``.
    """

    def __init__(self, facts: Iterable[Mapping[str, str] | "Fact"] = (),
                 entities: Mapping[str, "Entity"] | None = None):
        """Index the subjects and objects of ``facts`` (JSONL dicts with keys
        subject, subject_label, property, object, object_label, or
        ``wikidata.Fact``) and the labels of ``entities``."""
        self._label: dict[str, str] = {}

        def first(entity: str, display: str) -> None:
            # the first non-empty label of an entity wins (as in evalsets.FactTable)
            if not self._label.get(entity):
                self._label[entity] = display or ""

        for f in facts:
            s, sl, _p, o, ol = _fact_fields(f)
            first(s, sl)
            if is_qid(o):
                first(o, ol)
            else:
                lab = entity_label(o)
                first(lab, display_of_literal(lab))
        for q, e in (entities or {}).items():
            if e.label:
                self._label[q] = e.label  # the entity table wins (as in evalsets.FactTable)
            else:
                first(q, "")
        self._rebuild()

    def _rebuild(self) -> None:
        """Recompute the exact and case-folded reverse indexes and the order."""
        self._exact: dict[str, list[str]] = {}
        self._folded: dict[str, list[str]] = {}
        for ent, disp in self._label.items():
            if not disp:
                continue
            self._exact.setdefault(disp, []).append(ent)
            self._folded.setdefault(disp.casefold(), []).append(ent)
        for d in (self._exact, self._folded):
            for k in d:
                d[k].sort(key=qid_sort_key)
        self._order = sorted(self._label, key=qid_sort_key)

    @classmethod
    def from_data_dir(cls, data_dir: str | Path) -> "LabelIndex":
        """Index ``wikidata/facts.tsv`` and ``wikidata/entities.tsv`` of a
        prepared data directory (all facts, so heldout and fabricated-name
        questions resolve or do not resolve exactly as in the eval sets)."""
        from .data.wikidata import read_entities_tsv, read_facts_tsv

        root = Path(data_dir) / "wikidata"
        facts = read_facts_tsv(root / "facts.tsv")
        ents_path = root / "entities.tsv"
        entities = read_entities_tsv(ents_path) if ents_path.exists() else {}
        return cls(facts, entities)

    def add(self, entity: str, display: str) -> None:
        """Add (or relabel) one entity; used when an edit introduces an
        object the index has not seen."""
        self._label[entity] = display
        self._rebuild()

    def __contains__(self, entity: object) -> bool:
        return entity in self._label

    def __len__(self) -> int:
        return len(self._label)

    def label(self, entity: str) -> str:
        """Display label of an entity label ("" if unknown)."""
        lab = self._label.get(entity)
        if lab:
            return lab
        if entity.startswith(LITERAL_PREFIX):
            return display_of_literal(entity)
        return ""

    def lookup(self, text: str) -> list[str]:
        """Entity labels whose display label matches ``text`` (may be empty)."""
        t = " ".join(str(text).split())
        hit = self._exact.get(t)
        if hit:
            return list(hit)
        return list(self._folded.get(t.casefold(), []))

    def entities(self) -> list[str]:
        """Every known entity label, in a fixed order (clean-up candidate set):
        QIDs in numeric order, then literals in lexical order."""
        return list(self._order)


# --------------------------------------------------------------------------- memory build

def _memory_triples(memory: AssociativeMemory) -> set[tuple[str, str, str]]:
    """Triples ``source_pointer["fact"]`` of every non-retracted entry."""
    out: set[tuple[str, str, str]] = set()
    for i in memory.ids():
        e = memory.get(i)
        sp = e.source_pointer
        if e.retracted or not isinstance(sp, dict) or not isinstance(sp.get("fact"), list):
            continue
        if len(sp["fact"]) == 3:
            out.add(tuple(str(x) for x in sp["fact"]))  # type: ignore[arg-type]
    return out


def build_memory_from_facts(facts: Iterable[Mapping[str, str] | "Fact"], memory: AssociativeMemory,
                            codebooks: Codebooks, *, source: str = "wikidata", tier: int | str = "B",
                            licence: int | str = "open", grade: int | str = "empirical_weak",
                            observe: bool = True, symmetric_inverse: bool = True,
                            source_file: str = "", labels: LabelIndex | None = None) -> dict[tuple[str, str, str], int]:
    """Write one entry per fact and return ``{(s, p, o): entry_id}``.

    Per fact (s, p, o) in input order (duplicates skipped):
      key = ``key_code(codebooks, s, p)``, value = ``value_code(codebooks, o)``,
      label = ``"<subject_label> | <p> | <object_label>"``, kind "fact",
      source / tier / licence / grade as given (Wikidata: tier B, CC0 -> "open"),
      state UNGOVERNED, alpha = beta = 1.0,
      source_pointer = {"fact": [s, p, o], "file": source_file, "line": i,
      "inverse_of": None} (i = 0-based index in the input, i.e. the JSONL
      line number minus 1); then, if ``observe``, one
      ``memory.observe(id, +1)`` with the entry's tier (mean 2.5/3.5 ~ 0.714
      for tier B).
    If ``symmetric_inverse`` and p is in ``wikidata.SYMMETRIC_PROPERTIES`` and
    o is a QID, the inverse (o, p, s) is also written (unless present) with
    ``derived_from=[id]`` and ``"inverse_of": id``, so retracting the original
    retracts the inverse. Inverses are written after every input fact, so a
    fact that is in the input itself keeps its own provenance. (Safe for
    leakage: ``facts_withheld.jsonl`` already removed the symmetric facts
    whose inverse would answer a heldout question.)
    "Present" also covers triples already in ``memory`` (non-retracted
    entries with a ``source_pointer["fact"]``), so the function can add a
    fact file on top of an existing memory. The returned dict holds the
    entries written by this call, inverses included.
    The memory's dim must equal ``codebooks.dim``. Deterministic.
    """
    if memory.dim != codebooks.dim:
        raise ValueError(f"memory dim {memory.dim} != codebook dim {codebooks.dim}")
    if memory.kind != codebooks.kind:
        raise ValueError(f"memory kind {memory.kind!r} != codebook kind {codebooks.kind!r}")
    present = _memory_triples(memory) if len(memory) else set()
    out: dict[tuple[str, str, str], int] = {}
    rows = [_fact_fields(f) for f in facts]

    def disp(entity: str, given: str) -> str:
        if given:
            return given
        if labels is not None and labels.label(entity):
            return labels.label(entity)
        return display_of_literal(entity)

    def put(s: str, sl: str, p: str, o: str, ol: str, line: int, parent: int | None) -> int:
        eid = memory.write(
            key_code(codebooks, s, p), value_code(codebooks, o),
            label=f"{disp(s, sl)} | {p} | {disp(entity_label(o), ol if is_qid(o) else (ol or o))}",
            kind="fact", source=source, tier=tier, grade=grade, licence=licence, state="ungoverned",
            alpha=1.0, beta=1.0, derived_from=[parent] if parent is not None else (),
            source_pointer={"fact": [s, p, o], "file": source_file, "line": line, "inverse_of": parent})
        if observe:
            memory.observe(eid, +1)
        return eid

    for i, (s, sl, p, o, ol) in enumerate(rows):
        key = (s, p, o)
        if key in out or key in present:
            continue
        out[key] = put(s, sl, p, o, ol, i, None)
    if symmetric_inverse:
        for i, (s, sl, p, o, ol) in enumerate(rows):
            if p not in SYMMETRIC_PROPERTIES or not is_qid(o):
                continue
            parent = out.get((s, p, o))
            inv = (o, p, s)
            if parent is None or inv in out or inv in present:
                continue
            out[inv] = put(o, ol, p, s, sl, i, parent)
    return out


def read_facts_jsonl(path: str | Path) -> list[dict[str, str]]:
    """Read an eval facts file (``facts_*.jsonl``) as a list of dicts."""
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def iter_facts_jsonl(path: str | Path) -> Iterator[dict[str, str]]:
    """The dicts of ``read_facts_jsonl`` one at a time, in the same order
    (``build_memory_from_facts`` reads its input once, so a study-size fact
    file never sits in RAM as a list of dicts; PREREG.md Amendment 3)."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


# --------------------------------------------------------------------------- reasoner

def parse_noise_ceiling(n_items: int, dim: int, z: float = PARSE_NOISE_Z) -> float:
    """Clean-up cosine that a code unrelated to every item of a codebook
    of ``n_items`` random vectors of length ``dim`` practically never reaches:
    ``sqrt(2 ln n / dim) + z / sqrt(dim)`` (dimensionless).

    The cosine of an unrelated code with one random item is about
    N(0, 1/dim); the maximum over n items is about ``sqrt(2 ln n / dim)``
    (0.18 for n = 5000, dim = 512), and ``z`` more standard deviations put
    the chance that noise alone passes far below 1e-3. A learned-parse slot
    whose best clean-up stays under this value is indistinguishable from
    noise.
    """
    n = max(2, int(n_items))
    return math.sqrt(2.0 * math.log(n) / float(dim)) + float(z) / math.sqrt(float(dim))


@dataclass
class ReasonerConfig:
    """Thresholds of the checker and the retrieval sizes.

    tau_key: minimum cosine(key query, entry key) (exact match 1.0, one shared
      role ~0.5); tau_value: minimum clean-up cosine of the entry value;
    belief_threshold: minimum ``Entry.mean``;
    tau_parse: minimum clean-up cosine of the learned-parse subject slot
      (None = ``parse_noise_ceiling(entities, K, parse_noise_z)``);
    tau_parse_relation: the same for the relation slots (None = the noise
      ceiling over the relation codebook);
    tau_parse_margin: minimum gap between the best and the second-best
      clean-up cosine of a slot (None = ``PARSE_MARGIN_SD / sqrt(K)``);
    ``calibrate_parse_thresholds`` measures tau_parse / tau_parse_relation
      on training questions;
    top_k: entries read per hop; max_hops;
    max_branch: objects followed per hop; max_answers: answers returned;
    include_candidates / include_contested: passed to ``memory.read``.
    """

    tau_key: float = 0.8
    tau_value: float = 0.8
    belief_threshold: float = 0.6
    tau_parse: float | None = None
    tau_parse_relation: float | None = None
    tau_parse_margin: float | None = None
    parse_noise_z: float = PARSE_NOISE_Z
    top_k: int = 8
    max_hops: int = 2
    max_branch: int = 8
    max_answers: int = 8
    max_subject_candidates: int = 5
    include_candidates: bool = False
    include_contested: bool = False


@dataclass
class Parse:
    """Structured question: subject candidates and the relation chain.

    subjects: entity labels to try in order (empty = unresolved subject);
    subject_text: the subject string from the question (template) or the
    cleaned-up label (learned); relations: property ids, chain order;
    method: "template" | "learned"; scores: clean-up cosines of the learned
    slots ({"s": .., "r1": .., ...}; empty for templates); template: the
    matched template text (or ""); checks: per learned slot the parse gate
    ({"label", "sim", "second", "second_sim", "margin", "threshold",
    "accepted", "rejected_by": "" | "tau_parse" | "margin"}); confident:
    False when a slot the parse uses (the subject, every relation up to and
    including the slot that ends the chain) did not pass its gate.
    """

    subjects: list[str]
    subject_text: str
    relations: list[str]
    method: str
    scores: dict[str, float] = field(default_factory=dict)
    template: str = ""
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    confident: bool = True

    def to_dict(self) -> dict[str, Any]:
        """JSON form used in the trace."""
        return {"method": self.method, "subjects": list(self.subjects), "subject_text": self.subject_text,
                "relations": list(self.relations), "scores": {k: float(v) for k, v in self.scores.items()},
                "template": self.template, "checks": {k: dict(v) for k, v in self.checks.items()},
                "confident": bool(self.confident)}


@dataclass
class Answer:
    """Reasoner output.

    text: best answer's display label, or ``ANSWER_UNKNOWN``;
    confidence: in [0, 1] (0 for an abstention) = product over hops of the
      best accepted entry's belief mean times the minimum similarity used
      (key and value similarities, and for a learned parse the clean-up
      cosines of the slots it used);
    trace: JSON-serialisable dict (INTERFACES_S11.md section 7);
    answers / answer_ids: every accepted answer (display labels / entity
      labels), best first; abstained: True when text is ``ANSWER_UNKNOWN``.
    """

    text: str
    confidence: float
    trace: dict[str, Any]
    answers: list[str] = field(default_factory=list)
    answer_ids: list[str] = field(default_factory=list)
    abstained: bool = True

    def to_dict(self) -> dict[str, Any]:
        """JSON form (text, confidence, answers, answer_ids, abstained, trace)."""
        return {"text": self.text, "confidence": float(self.confidence), "answers": list(self.answers),
                "answer_ids": list(self.answer_ids), "abstained": bool(self.abstained), "trace": self.trace}


def _compile_template(tpl: str) -> re.Pattern[str]:
    """Anchored regex of a question template: ``{s}`` -> ``(?P<s>.+?)``."""
    pre, post = tpl.split("{s}")
    return re.compile(re.escape(pre) + r"(?P<s>.+?)" + re.escape(post))


class Reasoner:
    """Parse -> retrieve -> chain -> check -> answer, with a trace."""

    def __init__(self, memory: AssociativeMemory, codebooks: Codebooks, labels: LabelIndex,
                 model: "UnifiedModel | None" = None, config: ReasonerConfig | None = None,
                 bank: "MemoryBank | None" = None):
        """memory: the AssociativeMemory read at every hop (live: edits are
        visible at once); codebooks: shared codes (dim = memory.dim); labels:
        display labels and subject resolution; model: needed only for
        ``parse_learned``; bank: optional ``MemoryBank`` passed to the model
        while it encodes the question. Builds the entity clean-up matrix
        (``labels.entities()``) and the relation matrix (``PROPERTIES`` +
        ``NO_RELATION``) once."""
        if memory.dim != codebooks.dim:
            raise ValueError(f"memory dim {memory.dim} != codebook dim {codebooks.dim}")
        self.memory = memory
        self.codebooks = codebooks
        self.labels = labels
        self.model = model
        self.config = config or ReasonerConfig()
        self.bank = bank
        self._entity_labels: list[str] = labels.entities()
        self._entity_pos = {lab: i for i, lab in enumerate(self._entity_labels)}
        # [Ne, K]: packed bits (hv.PackedCodes) for bipolar codes, shared by every reasoner over the same
        # labels; clean-up results are those of the float32 matrix (hv.similarity_matrix; PREREG.md A3)
        self._entity_matrix = codebooks.entity.code_matrix(self._entity_labels)
        self._relation_labels: list[str] = list(PROPERTIES) + [NO_RELATION]
        self._relation_matrix = codebooks.relation.get_many(self._relation_labels)  # [Nr, K]
        self._templates: list[tuple[re.Pattern[str], tuple[str, ...], str, int]] = []
        for p, tpl in TEMPLATES.items():
            self._templates.append((_compile_template(tpl), (p,), tpl, len(tpl) - 3))
        for p1, p2, tpl in COMPOSITIONS:
            self._templates.append((_compile_template(tpl), (p1, p2), tpl, len(tpl) - 3))
        self._index: dict[tuple[str, str], list[int]] | None = None
        self._children: dict[int, list[int]] = {}
        K = float(codebooks.dim)
        cfg = self.config
        #: Resolved learned-parse thresholds (see ``ReasonerConfig``).
        self.tau_parse_entity = float(cfg.tau_parse) if cfg.tau_parse is not None else \
            parse_noise_ceiling(len(self._entity_labels), int(K), cfg.parse_noise_z)
        self.tau_parse_relation = float(cfg.tau_parse_relation) if cfg.tau_parse_relation is not None else \
            parse_noise_ceiling(len(self._relation_labels), int(K), cfg.parse_noise_z)
        self.tau_parse_margin = float(cfg.tau_parse_margin) if cfg.tau_parse_margin is not None else \
            PARSE_MARGIN_SD / math.sqrt(K)

    def thresholds(self) -> dict[str, float]:
        """Checker thresholds as used (learned-parse values resolved)."""
        cfg = self.config
        return {"tau_key": cfg.tau_key, "tau_value": cfg.tau_value, "belief_threshold": cfg.belief_threshold,
                "tau_parse": self.tau_parse_entity, "tau_parse_relation": self.tau_parse_relation,
                "tau_parse_margin": self.tau_parse_margin}

    # ------------------------------------------------------------------ parse
    def parse_template(self, question: str) -> Parse | None:
        """Oracle parse with the eval-set templates.

        Tries every template of ``TEMPLATES`` (1 relation) and
        ``COMPOSITIONS`` (2 relations) as an anchored regex with ``{s}`` ->
        ``(?P<s>.+?)``; among matches prefers the template with the most
        literal characters whose subject resolves in ``labels``, else the
        most literal characters. Returns None when nothing matches. A subject
        that does not resolve gives ``subjects == []`` (answered "unknown").
        """
        q = " ".join(str(question).split())
        best: tuple[tuple[bool, int], int, str, list[str], tuple[str, ...], str] | None = None
        for order, (rx, rels, tpl, n_lit) in enumerate(self._templates):
            m = rx.fullmatch(q)
            if m is None:
                continue
            subj = m.group("s").strip()
            cands = self.labels.lookup(subj)
            rank = (bool(cands), n_lit)
            if best is None or rank > best[0]:  # strict: ties keep the earlier template
                best = (rank, order, subj, cands, rels, tpl)
        if best is None:
            return None
        _rank, _order, subj, cands, rels, tpl = best
        return Parse(subjects=cands[: self.config.max_subject_candidates], subject_text=subj,
                     relations=list(rels), method="template", scores={}, template=tpl)

    def _slot_check(self, vec: torch.Tensor, matrix: torch.Tensor, labels: Sequence[str],
                    threshold: float) -> dict[str, Any]:
        """Parse gate of one learned slot: clean ``vec`` ``[K]`` up against
        ``matrix`` and accept the best item only when its cosine is >=
        ``threshold`` and beats the second-best by ``tau_parse_margin``."""
        if matrix.shape[0] == 0:
            return {"label": "", "sim": 0.0, "second": "", "second_sim": 0.0, "margin": 0.0,
                    "threshold": float(threshold), "accepted": False, "rejected_by": "tau_parse"}
        idx, sc = hv.cleanup(vec.detach().float().cpu(), matrix, k=2)
        sim = float(sc[0])
        second, second_sim = (labels[int(idx[1])], float(sc[1])) if len(idx) > 1 else ("", -1.0)
        margin = sim - second_sim
        rej = "tau_parse" if sim < threshold else ("margin" if margin < self.tau_parse_margin else "")
        return {"label": labels[int(idx[0])], "sim": sim, "second": second, "second_sim": second_sim,
                "margin": margin, "threshold": float(threshold), "accepted": rej == "", "rejected_by": rej}

    def parse_from_codes(self, codes: Mapping[str, torch.Tensor], row: int = 0) -> Parse:
        """Learned parse of row ``row`` of ``parse_codes`` output (see
        ``parse_learned``)."""
        scores: dict[str, float] = {}
        checks: dict[str, dict[str, Any]] = {}
        sc = self._slot_check(codes["s"][row], self._entity_matrix, self._entity_labels, self.tau_parse_entity)
        checks["s"], scores["s"] = sc, sc["sim"]
        subject_text = (self.labels.label(sc["label"]) or sc["label"]) if sc["label"] else ""
        subjects = [sc["label"]] if sc["accepted"] else []
        confident = bool(sc["accepted"])
        slots = sorted((k for k in codes if re.fullmatch(r"r\d+", k)), key=lambda k: int(k[1:]))
        relations: list[str] = []
        for slot in slots:
            rc = self._slot_check(codes[slot][row], self._relation_matrix, self._relation_labels,
                                  self.tau_parse_relation)
            checks[slot], scores[slot] = rc, rc["sim"]
            if not rc["accepted"]:
                confident = False
                break
            if rc["label"] == NO_RELATION:
                break
            relations.append(rc["label"])
        return Parse(subjects=subjects, subject_text=subject_text, relations=relations[: self.config.max_hops],
                     method="learned", scores=scores, template="", checks=checks, confident=confident)

    def parse_learned(self, question: str) -> Parse:
        """Learned parse: ``model.parse_codes([question])``, clean up "s"
        against the entity matrix and "r1".."rR" against the relation matrix.

        Each slot passes its gate when the best clean-up cosine is >= its
        threshold (``tau_parse`` for "s", ``tau_parse_relation`` for the
        relation slots) and exceeds the second-best by ``tau_parse_margin``.
        The chain ends at the first slot that confidently cleans up to
        ``NO_RELATION``. A subject that does not pass gives ``subjects ==
        []``; any used slot that does not pass sets ``confident = False``, and
        ``answer_parse`` then answers "unknown" (reason ``below_tau_parse``).
        Raises RuntimeError when the reasoner has no model."""
        if self.model is None:
            raise RuntimeError("parse_learned needs a model with parse_codes")
        codes = self.model.parse_codes([question], memory=self.bank)
        return self.parse_from_codes(codes, 0)

    # ------------------------------------------------------------------ retrieve
    def _ensure_entity(self, label: str, display: str = "") -> None:
        """Add an entity label to the clean-up matrix (and the label index)
        if it is new (edits may introduce objects the index has not seen)."""
        if label in self._entity_pos:
            return
        if label not in self.labels:
            self.labels.add(label, display or display_of_literal(label))
        self._entity_pos[label] = len(self._entity_labels)
        self._entity_labels.append(label)
        vec = self.codebooks.entity.get(label)
        if isinstance(self._entity_matrix, hv.PackedCodes):   # a new matrix: the shared one is never changed
            self._entity_matrix = self._entity_matrix.appended(vec)
        else:
            self._entity_matrix = torch.cat([self._entity_matrix, vec[None, :]])

    def read_hop(self, subject: str, relation: str) -> dict[str, Any]:
        """One retrieval hop. Returns the hop trace dict (section 7) with every
        read entry and its checks; ``accepted`` lists the accepted object
        entity labels (best first: highest ``mean * min(key_sim, value_sim)``,
        ties by entry id)."""
        cfg = self.config
        hits = self.memory.read(key_code(self.codebooks, subject, relation), k=cfg.top_k,
                                include_candidates=cfg.include_candidates,
                                include_contested=cfg.include_contested)
        entries: list[dict[str, Any]] = []
        if hits and self._entity_matrix.shape[0] > 0:
            idx, vsim = hv.cleanup(torch.stack([h.value for h in hits]), self._entity_matrix, k=1)
            vals = [(self._entity_labels[int(i[0])], float(s[0])) for i, s in zip(idx, vsim)]
        else:
            vals = [("", 0.0) for _ in hits]
        for h, (val, vs) in zip(hits, vals):
            e = self.memory.get(h.id)
            ks, mean = float(h.score), float(h.mean)
            if ks < cfg.tau_key:
                rej = "key_sim"
            elif vs < cfg.tau_value:
                rej = "value_sim"
            elif mean < cfg.belief_threshold:
                rej = "belief"
            else:
                rej = ""
            entries.append({"id": int(h.id), "label": h.label, "source": e.source, "tier": tier_name(e.tier),
                            "mean": mean, "key_sim": ks, "value": val, "value_label": self.labels.label(val),
                            "value_sim": vs, "accepted": rej == "", "rejected_by": rej,
                            "source_pointer": e.source_pointer})
        best: dict[str, tuple[float, int]] = {}
        for ent in entries:
            if ent["accepted"]:
                score = ent["mean"] * min(ent["key_sim"], ent["value_sim"])
                cur = best.get(ent["value"])
                if cur is None or (score, -ent["id"]) > (cur[0], -cur[1]):
                    best[ent["value"]] = (score, ent["id"])
        accepted = sorted(best, key=lambda v: (-best[v][0], best[v][1]))
        return {"hop": 0, "subject": subject, "subject_label": self.labels.label(subject), "relation": relation,
                "entries": entries, "accepted": accepted}

    # ------------------------------------------------------------------ chain
    @staticmethod
    def _best_entry(hop: Mapping[str, Any], obj: str) -> Mapping[str, Any]:
        """Accepted entry of ``hop`` that supports ``obj`` best."""
        cands = [e for e in hop["entries"] if e["accepted"] and e["value"] == obj]
        return max(cands, key=lambda e: (e["mean"] * min(e["key_sim"], e["value_sim"]), -e["id"]))

    def _run_chain(self, subject: str, relations: Sequence[str]) -> tuple[dict[str, Any], dict[str, tuple[float, float, float]], str]:
        """Follow ``relations`` from ``subject``. Returns (chain trace,
        {answer: (confidence, product of means, min similarity)}, reason)."""
        cfg = self.config
        n = len(relations)
        branches: list[tuple[str, list[str], float, float]] = [(subject, [subject], 1.0, 1.0)]
        hops: list[dict[str, Any]] = []
        notes: list[str] = []
        for i, rel in enumerate(relations):
            new: list[tuple[str, list[str], float, float]] = []
            any_accepted = False
            hop_reasons: list[str] = []
            for ent, path, pm, ms in branches:
                hop = self.read_hop(ent, rel)
                hop["hop"] = i
                hops.append(hop)
                if not hop["entries"]:
                    hop_reasons.append("no_entry")
                elif not hop["accepted"]:
                    hop_reasons.append(_REJECT_REASON[hop["entries"][0]["rejected_by"]])
                for obj in hop["accepted"][: cfg.max_branch]:
                    any_accepted = True
                    e = self._best_entry(hop, obj)
                    if i < n - 1 and not is_qid(obj):
                        notes.append(f"hop {i}: {obj} is not an item and cannot be followed")
                        continue
                    if i < n - 1 and obj in path:
                        notes.append(f"hop {i}: {obj} repeats an entity of the chain")
                        continue
                    if i == n - 1 and n >= 2 and obj == subject:
                        notes.append(f"hop {i}: {obj} is the question subject")
                        continue
                    new.append((obj, path + [obj], pm * e["mean"], min(ms, e["key_sim"], e["value_sim"])))
            if i < n - 1 and len(new) > cfg.max_branch:
                new.sort(key=lambda b: (-(b[2] * b[3]), qid_sort_key(b[0])))
                notes.append(f"hop {i}: {len(new) - cfg.max_branch} branches beyond max_branch dropped")
                new = new[: cfg.max_branch]
            branches = new
            if not branches:
                if any_accepted:
                    reason = "chain_inconsistent"
                else:
                    reason = min(hop_reasons or ["no_entry"], key=_REASON_PRIORITY.index)
                notes.append(f"hop {i}: no accepted object ({reason})")
                chain = {"subject": subject, "consistent": False, "note": "; ".join(notes), "hops": hops}
                return chain, {}, reason
        results: dict[str, tuple[float, float, float]] = {}
        for obj, _path, pm, ms in branches:
            conf = pm * ms
            if obj not in results or conf > results[obj][0]:
                results[obj] = (conf, pm, ms)
        chain = {"subject": subject, "consistent": True, "note": "; ".join(notes) or "ok", "hops": hops}
        return chain, results, "ok"

    def answer_parse(self, parse: Parse | None, question: str = "", method: str = "") -> Answer:
        """Run retrieval, chaining and the checker on a parse.

        Consistent chain: every hop has >= 1 accepted entry; an object that
        is followed by another hop is a QID (not a literal); no entity repeats
        along a chain (an intermediate object is never the subject or an
        earlier object); for >= 2 hops the final answer differs from the
        question subject. The final object may equal the subject of its own
        hop (Wikidata self-facts such as "Japan, country, Japan" or a
        city-state that is its own capital). Subject candidates are tried in order; the first
        that yields an accepted answer wins. A learned parse that is not
        ``confident`` (a used slot below its parse threshold or margin) is
        answered "unknown" with reason ``below_tau_parse``, whatever the
        memory holds. Anything else -> "unknown". The confidence of a
        learned-parse answer uses min(chain similarity, clean-up cosine of
        every slot used). ``method`` names the parse method in the trace when
        ``parse`` is None. ``trace["answer_subject"]`` is the subject whose
        chain gave the answer ("" when abstaining).
        """
        cfg = self.config
        pdict = parse.to_dict() if parse is not None else {
            "method": method, "subjects": [], "subject_text": "", "relations": [], "scores": {}, "template": "",
            "checks": {}, "confident": True}
        trace: dict[str, Any] = {
            "question": question, "parse": pdict, "thresholds": self.thresholds(),
            "chains": [], "decision": "abstain", "reason": "no_parse", "answers": [], "answer_subject": ""}
        if parse is not None and not parse.confident:
            trace["reason"] = "below_tau_parse"
            trace["note"] = "learned parse not confident: " + ", ".join(
                f"{slot} {c['label'] or '-'} sim {c['sim']:.3f} margin {c['margin']:.3f} ({c['rejected_by']})"
                for slot, c in parse.checks.items() if not c["accepted"])
            return Answer(ANSWER_UNKNOWN, 0.0, trace)
        if parse is None or not parse.relations:
            return Answer(ANSWER_UNKNOWN, 0.0, trace)
        if len(parse.relations) > cfg.max_hops:
            trace["reason"] = "no_parse"
            trace["note"] = f"{len(parse.relations)} relations exceed max_hops {cfg.max_hops}"
            return Answer(ANSWER_UNKNOWN, 0.0, trace)
        if not parse.subjects:
            trace["reason"] = "subject_unresolved"
            return Answer(ANSWER_UNKNOWN, 0.0, trace)
        parse_sim = 1.0
        if parse.method == "learned":
            used = ["s"] + [f"r{j + 1}" for j in range(len(parse.relations))]
            parse_sim = min(float(parse.scores[k]) for k in used if k in parse.scores)
        reasons: list[str] = []
        for subj in parse.subjects[: cfg.max_subject_candidates]:
            chain, results, reason = self._run_chain(subj, parse.relations)
            trace["chains"].append(chain)
            if not results:
                reasons.append(reason)
                continue
            if parse_sim < 1.0:
                results = {o: (pm * min(ms, parse_sim), pm, min(ms, parse_sim)) for o, (_c, pm, ms) in results.items()}
            order = sorted(results, key=lambda o: (-results[o][0], qid_sort_key(o)))[: cfg.max_answers]
            texts = [self.labels.label(o) or display_of_literal(o) for o in order]
            trace["decision"], trace["reason"] = "answer", "ok"
            trace["answer_subject"] = subj
            trace["answers"] = [{"id": o, "label": t, "confidence": float(results[o][0]),
                                 "belief_product": float(results[o][1]), "min_sim": float(results[o][2])}
                                for o, t in zip(order, texts)]
            return Answer(texts[0], float(results[order[0]][0]), trace, answers=texts, answer_ids=list(order),
                          abstained=False)
        trace["reason"] = min(reasons, key=_REASON_PRIORITY.index) if reasons else "no_entry"
        return Answer(ANSWER_UNKNOWN, 0.0, trace)

    def answer(self, question: str, parse: str = "template") -> Answer:
        """Parse ``question`` with ``parse`` ("template" or "learned") and
        ``answer_parse`` it. The trace records the parse method."""
        if parse == "template":
            p = self.parse_template(question)
        elif parse == "learned":
            p = self.parse_learned(question)
        else:
            raise ValueError(f"parse must be 'template' or 'learned', got {parse!r}")
        return self.answer_parse(p, question, method=parse)

    # ------------------------------------------------------------------ edits
    def _build_index(self) -> None:
        """(s, p) -> entry ids and parent -> inverse-entry ids, from every
        entry's ``source_pointer`` (retracted entries included)."""
        index: dict[tuple[str, str], list[int]] = {}
        children: dict[int, list[int]] = {}
        entry_key: dict[int, tuple[str, str]] = {}
        for i in self.memory.ids():
            sp = self.memory.get(i).source_pointer
            if not isinstance(sp, dict):
                continue
            f = sp.get("fact")
            if isinstance(f, list) and len(f) == 3:
                entry_key[i] = (str(f[0]), str(f[1]))
                index.setdefault(entry_key[i], []).append(i)
            if sp.get("inverse_of") is not None:
                children.setdefault(int(sp["inverse_of"]), []).append(i)
        self._index, self._children, self._entry_key = index, children, entry_key
        self._index_size = (len(self.memory), self.memory.ids()[-1] if len(self.memory) else 0)

    def _reindex(self, ids: Iterable[int]) -> None:
        """Update the (s, p) index for the given entries only (their
        ``source_pointer["fact"]`` may have changed)."""
        if self._index is None:
            self._build_index()
            return
        for i in ids:
            old = self._entry_key.pop(i, None)
            if old is not None and i in self._index.get(old, []):
                self._index[old].remove(i)
            if i not in self.memory:
                continue
            sp = self.memory.get(i).source_pointer
            f = sp.get("fact") if isinstance(sp, dict) else None
            if isinstance(f, list) and len(f) == 3:
                self._entry_key[i] = (str(f[0]), str(f[1]))
                self._index.setdefault(self._entry_key[i], []).append(i)

    def refresh_index(self, ids: Iterable[int] | None = None) -> None:
        """Update the fact index after edits made outside this reasoner:
        only ``ids`` when given, else a full rebuild."""
        if ids is None:
            self._build_index()
        else:
            self._reindex(ids)

    def _matching(self, subject: str, relation: str, obj: str | None) -> list[int]:
        """Index lookup verified against the live entries."""
        out = []
        for i in (self._index or {}).get((subject, relation), []):
            if i not in self.memory:
                continue
            f = (self.memory.get(i).source_pointer or {}).get("fact")
            if isinstance(f, list) and len(f) == 3 and f[0] == subject and f[1] == relation \
                    and (obj is None or f[2] == obj):
                out.append(i)
        return out

    def find_entries(self, subject: str, relation: str, obj: str | None = None) -> list[int]:
        """Entry ids whose ``source_pointer["fact"]`` matches (s, p[, o])
        (includes inverse entries' own triples and retracted entries), in
        ascending id order. Used by edits and evals. The index is rebuilt
        when the memory grew or when a lookup finds nothing."""
        size = (len(self.memory), self.memory.ids()[-1] if len(self.memory) else 0)
        if self._index is None or size != getattr(self, "_index_size", None):
            self._build_index()
        out = self._matching(subject, relation, obj)
        if not out:
            self._build_index()
            out = self._matching(subject, relation, obj)
        return sorted(out)

    def inverse_entries(self, entry_id: int) -> list[int]:
        """Ids of the inverse entries written for ``entry_id`` (symmetric facts)."""
        if self._index is None:
            self._build_index()
        return sorted(i for i in self._children.get(int(entry_id), []) if i in self.memory)

    def edit_fact(self, subject: str, relation: str, old_obj: str, new_obj: str, *,
                  source: str = "user-edit", tier: int | str = "A", licence: int | str = "owner") -> int:
        """Point the entry of (s, p, old) at ``new_obj`` with
        ``memory.edit(id, value=..., label=..., source_pointer=..., source=..., tier=..., licence=...)``
        (no retraining; visible to the next ``answer``). Returns the entry id.
        Raises KeyError if no entry matches.

        The first non-retracted matching entry is edited. Its new
        ``source_pointer`` keeps the old fields, sets ``"fact"`` to
        ``[s, p, new]`` and appends ``[s, p, old]`` to ``"edited_from"``.
        For a symmetric property with a QID ``new_obj``, the inverse entries
        written for it are re-keyed to ``(new, p, s)`` in the same way, so
        the inverse direction stays consistent.
        """
        ids = [i for i in self.find_entries(subject, relation, old_obj) if not self.memory.get(i).retracted]
        if not ids:
            raise KeyError(f"no readable entry for ({subject}, {relation}, {old_obj})")
        eid = ids[0]
        new_lab = entity_label(new_obj)
        self._ensure_entity(new_lab)
        s_disp = self.labels.label(subject) or subject
        n_disp = self.labels.label(new_lab) or display_of_literal(new_lab)
        e = self.memory.get(eid)
        sp = dict(e.source_pointer) if isinstance(e.source_pointer, dict) else {}
        sp["edited_from"] = list(sp.get("edited_from", [])) + [[subject, relation, old_obj]]
        sp["fact"] = [subject, relation, new_obj]
        self.memory.edit(eid, value=value_code(self.codebooks, new_obj), label=f"{s_disp} | {relation} | {n_disp}",
                         source_pointer=sp, source=source, tier=tier, licence=licence)
        touched = [eid]
        if relation in SYMMETRIC_PROPERTIES and is_qid(new_obj):
            for child in self.inverse_entries(eid):
                touched.append(child)
                c = self.memory.get(child)
                if c.retracted:
                    continue
                csp = dict(c.source_pointer) if isinstance(c.source_pointer, dict) else {}
                csp["edited_from"] = list(csp.get("edited_from", [])) + [list(csp.get("fact", []))]
                csp["fact"] = [new_obj, relation, subject]
                self.memory.edit(child, key=key_code(self.codebooks, new_obj, relation),
                                 label=f"{n_disp} | {relation} | {s_disp}", source_pointer=csp,
                                 source=source, tier=tier, licence=licence)
        self._reindex(touched)
        return eid


# --------------------------------------------------------------------------- parse calibration

def _quantile(values: Sequence[float], q: float) -> float:
    """``np.quantile(values, q, method="higher")``, NaN for no values."""
    return float(np.quantile(np.asarray(values, dtype=np.float64), q, method="higher")) if len(values) else float("nan")


def calibrate_parse_thresholds(reasoner: Reasoner, examples: Sequence[tuple[str, str, Sequence[str]]],
                               far: float = 0.01, batch: int = 64) -> dict[str, Any]:
    """Calibrate the learned-parse thresholds on training questions.

    examples: ``(question, subject entity label, [relation, ...])`` with the
      true parse (questions built from ``facts_train``; never eval questions).
    far: target false-accept rate of a slot whose best clean-up is a wrong
      codebook item.

    For every example and slot (subject over the entity codebook; relation
    slot j over the relation codebook, target ``relations[j]`` or
    ``NO_RELATION``) the clean-up cosine of the true item ("positive") and
    the best cosine over every other item ("impostor") are measured. A
    wrong slot is accepted only when its impostor cosine reaches the
    threshold, so

        tau = max(parse_noise_ceiling(items, K), quantile(impostor, 1 - far))

    bounds the measured false-accept rate by ``far``. Returns
    {"n", "far_target", "tau_parse", "tau_parse_relation",
    "tau_parse_margin", "noise_ceiling": {"entity", "relation"},
    "entity" / "relation": {"n", "positive_median", "positive_q10",
    "impostor_median", "impostor_q99", "top1_rate" (true item is the best),
    "accept_rate" (true item best AND gate passed), "false_accept_rate"
    (wrong item best AND gate passed)}, "config": ReasonerConfig fields to
    set}. Slots whose true item is not in the codebook are skipped.
    Deterministic for a deterministic model.
    """
    if reasoner.model is None:
        raise RuntimeError("calibrate_parse_thresholds needs a reasoner with a model")
    if not 0.0 < far < 1.0:
        raise ValueError("far must be in (0, 1)")
    K = reasoner.codebooks.dim
    ent_pos = {lab: i for i, lab in enumerate(reasoner._entity_labels)}
    rel_pos = {lab: i for i, lab in enumerate(reasoner._relation_labels)}
    acc: dict[str, dict[str, list[float]]] = {
        "entity": {"pos": [], "imp": [], "top1": [], "margin_pos": [], "margin_imp": []},
        "relation": {"pos": [], "imp": [], "top1": [], "margin_pos": [], "margin_imp": []}}

    def measure(kind: str, vecs: torch.Tensor, matrix: torch.Tensor, gold: list[int]) -> None:
        sims = hv.similarity_matrix(vecs.detach().float().cpu(), matrix)        # [n, items]
        for row, g in enumerate(gold):
            if g < 0:
                continue
            s = sims[row]
            pos = float(s[g])
            other = s.clone()
            other[g] = -float("inf")
            imp_v, imp_i = other.topk(min(2, other.numel()))
            imp = float(imp_v[0])
            third = float(imp_v[1]) if imp_v.numel() > 1 else -1.0
            a = acc[kind]
            a["pos"].append(pos)
            a["imp"].append(imp)
            a["top1"].append(1.0 if pos > imp else 0.0)
            a["margin_pos"].append(pos - imp)                       # gap when the true item is best
            a["margin_imp"].append(imp - max(pos, third))           # gap when the impostor is best

    ex = list(examples)
    for b0 in range(0, len(ex), batch):
        part = ex[b0:b0 + batch]
        codes = reasoner.model.parse_codes([q for q, _s, _r in part], memory=reasoner.bank)
        measure("entity", codes["s"], reasoner._entity_matrix, [ent_pos.get(s, -1) for _q, s, _r in part])
        slots = sorted((k for k in codes if re.fullmatch(r"r\d+", k)), key=lambda k: int(k[1:]))
        for j, slot in enumerate(slots):
            gold = [rel_pos.get(list(r)[j] if j < len(r) else NO_RELATION, -1) for _q, _s, r in part]
            measure("relation", codes[slot], reasoner._relation_matrix, gold)

    margin = reasoner.tau_parse_margin
    cfg = reasoner.config
    floors = {"entity": parse_noise_ceiling(len(reasoner._entity_labels), K, cfg.parse_noise_z),
              "relation": parse_noise_ceiling(len(reasoner._relation_labels), K, cfg.parse_noise_z)}
    out: dict[str, Any] = {"n": len(ex), "far_target": float(far), "tau_parse_margin": margin,
                           "noise_ceiling": floors}
    for kind in ("entity", "relation"):
        a = acc[kind]
        q = _quantile(a["imp"], 1.0 - far)
        tau = max(floors[kind], float(np.nextafter(q, np.inf))) if not math.isnan(q) else floors[kind]
        n = len(a["pos"])
        acc_ok = sum(1 for p, t, m in zip(a["pos"], a["top1"], a["margin_pos"]) if t and p >= tau and m >= margin)
        fa = sum(1 for i, t, m in zip(a["imp"], a["top1"], a["margin_imp"]) if not t and i >= tau and m >= margin)
        out[kind] = {"n": n, "positive_median": _quantile(a["pos"], 0.5), "positive_q10": _quantile(a["pos"], 0.1),
                     "impostor_median": _quantile(a["imp"], 0.5), "impostor_q99": _quantile(a["imp"], 0.99),
                     "impostor_quantile": q, "top1_rate": (sum(a["top1"]) / n) if n else float("nan"),
                     "accept_rate": acc_ok / n if n else float("nan"),
                     "false_accept_rate": fa / n if n else float("nan"), "tau": tau}
    out["tau_parse"] = out["entity"]["tau"]
    out["tau_parse_relation"] = out["relation"]["tau"]
    out["config"] = {"tau_parse": out["tau_parse"], "tau_parse_relation": out["tau_parse_relation"],
                     "tau_parse_margin": margin}
    return out


def calibrated_config(config: ReasonerConfig | None, calibration: Mapping[str, Any]) -> ReasonerConfig:
    """``config`` (default ``ReasonerConfig()``) with the thresholds of a
    ``calibrate_parse_thresholds`` result."""
    return replace(config or ReasonerConfig(), **dict(calibration["config"]))
