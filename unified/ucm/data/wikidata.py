"""Bounded Wikidata fact set over items that have a Simple English Wikipedia article.

Licence of the data: CC0 1.0 (see ``unified/DATA_LICENSES.md``).

Access rules (Wikidata Query Service etiquette):

* endpoint ``https://query.wikidata.org/sparql``, HTTP POST, generic
  User-Agent ``ucm-prototype/0.1 (research; contact via repository)``;
* at most one request per second (``min_interval`` seconds between starts);
* retries with exponential backoff on HTTP 429 and 5xx, on connection
  errors (``OSError``, ``http.client.HTTPException`` such as
  ``IncompleteRead``) and on an HTTP 200 whose body is not valid JSON (WDQS
  can time out after it has started streaming and append a Java stack
  trace); such bodies are never cached;
* ``Retry-After`` (seconds or HTTP date) is honoured in full: the client
  sleeps at least that long before the next request. If the server asks for
  more than ``MAX_RETRY_AFTER`` seconds the client stops with
  ``RetryAfterTooLong`` instead of retrying early (re-run later; every
  response already received is cached);
* every raw JSON response is cached under ``cache_dir`` keyed by
  sha256(query text), so re-runs are offline and byte-identical.

Two query shapes, both batched with ``VALUES`` to stay far below the 60 s
query timeout (no LIMIT/OFFSET paging, whose order is not stable):

* ``sitelinks_query(titles)``: simplewiki title -> item QID and English label
  (``schema:name "<title>"@en-simple ; schema:isPartOf <https://simple.wikipedia.org/>``).
* ``facts_query(qids)``: truthy (``wdt:``) statements for ``PROPERTIES``,
  with the object's English label and, if the object itself has a simplewiki
  article, its title (used for one round of expansion in ``--small`` mode so
  that 2-hop chains exist).

Every subject whose facts were fetched has a *complete* fact set for
``PROPERTIES`` (all truthy statements), which the unanswerable-question
builder relies on.

Outputs (``prepare_wikidata``): ``facts.tsv`` with columns subject_qid,
subject_label, property, object_qid_or_value, object_label; ``entities.tsv``
with qid, label, simplewiki_title, facts_fetched (1 = complete fact set);
``manifest.json``.
"""

from __future__ import annotations

import email.utils
import hashlib
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

ENDPOINT = "https://query.wikidata.org/sparql"
# Generic on purpose: no personal details (names, e-mail, user handles).
USER_AGENT = "ucm-prototype/0.1 (research; contact via repository)"
# Longest Retry-After (s) the client waits for; above it, it stops (RetryAfterTooLong).
MAX_RETRY_AFTER = 300.0
# Cap (s) on the client's own exponential backoff between retries.
MAX_BACKOFF = 300.0
SIMPLEWIKI = "https://simple.wikipedia.org/"
ENTITY_PREFIX = "http://www.wikidata.org/entity/"
PROP_PREFIX = "http://www.wikidata.org/prop/direct/"

PROPERTIES: tuple[str, ...] = (
    "P31", "P279", "P17", "P36", "P47", "P30", "P19", "P27", "P106", "P50", "P1086", "P37", "P38",
)
PROPERTY_NAMES = {
    "P31": "instance of", "P279": "subclass of", "P17": "country", "P36": "capital",
    "P47": "shares border with", "P30": "continent", "P19": "place of birth",
    "P27": "country of citizenship", "P106": "occupation", "P50": "author",
    "P1086": "atomic number", "P37": "official language", "P38": "currency",
}
NUMERIC_PROPERTIES = frozenset({"P1086"})
# Symmetric properties: (s p o) implies (o p s), so a stored fact also answers
# questions about its object (see ``ucm.data.evalsets.split_facts``).
SYMMETRIC_PROPERTIES = frozenset({"P47"})

