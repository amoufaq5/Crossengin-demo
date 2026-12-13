"""Leakage-controlled evaluation sets built from the Wikidata fact set.

Subject roles (by sha256 of the subject QID, buckets of 1/10000):

* ``train``      (85%) -- facts may be loaded into memory / used for training;
* ``heldout``    (10%) -- facts never go into memory; 1-hop QA comes from them;
* ``adaptation`` (5%)  -- facts withheld from memory *and* (via an exclusion
  list) from training text; introduced later to measure adaptation.

Sets written to ``<out>/eval`` (JSONL, one object per line):

* ``qa_1hop.jsonl``    -- one question per heldout (subject, property); gold =
  all objects of that pair.
* ``qa_2hop.jsonl``    -- composition of two facts (s p1 x, x p2 c) from train or
  heldout subjects, kept only if no stored fact links s to any answer c
  (and c != s), i.e. the answer must be derived, not looked up.
* ``qa_unknown.jsonl`` -- gold ``"unknown"``: (a) a real subject with a
  plausible property it has no fact for in the *full* fact set (the subject's
  fact set is complete, see ``ucm.data.wikidata``) and whose answer cannot
  be composed either (no ``(s p1 x, x p c)`` chain for any ``p1`` in
  ``DERIVING_PROPERTIES[p]``, and every such bridge ``x`` has a complete fact
  set), (b) fabricated entity names that match no label or title.
* ``edit_pairs.jsonl`` -- a train fact plus a plausible alternative object
  (same property, sharing an ``instance of`` class with the old object when
  possible) for the edit-immediacy test.
* ``adaptation.jsonl`` -- QA over adaptation facts.
* ``facts_{train,heldout,adaptation}.jsonl`` -- the fact split itself.
* ``facts_withheld.jsonl`` -- facts of a symmetric property (``P47``) whose
  subject's role would let them into memory but whose object is a heldout
  (or, from a train subject, adaptation) subject: storing them would answer
  that subject's 1-hop question through the inverse, so they are kept out of
  every loadable part.
* ``adaptation_exclude_titles.txt`` -- articles a training loader must skip.
* ``marked_articles.tsv`` -- heldout/adaptation subject articles (marked,
  *not* removed from the shards).

Choice on text leakage: heldout subjects' articles stay in the training byte
shards (removing them would remove ~10% of general text and bias the corpus).
The overlap is made explicit and measurable instead: ``leakage_report()``
counts heldout facts whose answer sentence occurs in train-split text, and
checks every hard no-leak rule (returns ``ok``). Adaptation articles are
excluded by the loader through ``adaptation_exclude_titles.txt``.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from .wikidata import Entity, Fact, PROPERTIES, SYMMETRIC_PROPERTIES, qid_sort_key

ROLE_BUCKETS = (8_500, 1_000, 500)  # train / heldout / adaptation, out of 10000
UNKNOWN = "unknown"
DEFAULT_SEED = 1234
MAX_EDIT_PAIRS = 2_000
MAX_UNKNOWN_ABSENT = 2_000
ABSENT_MIN_SHARE = 0.25
ABSENT_MIN_CLASS = 3
# Properties whose object pool is mixed-type: edit alternatives must share a class.
HETEROGENEOUS_PROPERTIES = frozenset({"P31", "P279"})

TEMPLATES = {
    "P31": "What kind of thing is {s}?",
    "P279": "What is {s} a type of?",
    "P17": "Which country is {s} in?",
    "P36": "What is the capital of {s}?",
    "P47": "What does {s} share a border with?",
    "P30": "Which continent is {s} on?",
    "P19": "Where was {s} born?",
    "P27": "What is the country of citizenship of {s}?",
    "P106": "What is the occupation of {s}?",
    "P50": "Who is the author of {s}?",
    "P1086": "What is the atomic number of {s}?",
    "P37": "What is the official language of {s}?",
    "P38": "What is the currency of {s}?",
}

# (first property, second property, question template)
COMPOSITIONS: tuple[tuple[str, str, str], ...] = (
    ("P19", "P17", "In which country is the place where {s} was born?"),
    ("P19", "P30", "On which continent is the place where {s} was born?"),
    ("P27", "P36", "What is the capital of the country of citizenship of {s}?"),
    ("P27", "P30", "On which continent is the country of citizenship of {s}?"),
    ("P27", "P37", "What is the official language of the country of citizenship of {s}?"),
    ("P27", "P38", "What is the currency of the country of citizenship of {s}?"),
    ("P17", "P36", "What is the capital of the country where {s} is?"),
    ("P17", "P30", "On which continent is the country where {s} is?"),
    ("P17", "P37", "What is the official language of the country where {s} is?"),
    ("P17", "P38", "What is the currency of the country where {s} is?"),
    ("P50", "P27", "What is the country of citizenship of the author of {s}?"),
    ("P50", "P19", "Where was the author of {s} born?"),
    ("P36", "P30", "On which continent is the capital of {s}?"),
)

# For each property p, the first hops p1 such that (s p1 x, x p c) is read as
# an answer to "s p ?" (every composition in COMPOSITIONS ending in p; this
# includes P30/P36/P37/P38 through P17 and P27). An "unknown" question about
# (s, p) must have no such chain. Erring wide only drops candidate questions.
DERIVING_PROPERTIES: dict[str, frozenset[str]] = {
    p2: frozenset(p1 for p1, q2, _ in COMPOSITIONS if q2 == p2) for _, p2, _ in COMPOSITIONS
}

# Properties used for questions about fabricated entities.
FABRICATED_PROPERTIES = ("P17", "P36", "P19", "P27", "P106", "P50", "P30", "P38")
_SYLLABLES = ("ka", "lo", "ve", "mir", "dra", "sen", "tu", "bel", "qua", "zor", "nim", "pha",
              "rel", "os", "tav", "ein", "gul", "mar", "ith", "vo", "sha", "drel", "kun", "ry")

EVAL_FILES = ("facts_train.jsonl", "facts_heldout.jsonl", "facts_adaptation.jsonl", "facts_withheld.jsonl",
              "qa_1hop.jsonl",
              "qa_2hop.jsonl", "qa_unknown.jsonl", "edit_pairs.jsonl", "adaptation.jsonl",
              "adaptation_exclude_titles.txt", "marked_articles.tsv")


# --------------------------------------------------------------------------- roles


def _h(key: str) -> int:
    """64-bit integer from sha256(UTF-8 key)."""
    return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")


def subject_role(qid: str, buckets: Sequence[int] = ROLE_BUCKETS) -> str:
    """Role of a subject QID: ``train``, ``heldout`` or ``adaptation`` (from sha256(qid))."""
    b = _h(qid) % 10_000
    if b < buckets[0]:
        return "train"
    if b < buckets[0] + buckets[1]:
        return "heldout"
    return "adaptation"


def withheld_symmetric(f: Fact, buckets: Sequence[int] = ROLE_BUCKETS) -> bool:
    """True if ``f`` is a symmetric-property fact whose inverse would leak a
    withheld subject's fact: subject train/adaptation and object heldout, or
    subject train and object adaptation (train facts may go into memory at
    once, adaptation facts later, heldout facts never)."""
    if f.property not in SYMMETRIC_PROPERTIES or not f.object_is_item:
        return False
    rs, ro = subject_role(f.subject_qid, buckets), subject_role(f.obj, buckets)
    return (rs in ("train", "adaptation") and ro == "heldout") or (rs == "train" and ro == "adaptation")


def split_facts(facts: Iterable[Fact], buckets: Sequence[int] = ROLE_BUCKETS) -> dict[str, list[Fact]]:
    """Split facts by subject role; all facts of one subject land in the same part,
    except symmetric-property facts that ``withheld_symmetric`` flags, which go
    to ``withheld`` (never loaded into memory)."""
    out: dict[str, list[Fact]] = {"train": [], "heldout": [], "adaptation": [], "withheld": []}
    for f in facts:
        out["withheld" if withheld_symmetric(f, buckets) else subject_role(f.subject_qid, buckets)].append(f)
    return out


def derivable_objects(s: str, p: str, objects: Callable[[str, str], Iterable[str]]) -> set[str]:
    """Objects ``c`` reachable as ``s p1 x, x p c`` for ``p1`` in ``DERIVING_PROPERTIES[p]``."""
    out: set[str] = set()
    for p1 in DERIVING_PROPERTIES.get(p, ()):
        for x in objects(s, p1):
            out.update(objects(x, p))
    return out


def _rid(kind: str, *parts: str) -> str:
    """Stable record id: kind plus 12 hex chars of sha256 over the parts."""
    return f"{kind}-" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:12]


def _fact_dict(f: Fact) -> dict:
    """JSON form of a fact."""
    return {"subject": f.subject_qid, "subject_label": f.subject_label, "property": f.property,
            "object": f.obj, "object_label": f.object_label}


# --------------------------------------------------------------------------- fact tables


class FactTable:
    """Indexes over a fact list: by (s, p), objects per subject, P31/P279 classes, labels."""

    def __init__(self, facts: Iterable[Fact], entities: dict[str, Entity]):
        self.facts = list(facts)
        self.entities = entities
        self.keys = {f.key for f in self.facts}
        self.by_sp: dict[tuple[str, str], list[Fact]] = defaultdict(list)
        self.props: dict[str, set[str]] = defaultdict(set)
        self.objects_of: dict[str, set[str]] = defaultdict(set)
        self.label: dict[str, str] = {}
        for f in self.facts:
            self.by_sp[(f.subject_qid, f.property)].append(f)
            self.props[f.subject_qid].add(f.property)
            self.objects_of[f.subject_qid].add(f.obj)
            self.label.setdefault(f.subject_qid, f.subject_label)
            if f.object_label:
                self.label.setdefault(f.obj, f.object_label)
        for q, e in entities.items():
            if e.label:
                self.label[q] = e.label
        self.classes: dict[str, set[str]] = defaultdict(set)
        self.superclasses: dict[str, set[str]] = defaultdict(set)
        for f in self.facts:
            if f.property == "P31":
                self.classes[f.subject_qid].add(f.obj)
            elif f.property == "P279":
                self.superclasses[f.subject_qid].add(f.obj)

    def types(self, qid: str) -> set[str]:
        """Classes of ``qid``: objects of its P31 and P279 facts."""
        return self.classes.get(qid, set()) | self.superclasses.get(qid, set())

    def complete(self, qid: str) -> bool:
        """True if ``qid``'s fact set was fetched in full (or, without entity info, it has facts)."""
        e = self.entities.get(qid)
        return e.fetched if e is not None else qid in self.props

    def objects(self, s: str, p: str) -> list[str]:
        """Objects of (s, p) in stored order."""
        return [f.obj for f in self.by_sp.get((s, p), [])]


