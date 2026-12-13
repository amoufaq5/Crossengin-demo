"""Distant supervision: align Wikidata facts with sentences of the subject's article.

For each fact (subject, property, object) we look only in the subject's own
simplewiki article (the document stored in the wiki shards, ``title\\n\\ntext``)
and emit every sentence (up to ``max_per_fact``) that mentions

* the subject -- its English label, its article title, or the title without a
  trailing parenthetical (``"Bug (2006 movie)"`` -> ``"Bug"``), and
* the object -- its English label (or the literal value, e.g. ``"6"``),

matched case-insensitively on word boundaries (a match may not be preceded
or followed by a letter, digit or underscore), at non-overlapping positions.

Roles: every record carries the subject's eval ``role`` (train / heldout /
adaptation, ``ucm.data.evalsets.subject_role``) and the article's
``wiki_split``. ``split`` is the wiki split, except for adaptation subjects,
whose records get ``split = "excluded"``: adaptation subjects are withheld
from training text, so a loader that takes ``split == "train"`` alignments
as supervision never sees them (``leakage_report`` checks this).

Offsets: ``doc_start``/``doc_end`` are character (Python ``str``) offsets of
the sentence in the document; ``subject_span``/``object_span`` are character
offsets inside the sentence. Labels shorter than 2 characters are ignored
(except numeric literals), and so are facts whose object is the subject
itself (e.g. Bhutan -country-> Bhutan).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from .wikidata import Entity, Fact

MAX_PER_FACT = 3
EXCLUDED_SPLIT = "excluded"  # ``split`` of alignments whose subject is an adaptation subject
_SENT_END = re.compile(r"(?<=[.!?])[\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9])|\n+")
_PAREN_SUFFIX = re.compile(r"\s*\([^()]*\)\s*$")


def split_sentences(text: str) -> list[tuple[int, int]]:
    """Split ``text`` into sentences; return (start, end) character offsets, whitespace-trimmed.

    A sentence ends at a line break, or at ``.``/``!``/``?`` (optionally
    followed by closing quotes/brackets) followed by whitespace and an
    upper-case letter, digit or opening quote/bracket. Simple and
    deterministic; abbreviations like "U.S. Army" may split.
    """
    spans = []
    start = 0
    for m in _SENT_END.finditer(text):
        spans.append((start, m.start()))
        start = m.end()
    spans.append((start, len(text)))
    out = []
    for s, e in spans:
        while s < e and text[s].isspace():
            s += 1
        while e > s and text[e - 1].isspace():
            e -= 1
        if e > s:
            out.append((s, e))
    return out


@lru_cache(maxsize=65536)
def _mention_regex(label: str) -> re.Pattern:
    """Compiled case-insensitive word-boundary regex for ``label`` (internal whitespace flexible)."""
    parts = [re.escape(p) for p in label.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)", re.IGNORECASE)


def find_mentions(sentence: str, label: str) -> list[tuple[int, int]]:
    """All (start, end) character spans of ``label`` in ``sentence`` (case-insensitive, word boundaries)."""
    label = label.strip()
    if len(label) < 2 and not label.isdigit():
        return []
    return [m.span() for m in _mention_regex(label).finditer(sentence)]


def find_mention(sentence: str, label: str) -> Optional[tuple[int, int]]:
    """First span of ``label`` in ``sentence`` or None (see ``find_mentions``)."""
    spans = find_mentions(sentence, label)
    return spans[0] if spans else None


def subject_aliases(label: str, title: str) -> list[str]:
    """Surface forms for a subject: label, title, title without trailing ``(...)``; longest first."""
    names = {label.strip(), title.strip(), _PAREN_SUFFIX.sub("", title).strip()}
    return sorted((n for n in names if n), key=lambda n: (-len(n), n))


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """True if half-open spans ``a`` and ``b`` share a character."""
    return a[0] < b[1] and b[0] < a[1]


def align_document(
    doc: str,
    title: str,
    facts: Iterable[Fact],
    subject_label: str,
    max_per_fact: int = MAX_PER_FACT,
) -> Iterator[dict]:
    """Yield alignment records for ``facts`` (all with the same subject) in one document."""
    sentences = split_sentences(doc)
    aliases = subject_aliases(subject_label, title)
    # Pre-compute subject spans per sentence once.
    subj_spans: list[list[tuple[int, int, str]]] = []
    for s, e in sentences:
        sent = doc[s:e]
        found = []
        for a in aliases:
            found.extend((x, y, a) for x, y in find_mentions(sent, a))
        subj_spans.append(found)
    for fact in facts:
        if not fact.object_label or fact.obj == fact.subject_qid:
            continue
        n = 0
        for (s, e), sspans in zip(sentences, subj_spans):
            if not sspans:
                continue
            sent = doc[s:e]
            pair = None
            for ospan in find_mentions(sent, fact.object_label):
                for x, y, alias in sspans:
                    if not _overlaps((x, y), ospan):
                        pair = ((x, y), ospan)
                        break
                if pair:
                    break
            if pair is None:
                continue
            yield {
                "sentence": sent,
                "subject": fact.subject_qid,
                "subject_label": fact.subject_label,
                "property": fact.property,
                "object": fact.obj,
                "object_label": fact.object_label,
                "article": title,
                "doc_start": s,
                "doc_end": e,
                "subject_span": list(pair[0]),
                "object_span": list(pair[1]),
            }
            n += 1
            if n >= max_per_fact:
                break


def align_facts(
    facts: Iterable[Fact],
    entities: dict[str, Entity],
    get_document: Callable[[str], Optional[tuple[str, str]]],
    max_per_fact: int = MAX_PER_FACT,
) -> tuple[list[dict], dict]:
    """Align all ``facts``; return (records, stats).

    ``get_document(title)`` returns ``(document_text, split)`` or None when
    the article is not in the shards. Each record gets the subject's
    ``role``, the article's ``wiki_split`` and ``split`` (the wiki split, or
    ``EXCLUDED_SPLIT`` for adaptation subjects). Subjects are processed in
    QID order, facts in input order.
    """
    from .evalsets import subject_role

    by_subject: dict[str, list[Fact]] = defaultdict(list)
    for f in facts:
        by_subject[f.subject_qid].append(f)
    records: list[dict] = []
    stats = {"facts": 0, "facts_aligned": 0, "subjects": len(by_subject), "subjects_without_article": 0}
    from .wikidata import qid_sort_key

    for q in sorted(by_subject, key=qid_sort_key):
        flist = by_subject[q]
        stats["facts"] += len(flist)
        ent = entities.get(q)
        got = get_document(ent.title) if ent is not None else None
        if got is None:
            stats["subjects_without_article"] += 1
            continue
        doc, split = got
        role = subject_role(q)
        aligned = set()
        for rec in align_document(doc, ent.title, flist, ent.label, max_per_fact):
            rec["role"] = role
            rec["wiki_split"] = split
            rec["split"] = EXCLUDED_SPLIT if role == "adaptation" else split
            records.append(rec)
            aligned.add((rec["property"], rec["object"]))
        stats["facts_aligned"] += len(aligned)
    stats["records"] = len(records)
    stats["records_excluded_adaptation"] = sum(r["split"] == EXCLUDED_SPLIT for r in records)
    return records, stats


def prepare_align(
    out_dir: Path | str,
    wiki_dir: Path | str,
    facts: list[Fact],
    entities: dict[str, Entity],
    log: Callable[[str], None] = print,
) -> dict:
    """Run the alignment step into ``out_dir`` (``alignments.jsonl`` + manifest); return the manifest."""
    from .wiki import load_index, read_document, sha256_file

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    index = {e["title"]: e for e in load_index(wiki_dir)}

    def get_document(title: str) -> Optional[tuple[str, str]]:
        entry = index.get(title)
        return None if entry is None else (read_document(wiki_dir, entry), entry["split"])

    records, stats = align_facts(facts, entities, get_document)
    with open(out_dir / "alignments.jsonl", "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
    manifest = {
        "step": "align",
        "method": "distant supervision: sentence in subject article mentions subject alias and object label "
                  "(case-insensitive, word boundaries, non-overlapping)",
        "max_per_fact": MAX_PER_FACT,
        "stats": stats,
        "files": {"alignments.jsonl": sha256_file(out_dir / "alignments.jsonl")},
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    log(f"align: {stats['records']} sentences for {stats['facts_aligned']}/{stats['facts']} facts")
    return manifest


def read_alignments(path: Path | str) -> list[dict]:
    """Read ``alignments.jsonl``."""
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]