SITELINK_BATCH = 300
FACT_BATCH = 150
SMALL_TARGET_FACTS = 5_000
SMALL_SEED_FRACTION = 0.7  # share of the target filled by seed articles before expansion

FACTS_HEADER = ("subject_qid", "subject_label", "property", "object_qid_or_value", "object_label")
ENTITIES_HEADER = ("qid", "label", "simplewiki_title", "facts_fetched")


@dataclass(frozen=True)
class Fact:
    """One truthy statement. ``obj`` is a QID (``Q...``) or a literal value string."""

    subject_qid: str
    subject_label: str
    property: str
    obj: str
    object_label: str

    @property
    def key(self) -> tuple[str, str, str]:
        """(subject, property, object) identity of the fact."""
        return (self.subject_qid, self.property, self.obj)

    @property
    def object_is_item(self) -> bool:
        """True if the object is a Wikidata item (QID) rather than a literal."""
        return is_qid(self.obj)


@dataclass
class Entity:
    """An item with a simplewiki article. ``fetched`` = its fact set was queried (complete)."""

    qid: str
    label: str
    title: str
    fetched: bool = False


def is_qid(s: str) -> bool:
    """True if ``s`` looks like a Wikidata item id (``Q`` followed by digits)."""
    return len(s) > 1 and s[0] == "Q" and s[1:].isdigit()


def qid_sort_key(qid: str) -> tuple[int, str]:
    """Sort key ordering QIDs numerically (Q2 < Q10); non-QIDs after, lexically."""
    return (int(qid[1:]), "") if is_qid(qid) else (1 << 62, qid)


def _clean_field(s: str) -> str:
    """Make a string safe for one TSV field: tabs/newlines become spaces."""
    return " ".join(s.replace("\t", " ").replace("\r", " ").replace("\n", " ").split())


def sparql_string(s: str) -> str:
    """Return ``s`` as a double-quoted SPARQL string literal with escapes."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


# --------------------------------------------------------------------------- client


def _urllib_transport(url: str, body: bytes, headers: dict, timeout: float) -> tuple[int, dict, bytes]:
    """POST ``body`` to ``url``; return (HTTP status, headers, body). HTTP errors are returned, not raised."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read() or b""


class OfflineCacheMiss(RuntimeError):
    """Raised by an offline client when a query is not in the cache."""


class SparqlError(RuntimeError):
    """Raised when a query keeps returning errors after all retries."""


class RetryAfterTooLong(SparqlError):
    """Raised when the server's Retry-After exceeds ``MAX_RETRY_AFTER``."""