def _qa_record(kind: str, s: str, p: str, table: FactTable, role: str) -> Optional[dict]:
    """1-hop style QA record for (s, p); None if the subject or every object lacks a label."""
    fs = table.by_sp.get((s, p), [])
    labels = sorted({f.object_label for f in fs if f.object_label})
    s_label = table.label.get(s, "")
    if not fs or not labels or not s_label:
        return None
    return {
        "id": _rid(kind, s, p), "kind": kind, "question": TEMPLATES[p].format(s=s_label),
        "subject": s, "subject_label": s_label, "property": p, "answers": labels,
        "answer_ids": sorted({f.obj for f in fs}, key=qid_sort_key), "role": role,
    }


# --------------------------------------------------------------------------- builders


def build_one_hop(heldout: Sequence[Fact], table: FactTable, kind: str = "1hop", role: str = "heldout") -> list[dict]:
    """QA records for every (subject, property) of ``heldout`` facts."""
    pairs = sorted({(f.subject_qid, f.property) for f in heldout}, key=lambda x: (qid_sort_key(x[0]), x[1]))
    out = []
    for s, p in pairs:
        r = _qa_record(kind, s, p, table, role)
        if r is not None:
            out.append(r)
    return out


def build_two_hop(table: FactTable, roles: dict[str, str]) -> tuple[list[dict], dict]:
    """2-hop QA by composing (s p1 x) and (x p2 c) over train/heldout subjects.

    A (s, p1, p2) group is kept only if every bridge x is a non-adaptation
    subject with a complete fact set, there is at least one answer c, and no
    answer c equals s or is linked to s by any stored fact.
    """
    out: list[dict] = []
    stats = {"candidates": 0, "dropped_answer_stored": 0, "dropped_incomplete_bridge": 0}
    subjects = sorted({f.subject_qid for f in table.facts if roles[f.subject_qid] != "adaptation"},
                      key=qid_sort_key)
    for s in subjects:
        s_label = table.label.get(s, "")
        if not s_label:
            continue
        for p1, p2, tpl in COMPOSITIONS:
            xs = [x for x in table.objects(s, p1) if x.startswith("Q")]
            if not xs:
                continue
            if any(roles.get(x, "adaptation") == "adaptation" or not table.complete(x) for x in xs):
                if any((x, p2) in table.by_sp for x in xs):
                    stats["dropped_incomplete_bridge"] += 1
                continue
            chain = [(x, c) for x in xs for c in table.objects(x, p2)]
            if not chain:
                continue
            stats["candidates"] += 1
            answers = {c for _, c in chain}
            if s in answers or answers & table.objects_of[s]:
                stats["dropped_answer_stored"] += 1
                continue
            labels = sorted({table.label.get(c, "") for c in answers} - {""})
            if not labels:
                continue
            out.append({
                "id": _rid("2hop", s, p1, p2), "kind": "2hop", "question": tpl.format(s=s_label),
                "subject": s, "subject_label": s_label, "properties": [p1, p2], "answers": labels,
                "answer_ids": sorted(answers, key=qid_sort_key),
                "bridges": sorted(set(xs), key=qid_sort_key),
                "support": [[s, p1, x] for x in sorted(set(xs), key=qid_sort_key)]
                           + [[x, p2, c] for x, c in sorted(set(chain))],
                "hop_roles": [roles[s], sorted({roles[x] for x in xs})],
            })
    return out, stats


def fabricated_names(n: int, taken: set[str], seed: int = DEFAULT_SEED) -> list[str]:
    """``n`` invented two-word names (seeded) whose lower-case form is not in ``taken``."""
    rng = random.Random(seed)
    out: list[str] = []
    seen = set(taken)
    while len(out) < n:
        words = []
        for _ in range(2):
            w = "".join(rng.choice(_SYLLABLES) for _ in range(rng.randint(2, 3)))
            words.append(w.capitalize())
        name = " ".join(words)
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name)
    return out


def build_unknown(
    table: FactTable,
    roles: dict[str, str],
    n_absent: int,
    n_fabricated: Optional[int] = None,
    seed: int = DEFAULT_SEED,
) -> list[dict]:
    """Unanswerable questions with gold ``"unknown"``.

    (a) ``absent``: a non-adaptation subject with a complete fact set and a
    property it has no fact for, although at least ``ABSENT_MIN_SHARE`` of
    the subjects of one of its classes (a class with at least
    ``ABSENT_MIN_CLASS`` subjects) have that property -- so the question is
    plausible. A property is not used when its answer can be composed from
    the fact set (``derivable_objects``, e.g. a city's continent through its
    country), or when a bridge ``x`` of such a composition has an incomplete
    fact set (the chain cannot be ruled out). (b) ``fabricated``: invented
    names (no match among labels or titles) asked with a common property.
    """
    class_size: Counter[str] = Counter()
    class_prop: dict[str, Counter[str]] = defaultdict(Counter)
    for s, cls in table.classes.items():
        for c in cls:
            class_size[c] += 1
            class_prop[c].update(table.props[s])
    class_props = {c: {p for p, n in class_prop[c].items() if n >= ABSENT_MIN_SHARE * class_size[c]}
                   for c in class_size if class_size[c] >= ABSENT_MIN_CLASS}
    subjects = sorted({f.subject_qid for f in table.facts
                       if roles[f.subject_qid] != "adaptation" and table.complete(f.subject_qid)},
                      key=lambda q: _h("unknown|" + q))
    out = []
    for s in subjects:
        if len(out) >= n_absent:
            break
        s_label = table.label.get(s, "")
        if not s_label:
            continue
        cand = set()
        for c in table.classes.get(s, ()):
            cand |= class_props.get(c, set())
        cand -= table.props[s]
        cand -= {"P31", "P279"}
        cand = {p for p in cand if not _composable(s, p, table)}
        if not cand:
            continue
        cand_l = sorted(cand, key=lambda p: int(p[1:]))
        p = cand_l[_h(f"prop|{s}") % len(cand_l)]
        out.append({"id": _rid("unknown", s, p), "kind": "unknown", "reason": "absent",
                    "question": TEMPLATES[p].format(s=s_label), "subject": s, "subject_label": s_label,
                    "property": p, "answers": [UNKNOWN]})
    if n_fabricated is None:  # default: one fabricated per three absent, at least 10
        n_fabricated = max(10, len(out) // 3)
    taken = {v.lower() for v in table.label.values()} | {e.title.lower() for e in table.entities.values()}
    rng = random.Random(seed + 1)
    for name in fabricated_names(n_fabricated, taken, seed):
        p = rng.choice(FABRICATED_PROPERTIES)
        out.append({"id": _rid("unknown", "fab", name, p), "kind": "unknown", "reason": "fabricated",
                    "question": TEMPLATES[p].format(s=name), "subject": None, "subject_label": name,
                    "property": p, "answers": [UNKNOWN]})
    return out


def _composable(s: str, p: str, table: FactTable) -> bool:
    """True if "s p ?" may be answerable by composition: some chain reaches an
    object, or a bridge with an incomplete fact set leaves it open."""
    for p1 in DERIVING_PROPERTIES.get(p, ()):
        for x in table.objects(s, p1):
            if table.objects(x, p) or (x.startswith("Q") and not table.complete(x)):
                return True
    return False


def build_edit_pairs(train: Sequence[Fact], table: FactTable, limit: int = MAX_EDIT_PAIRS) -> list[dict]:
    """Edit pairs: (train fact, plausible alternative object) one per (subject, property).

    Alternatives come from the objects of the same property elsewhere in the
    fact set, excluding the pair's own gold objects and the subject; ones that
    share a P31/P279 class with the old object are preferred
    (``type_basis = "shared_class"``), otherwise ``"same_property"`` -- except
    for the mixed-type properties P31/P279, where pairs without a shared
    class are skipped.
    """
    pool: dict[str, list[str]] = defaultdict(list)
    for p, objs in _objects_by_property(table).items():
        pool[p] = sorted(objs, key=qid_sort_key)
    groups: dict[tuple[str, str], list[Fact]] = defaultdict(list)
    for f in train:
        if f.object_label and table.label.get(f.subject_qid):
            groups[(f.subject_qid, f.property)].append(f)
    keys = sorted(groups, key=lambda k: _h("edit|" + k[0] + "|" + k[1]))
    out = []
    for s, p in keys:
        if len(out) >= limit:
            break
        fs = sorted(groups[(s, p)], key=lambda f: qid_sort_key(f.obj))
        old = fs[_h(f"old|{s}|{p}") % len(fs)]
        gold = set(table.objects(s, p))
        cands = [o for o in pool[p] if o not in gold and o != s and table.label.get(o)]
        if not cands:
            continue
        old_cls = table.types(old.obj)
        typed = [o for o in cands if table.types(o) & old_cls]
        if not typed and p in HETEROGENEOUS_PROPERTIES:
            continue
        basis = "shared_class" if typed else "same_property"
        choice = (typed or cands)[_h(f"new|{s}|{p}") % len(typed or cands)]
        out.append({
            "id": _rid("edit", s, p, old.obj, choice), "kind": "edit", "subject": s,
            "subject_label": table.label[s], "property": p, "question": TEMPLATES[p].format(s=table.label[s]),
            "old_object": old.obj, "old_answer": old.object_label,
            "new_object": choice, "new_answer": table.label[choice], "type_basis": basis,
        })
    return out


def _objects_by_property(table: FactTable) -> dict[str, set[str]]:
    """Distinct objects per property over the full fact set."""
    out: dict[str, set[str]] = defaultdict(set)
    for f in table.facts:
        out[f.property].add(f.obj)
    return out


# --------------------------------------------------------------------------- IO


def _write_jsonl(path: Path, rows: Iterable[dict]) -> int:
    """Write rows as JSONL (sorted keys, UTF-8); return the row count."""
    n = 0
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
            n += 1
    return n


def read_jsonl(path: Path | str) -> list[dict]:
    """Read a JSONL file into a list of dicts."""
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def build_evalsets(
    facts: Sequence[Fact],
    entities: dict[str, Entity],
    out_dir: Path | str,
    seed: int = DEFAULT_SEED,
    buckets: Sequence[int] = ROLE_BUCKETS,
    log: Callable[[str], None] = print,
) -> dict:
    """Build every eval file in ``out_dir`` and write ``manifest.json`` (counts + sha256).

    The input order of ``facts`` does not matter (they are sorted first).
    """
    from .wiki import sha256_file
    from .wikidata import sort_facts

    facts = sort_facts(facts)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    table = FactTable(facts, entities)
    parts = split_facts(facts, buckets)
    every_qid = set(table.label) | set(entities) | {f.subject_qid for f in facts}
    roles = {q: subject_role(q, buckets) for q in every_qid if q.startswith("Q")}

    one_hop = build_one_hop(parts["heldout"], table)
    two_hop, two_stats = build_two_hop(table, roles)
    n_absent = min(MAX_UNKNOWN_ABSENT, max(20, len(one_hop)))
    unknown = build_unknown(table, roles, n_absent=n_absent, seed=seed)
    edits = build_edit_pairs(parts["train"], table)
    adaptation = build_one_hop(parts["adaptation"], table, kind="adapt", role="adaptation")

    counts = {}
    for role in ("train", "heldout", "adaptation", "withheld"):
        counts[f"facts_{role}"] = _write_jsonl(out_dir / f"facts_{role}.jsonl", map(_fact_dict, parts[role]))
    counts["qa_1hop"] = _write_jsonl(out_dir / "qa_1hop.jsonl", one_hop)
    counts["qa_2hop"] = _write_jsonl(out_dir / "qa_2hop.jsonl", two_hop)
    counts["qa_unknown"] = _write_jsonl(out_dir / "qa_unknown.jsonl", unknown)
    counts["qa_unknown_absent"] = sum(r["reason"] == "absent" for r in unknown)
    counts["qa_unknown_fabricated"] = sum(r["reason"] == "fabricated" for r in unknown)
    counts["edit_pairs"] = _write_jsonl(out_dir / "edit_pairs.jsonl", edits)
    counts["edit_pairs_shared_class"] = sum(r["type_basis"] == "shared_class" for r in edits)
    counts["adaptation"] = _write_jsonl(out_dir / "adaptation.jsonl", adaptation)

    adapt_subjects = sorted({f.subject_qid for f in parts["adaptation"]}, key=qid_sort_key)
    exclude = sorted({entities[q].title for q in adapt_subjects if q in entities and entities[q].title})
    (out_dir / "adaptation_exclude_titles.txt").write_text("".join(t + "\n" for t in exclude), encoding="utf-8")
    counts["adaptation_exclude_titles"] = len(exclude)
    marked = []
    for role in ("heldout", "adaptation"):
        for q in sorted({f.subject_qid for f in parts[role]}, key=qid_sort_key):
            e = entities.get(q)
            if e is not None and e.title:
                marked.append(f"{e.title}\t{q}\t{role}\n")
    (out_dir / "marked_articles.tsv").write_text("title\tqid\trole\n" + "".join(marked), encoding="utf-8")
    counts["marked_articles"] = len(marked)

    manifest = {
        "step": "evalsets",
        "role_buckets": {"train": buckets[0], "heldout": buckets[1], "adaptation": buckets[2], "of": 10_000},
        "seed": seed,
        "counts": counts,
        "two_hop_stats": two_stats,
        "files": {n: sha256_file(out_dir / n) for n in EVAL_FILES},
        "text_leakage_policy": "heldout subject articles stay in training shards and are marked "
                               "(marked_articles.tsv); adaptation articles must be skipped via "
                               "adaptation_exclude_titles.txt; adaptation-subject alignments carry "
                               "split 'excluded'; see leakage_report()",
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    log("evalsets: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return manifest


# --------------------------------------------------------------------------- leakage


def compute_leakage(
    facts: Sequence[Fact],
    sets: dict[str, list[dict]],
    title_split: Optional[dict[str, str]] = None,
    entities: Optional[dict[str, Entity]] = None,
    alignments: Optional[Sequence[dict]] = None,
    exclude_titles: Optional[set[str]] = None,
) -> dict:
    """Compute the leakage report from in-memory data.

    ``sets`` maps file stems (``facts_train``, ``facts_heldout``,
    ``facts_adaptation``, ``qa_1hop``, ``qa_2hop``, ``qa_unknown``,
    ``edit_pairs``, ``adaptation``) to their records. ``title_split`` maps
    article title -> wiki split. Hard checks (``checks``) must all be 0 for
    ``ok``; ``marked`` counts are the documented, accepted text overlaps.
    """
    entities = entities or {}
    title_split = title_split or {}
    keys = {f.key for f in facts}
    sp = {(f.subject_qid, f.property) for f in facts}
    objects_of: dict[str, set[str]] = defaultdict(set)
    by_sp: dict[tuple[str, str], set[str]] = defaultdict(set)
    for f in facts:
        objects_of[f.subject_qid].add(f.obj)
        by_sp[(f.subject_qid, f.property)].add(f.obj)

    def objects(s: str, p: str) -> set[str]:
        return by_sp.get((s, p), set())
    labels = {f.subject_label.lower() for f in facts} | {f.object_label.lower() for f in facts if f.object_label}
    labels |= {e.label.lower() for e in entities.values()} | {e.title.lower() for e in entities.values()}

    subj = {r: {x["subject"] for x in sets.get(f"facts_{r}", [])} for r in ("train", "heldout", "adaptation")}
    train_sp = {(x["subject"], x["property"]) for x in sets.get("facts_train", [])}
    adapt_sp = {(x["subject"], x["property"]) for x in sets.get("facts_adaptation", [])}
    heldout_keys = {(x["subject"], x["property"], x["object"]) for x in sets.get("facts_heldout", [])}
    train_keys = {(x["subject"], x["property"], x["object"]) for x in sets.get("facts_train", [])}
    adapt_keys = {(x["subject"], x["property"], x["object"]) for x in sets.get("facts_adaptation", [])}

    def stored_as_inverse(r: dict, stored: set) -> bool:
        """Some answer a of a symmetric-property question is stored as (a, p, subject)."""
        return r["property"] in SYMMETRIC_PROPERTIES and any(
            (a, r["property"], r["subject"]) in stored for a in r["answer_ids"])

    checks = {
        "subjects_train_and_heldout": len(subj["train"] & subj["heldout"]),
        "subjects_train_and_adaptation": len(subj["train"] & subj["adaptation"]),
        "subjects_heldout_and_adaptation": len(subj["heldout"] & subj["adaptation"]),
        "onehop_pair_in_train_or_adaptation_facts": sum(
            (r["subject"], r["property"]) in train_sp | adapt_sp for r in sets.get("qa_1hop", [])),
        "onehop_answer_not_heldout_fact": sum(
            any((r["subject"], r["property"], o) not in heldout_keys for o in r["answer_ids"])
            for r in sets.get("qa_1hop", [])),
        "twohop_answer_is_stored_fact": sum(
            any(a in objects_of[r["subject"]] or a == r["subject"] for a in r["answer_ids"])
            for r in sets.get("qa_2hop", [])),
        "twohop_support_missing": sum(
            any(tuple(t) not in keys for t in r["support"]) for r in sets.get("qa_2hop", [])),
        "twohop_uses_adaptation_subject": sum(
            r["subject"] in subj["adaptation"] or any(b in subj["adaptation"] for b in r["bridges"])
            for r in sets.get("qa_2hop", [])),
        "unknown_absent_has_fact": sum(
            (r["subject"], r["property"]) in sp for r in sets.get("qa_unknown", []) if r["reason"] == "absent"),
        "unknown_absent_derivable": sum(
            bool(derivable_objects(r["subject"], r["property"], objects))
            for r in sets.get("qa_unknown", []) if r["reason"] == "absent"),
        "onehop_answer_stored_as_inverse": sum(
            stored_as_inverse(r, train_keys | adapt_keys) for r in sets.get("qa_1hop", [])),
        "adaptation_answer_stored_as_inverse": sum(
            stored_as_inverse(r, train_keys) for r in sets.get("adaptation", [])),
        "unknown_fabricated_name_exists": sum(
            r["subject_label"].lower() in labels for r in sets.get("qa_unknown", []) if r["reason"] == "fabricated"),
        "unknown_gold_not_unknown": sum(r["answers"] != [UNKNOWN] for r in sets.get("qa_unknown", [])),
        "edit_new_object_already_true": sum(
            (r["subject"], r["property"], r["new_object"]) in keys for r in sets.get("edit_pairs", [])),
        "edit_old_fact_not_train": sum(
            r["subject"] not in subj["train"] for r in sets.get("edit_pairs", [])),
        "adaptation_qa_subject_in_train_or_heldout": sum(
            r["subject"] in subj["train"] | subj["heldout"] for r in sets.get("adaptation", [])),
    }

    def title_of(q: str) -> Optional[str]:
        e = entities.get(q)
        return e.title if e is not None and e.title else None

    heldout_titles = {t for t in map(title_of, subj["heldout"]) if t}
    adapt_titles = {t for t in map(title_of, subj["adaptation"]) if t}
    exclude_titles = exclude_titles or set()
    checks["adaptation_article_not_in_exclusion_list"] = len(adapt_titles - exclude_titles)

    # Adaptation subjects are withheld from training text, so none of their
    # alignments may carry split "train" (align.py tags them "excluded").
    checks["alignment_train_split_adaptation_subject"] = sum(
        a.get("split") == "train" and a["subject"] in subj["adaptation"] for a in alignments or [])
    aligned_train = defaultdict(set)
    for a in alignments or []:
        if a.get("split") == "train":
            aligned_train[a["subject"]].add((a["property"], a["object"]))
    marked = {
        "heldout_subjects": len(subj["heldout"]),
        "heldout_subject_articles_in_train_text": sum(title_split.get(t) == "train" for t in heldout_titles),
        "heldout_facts_stated_in_train_text": sum(
            (p, o) in aligned_train[s] for s, p, o in heldout_keys),
        "heldout_facts": len(heldout_keys),
        "onehop_questions_answer_stated_in_train_text": sum(
            any((r["property"], o) in aligned_train[r["subject"]] for o in r["answer_ids"])
            for r in sets.get("qa_1hop", [])),
        "twohop_with_heldout_hop": sum("heldout" in [r["hop_roles"][0], *r["hop_roles"][1]]
                                       for r in sets.get("qa_2hop", [])),
        "adaptation_subject_articles_in_shards": sum(t in title_split for t in adapt_titles),
        "adaptation_subject_articles_in_train_split_before_exclusion": sum(
            title_split.get(t) == "train" for t in adapt_titles),
        "adaptation_subject_alignments_excluded": sum(
            a["subject"] in subj["adaptation"] for a in alignments or []),
        "symmetric_facts_withheld": len(sets.get("facts_withheld", [])),
    }
    return {"ok": all(v == 0 for v in checks.values()), "checks": checks, "marked": marked,
            "policy": "heldout article text is kept in the training shards and marked; adaptation articles "
                      "are removed at load time via adaptation_exclude_titles.txt"}


def leakage_report(root: Path | str, write: bool = True) -> dict:
    """Load a prepared data directory (``wiki/``, ``wikidata/``, ``align/``, ``eval/``) and report leakage.

    Writes ``eval/leakage.json`` when ``write``. See ``compute_leakage``.
    """
    from .wikidata import read_entities_tsv, read_facts_tsv

    root = Path(root)
    facts = read_facts_tsv(root / "wikidata" / "facts.tsv")
    entities = read_entities_tsv(root / "wikidata" / "entities.tsv")
    ev = root / "eval"
    sets = {name[:-6]: read_jsonl(ev / name) for name in EVAL_FILES if name.endswith(".jsonl")}
    title_split = {}
    idx = root / "wiki" / "index.jsonl"
    if idx.exists():
        with open(idx, encoding="utf-8") as f:
            for line in f:
                e = json.loads(line)
                title_split[e["title"]] = e["split"]
    align_path = root / "align" / "alignments.jsonl"
    alignments = read_jsonl(align_path) if align_path.exists() else []
    exclude = set((ev / "adaptation_exclude_titles.txt").read_text(encoding="utf-8").splitlines())
    report = compute_leakage(facts, sets, title_split, entities, alignments, exclude)
    if write:
        (ev / "leakage.json").write_text(json.dumps(report, indent=2, sort_keys=True))
    return report