def parse_retry_after(value: str, now: Optional[float] = None) -> Optional[float]:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date); None if unparseable."""
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


class SparqlClient:
    """Rate-limited, retrying, caching SPARQL client.

    ``min_interval`` is the minimum time in seconds between two request
    starts (1.0 -> at most one request per second). ``transport``, ``sleep``
    and ``clock`` are injectable for tests. With ``offline=True`` only the
    cache is used. ``max_retry_after`` (s): a longer Retry-After stops the
    client with ``RetryAfterTooLong`` rather than retrying before the server
    allows it.
    """

    def __init__(
        self,
        cache_dir: Path | str,
        endpoint: str = ENDPOINT,
        user_agent: str = USER_AGENT,
        min_interval: float = 1.0,
        max_retries: int = 10,                # waits 1, 2 ... 256, 300 s (13.5 min): rides out an outage
        backoff: float = 2.0,
        timeout: float = 90.0,
        transport: Callable[[str, bytes, dict, float], tuple[int, dict, bytes]] = _urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        offline: bool = False,
        log: Callable[[str], None] = lambda s: None,
        max_retry_after: float = MAX_RETRY_AFTER,
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.endpoint, self.user_agent = endpoint, user_agent
        self.min_interval, self.max_retries, self.backoff, self.timeout = min_interval, max_retries, backoff, timeout
        self.transport, self.sleep, self.clock, self.offline, self.log = transport, sleep, clock, offline, log
        self.max_retry_after = max_retry_after
        self._last_start: Optional[float] = None
        self.requests = 0
        self.cache_hits = 0

    def cache_path(self, query: str) -> Path:
        """Path of the cached raw JSON response for ``query``."""
        return self.cache_dir / (hashlib.sha256(query.encode("utf-8")).hexdigest()[:40] + ".json")

    def _throttle(self) -> None:
        """Sleep so that request starts are at least ``min_interval`` seconds apart."""
        now = self.clock()
        if self._last_start is not None:
            wait = self.min_interval - (now - self._last_start)
            if wait > 0:
                self.sleep(wait)
        self._last_start = self.clock()

    def query(self, query: str) -> dict:
        """Run ``query`` (SPARQL SELECT) and return the decoded JSON result."""
        path = self.cache_path(query)
        if path.exists():
            self.cache_hits += 1
            return json.loads(path.read_bytes())
        if self.offline:
            raise OfflineCacheMiss(f"query not cached: {path.name}")
        body = urllib.parse.urlencode({"query": query, "format": "json"}).encode("utf-8")
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/sparql-results+json",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        last = ""
        for attempt in range(self.max_retries + 1):
            self._throttle()
            self.requests += 1
            try:
                status, resp_headers, data = self.transport(self.endpoint, body, headers, self.timeout)
            except (OSError, urllib.error.URLError, http.client.HTTPException) as exc:
                status, resp_headers, data = -1, {}, repr(exc).encode()
            if status == 200:
                try:
                    result = json.loads(data)  # validate before caching
                except ValueError:  # truncated body (server timeout mid-stream): retry, never cache
                    status = -2
                else:
                    tmp = path.with_suffix(".tmp")
                    tmp.write_bytes(data)
                    tmp.replace(path)
                    path.with_suffix(".sparql").write_text(query, encoding="utf-8")
                    return result
            last = f"HTTP {status}: {data[:200]!r}" if status != -2 else f"invalid JSON in HTTP 200: {data[-200:]!r}"
            if status not in (-1, -2, 429) and not 500 <= status < 600:
                raise SparqlError(last)
            wait = min(self.backoff ** attempt, MAX_BACKOFF)
            retry_after = {k.lower(): v for k, v in resp_headers.items()}.get("retry-after")
            ra = parse_retry_after(retry_after) if retry_after is not None else None
            if ra is not None:
                if ra > self.max_retry_after:
                    raise RetryAfterTooLong(
                        f"Wikidata asked to wait {ra:.0f} s (Retry-After) > cap {self.max_retry_after:.0f} s; "
                        "stopping instead of retrying early. Re-run later: responses received so far are "
                        f"cached. Last reply: {last[:120]}")
                wait = max(wait, ra)
            if attempt == self.max_retries:
                break
            self.log(f"wikidata: {last[:80]} -> retry in {wait:.1f}s")
            self.sleep(wait)
        raise SparqlError(f"no usable answer after {self.max_retries + 1} tries; last {last}")


# --------------------------------------------------------------------------- queries


def sitelinks_query(titles: Sequence[str]) -> str:
    """SPARQL mapping simplewiki article titles to item QIDs and English labels."""
    values = " ".join(sparql_string(t) + "@en-simple" for t in titles)
    return (
        "SELECT ?item ?title ?label WHERE {\n"
        f"  VALUES ?title {{ {values} }}\n"
        "  ?article schema:name ?title ;\n"
        f"           schema:isPartOf <{SIMPLEWIKI}> ;\n"
        "           schema:about ?item .\n"
        '  OPTIONAL { ?item rdfs:label ?label . FILTER(LANG(?label) = "en") }\n'
        "}"
    )


def facts_query(qids: Sequence[str], properties: Sequence[str] = PROPERTIES) -> str:
    """SPARQL for the truthy statements of ``qids`` over ``properties``.

    Returns ?s ?p ?o, the object's English label ?oLabel, and ?oTitle when
    the object has a simplewiki article.
    """
    s_values = " ".join(f"wd:{q}" for q in qids)
    p_values = " ".join(f"wdt:{p}" for p in properties)
    return (
        "SELECT ?s ?p ?o ?oLabel ?oTitle WHERE {\n"
        f"  VALUES ?s {{ {s_values} }}\n"
        f"  VALUES ?p {{ {p_values} }}\n"
        "  ?s ?p ?o .\n"
        '  OPTIONAL { ?o rdfs:label ?oLabel . FILTER(LANG(?oLabel) = "en") }\n'
        f"  OPTIONAL {{ ?oArticle schema:about ?o ; schema:isPartOf <{SIMPLEWIKI}> ; schema:name ?oTitle . }}\n"
        "}"
    )


def _value(binding: dict, var: str) -> Optional[dict]:
    """Return the binding dict for ``var`` or None."""
    return binding.get(var)


def normalize_literal(value: str, datatype: Optional[str]) -> str:
    """Normalise a literal object: decimals/integers lose a trailing ``.0`` (``"6.0"`` -> ``"6"``)."""
    if datatype and datatype.endswith(("#decimal", "#integer", "#double", "#float")):
        try:
            num = float(value)
            if num.is_integer():
                return str(int(num))
        except ValueError:
            pass
    return value.strip()


def parse_sitelinks(response: dict) -> dict[str, tuple[str, str]]:
    """Parse a ``sitelinks_query`` result into ``title -> (qid, english_label_or_empty)``."""
    out: dict[str, tuple[str, str]] = {}
    for b in response.get("results", {}).get("bindings", []):
        item = b.get("item", {}).get("value", "")
        if not item.startswith(ENTITY_PREFIX):
            continue
        title = b["title"]["value"]
        label = b.get("label", {}).get("value", "")
        qid = item[len(ENTITY_PREFIX):]
        prev = out.get(title)
        if prev is None or qid_sort_key(qid) < qid_sort_key(prev[0]):
            out[title] = (qid, label)
    return out


def parse_facts(
    response: dict, subject_labels: dict[str, str]
) -> tuple[list[Fact], dict[str, tuple[str, str]]]:
    """Parse a ``facts_query`` result.

    Returns (facts, object_entities) where object_entities maps an object
    QID that has a simplewiki article to (english_label, simplewiki_title).
    Objects that are neither items nor literals (e.g. "unknown value"
    blank nodes) are skipped. Facts are de-duplicated.
    """
    facts: dict[tuple[str, str, str], Fact] = {}
    objects: dict[str, tuple[str, str]] = {}
    for b in response.get("results", {}).get("bindings", []):
        s_uri = b.get("s", {}).get("value", "")
        p_uri = b.get("p", {}).get("value", "")
        o = b.get("o", {})
        if not s_uri.startswith(ENTITY_PREFIX) or not p_uri.startswith(PROP_PREFIX):
            continue
        s = s_uri[len(ENTITY_PREFIX):]
        p = p_uri[len(PROP_PREFIX):]
        o_label = b.get("oLabel", {}).get("value", "")
        if o.get("type") == "uri" and o.get("value", "").startswith(ENTITY_PREFIX):
            obj = o["value"][len(ENTITY_PREFIX):]
            if not is_qid(obj):
                continue
            title = b.get("oTitle", {}).get("value")
            if title:
                prev = objects.get(obj)
                if prev is None or title < prev[1]:
                    objects[obj] = (o_label, title)
        elif o.get("type") in ("literal", "typed-literal"):
            obj = normalize_literal(o.get("value", ""), o.get("datatype"))
            o_label = obj
        else:
            continue
        if not obj:
            continue
        key = (s, p, obj)
        if key not in facts:
            facts[key] = Fact(s, _clean_field(subject_labels.get(s, s)), p, _clean_field(obj), _clean_field(o_label))
    return sort_facts(facts.values()), objects


def sort_facts(facts: Iterable[Fact]) -> list[Fact]:
    """Deterministic fact order: subject QID (numeric), property (numeric), object."""
    return sorted(facts, key=lambda f: (qid_sort_key(f.subject_qid), int(f.property[1:]), qid_sort_key(f.obj)))


# --------------------------------------------------------------------------- fetching


def fetch_sitelinks(client: SparqlClient, titles: Sequence[str], batch: int = SITELINK_BATCH) -> dict[str, tuple[str, str]]:
    """Map simplewiki ``titles`` to (qid, label) with batched queries; unknown titles are absent."""
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(titles), batch):
        out.update(parse_sitelinks(client.query(sitelinks_query(titles[i:i + batch]))))
    return out


def fetch_facts(
    client: SparqlClient, qids: Sequence[str], labels: dict[str, str], batch: int = FACT_BATCH
) -> tuple[list[Fact], dict[str, tuple[str, str]]]:
    """Fetch all facts for ``qids`` in batches; return (facts, object entities with simplewiki articles)."""
    facts: list[Fact] = []
    objects: dict[str, tuple[str, str]] = {}
    for i in range(0, len(qids), batch):
        f, o = parse_facts(client.query(facts_query(qids[i:i + batch])), labels)
        facts.extend(f)
        objects.update(o)
    return facts, objects


def collect(
    client: SparqlClient,
    titles: Sequence[str],
    target_facts: Optional[int] = None,
    seed_fraction: float = SMALL_SEED_FRACTION,
    title_chunk: int = SITELINK_BATCH,
    log: Callable[[str], None] = lambda s: None,
) -> tuple[list[Fact], dict[str, Entity]]:
    """Collect facts for the items behind ``titles`` (processed in the given order).

    Without ``target_facts`` every title is processed (full mode). With a
    target (``--small``), seed titles are processed chunk by chunk until
    ``seed_fraction * target`` facts exist, then object items that have a
    simplewiki article are fetched (most-referenced first, QID tie-break)
    until the target is reached. Stops only at batch boundaries, so each
    fetched subject's fact set is complete.
    """
    entities: dict[str, Entity] = {}
    facts: dict[tuple[str, str, str], Fact] = {}
    obj_refs: Counter[str] = Counter()

    def absorb(new_facts: list[Fact], objects: dict[str, tuple[str, str]]) -> None:
        for f in new_facts:
            facts.setdefault(f.key, f)
            if f.object_is_item:
                obj_refs[f.obj] += 1
        for q, (label, title) in objects.items():
            if q not in entities:
                entities[q] = Entity(q, _clean_field(label or title), title)

    seed_goal = None if target_facts is None else int(target_facts * seed_fraction)
    for i in range(0, len(titles), title_chunk):
        if seed_goal is not None and len(facts) >= seed_goal:
            break
        links = fetch_sitelinks(client, list(titles[i:i + title_chunk]))
        new_q = []
        for t in titles[i:i + title_chunk]:
            if t not in links:
                continue
            q, label = links[t]
            ent = entities.get(q)
            if ent is None:
                ent = entities[q] = Entity(q, _clean_field(label or t), t)
            if not ent.fetched:
                ent.fetched = True
                new_q.append(q)
        labels = {q: entities[q].label for q in new_q}
        absorb(*fetch_facts(client, new_q, labels))
        log(f"wikidata: seeds {min(i + title_chunk, len(titles))}/{len(titles)} titles, {len(facts)} facts")

    if target_facts is not None:
        while len(facts) < target_facts:
            pending = sorted((q for q, e in entities.items() if not e.fetched),
                             key=lambda q: (-obj_refs[q], qid_sort_key(q)))
            if not pending:
                break
            chunk = pending[:FACT_BATCH // 3]
            for q in chunk:
                entities[q].fetched = True
            absorb(*fetch_facts(client, chunk, {q: entities[q].label for q in chunk}))
            log(f"wikidata: expansion, {len(facts)} facts")
    # subject labels may have improved via expansion -- keep the entity table authoritative
    out = [Fact(f.subject_qid, entities[f.subject_qid].label if f.subject_qid in entities else f.subject_label,
                f.property, f.obj, f.object_label) for f in facts.values()]
    return sort_facts(out), entities


# --------------------------------------------------------------------------- files


def write_facts_tsv(path: Path | str, facts: Iterable[Fact]) -> None:
    """Write facts as UTF-8 TSV with header ``FACTS_HEADER``."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(FACTS_HEADER) + "\n")
        for x in facts:
            f.write("\t".join((x.subject_qid, _clean_field(x.subject_label), x.property, x.obj,
                               _clean_field(x.object_label))) + "\n")


def read_facts_tsv(path: Path | str) -> list[Fact]:
    """Read a ``facts.tsv`` written by ``write_facts_tsv``."""
    out = []
    with open(path, encoding="utf-8") as f:
        header = f.readline().rstrip("\n").split("\t")
        if tuple(header) != FACTS_HEADER:
            raise ValueError(f"unexpected facts header {header}")
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 5:
                out.append(Fact(*parts))
    return out


def write_entities_tsv(path: Path | str, entities: dict[str, Entity]) -> None:
    """Write the entity table (qid, label, simplewiki_title, facts_fetched) sorted by QID."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(ENTITIES_HEADER) + "\n")
        for q in sorted(entities, key=qid_sort_key):
            e = entities[q]
            f.write(f"{e.qid}\t{_clean_field(e.label)}\t{_clean_field(e.title)}\t{int(e.fetched)}\n")


def read_entities_tsv(path: Path | str) -> dict[str, Entity]:
    """Read ``entities.tsv`` into ``qid -> Entity``."""
    out = {}
    with open(path, encoding="utf-8") as f:
        f.readline()
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 4:
                out[parts[0]] = Entity(parts[0], parts[1], parts[2], parts[3] == "1")
    return out


def prepare_wikidata(
    out_dir: Path | str,
    client: SparqlClient,
    titles: Sequence[str],
    small: bool = False,
    target_facts: int = SMALL_TARGET_FACTS,
    log: Callable[[str], None] = print,
) -> dict:
    """Run the Wikidata step into ``out_dir`` (usually ``<out>/wikidata``); return its manifest.

    ``titles`` are the simplewiki titles to use as subjects, in processing
    order (the caller sorts them by sha256 so the order is content-free).
    """
    from .wiki import sha256_file  # local import keeps this module standalone

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    facts, entities = collect(client, titles, target_facts=target_facts if small else None, log=log)
    write_facts_tsv(out_dir / "facts.tsv", facts)
    write_entities_tsv(out_dir / "entities.tsv", entities)
    by_prop = Counter(f.property for f in facts)
    manifest = {
        "step": "wikidata",
        "endpoint": ENDPOINT,
        "user_agent": USER_AGENT,
        "properties": {p: PROPERTY_NAMES[p] for p in PROPERTIES},
        "small": small,
        "target_facts": target_facts if small else None,
        "input_titles": len(titles),
        "counts": {
            "facts": len(facts),
            "facts_by_property": {p: by_prop.get(p, 0) for p in PROPERTIES},
            "entities": len(entities),
            "subjects_fetched": sum(e.fetched for e in entities.values()),
            "distinct_subjects_with_facts": len({f.subject_qid for f in facts}),
        },
        "files": {n: sha256_file(out_dir / n) for n in ("facts.tsv", "entities.tsv")},
        "licence": "CC0 1.0 (Wikidata)",
        "note": "live endpoint; results are frozen by the per-query raw JSON cache",
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    log(f"wikidata: {len(facts)} facts, {len(entities)} entities "
        f"({client.requests} requests, {client.cache_hits} cache hits)")
    return manifest
