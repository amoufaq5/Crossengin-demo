"""Tests for ucm.data: wiki parsing/splitting/sharding, Wikidata parsing and client,
alignment matching, eval-set leakage rules, and the offline end-to-end pipeline.

No network: HTTP is replaced by fakes, inputs come from tests/fixtures/.
"""

from __future__ import annotations

import email.utils
import hashlib
import http.client
import io
import json
import re
import unicodedata
import urllib.error
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

from ucm.data import align, evalsets, prepare, wiki, wikidata  # noqa: E402
from ucm.data.wikidata import Entity, Fact  # noqa: E402

FIX = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------------- helpers


@pytest.fixture
def parquet_path(tmp_path: Path) -> Path:
    """Write the JSON article fixture as a parquet file with the HF column layout."""
    rows = json.loads((FIX / "wiki_articles.json").read_text(encoding="utf-8"))
    table = pa.table({k: [r[k] for r in rows] for k in ("id", "url", "title", "text")})
    path = tmp_path / "train-00000-of-00001.parquet"
    pq.write_table(table, path)
    return path


def _binding_uri(v: str) -> dict:
    return {"type": "uri", "value": v}


def _lit(v: str, lang: str | None = None) -> dict:
    d = {"type": "literal", "value": v}
    if lang:
        d["xml:lang"] = lang
    return d


class FakeWikidata:
    """Answers sitelinks/facts queries from an in-memory world; counts calls."""

    def __init__(self, titles: dict[str, str], labels: dict[str, str], facts: list[tuple[str, str, str]]):
        self.titles, self.labels, self.facts = titles, labels, facts
        self.qid_title = {q: t for t, q in titles.items()}
        self.calls: list[dict] = []

    def __call__(self, url: str, body: bytes, headers: dict, timeout: float):
        from urllib.parse import parse_qs

        self.calls.append(headers)
        q = parse_qs(body.decode())["query"][0]
        if "schema:name ?title" in q:
            names = [re.sub(r"\\(.)", r"\1", m) for m in re.findall(r'"((?:[^"\\]|\\.)*)"@en-simple', q)]
            rows = []
            for t in names:
                if t in self.titles:
                    qid = self.titles[t]
                    b = {"item": _binding_uri(wikidata.ENTITY_PREFIX + qid), "title": _lit(t, "en-simple")}
                    if qid in self.labels:
                        b["label"] = _lit(self.labels[qid], "en")
                    rows.append(b)
        else:
            subjects = set(re.findall(r"wd:(Q\d+)", q))
            rows = []
            for s, p, o in self.facts:
                if s not in subjects:
                    continue
                b = {"s": _binding_uri(wikidata.ENTITY_PREFIX + s), "p": _binding_uri(wikidata.PROP_PREFIX + p)}
                if o.startswith("Q"):
                    b["o"] = _binding_uri(wikidata.ENTITY_PREFIX + o)
                    if o in self.labels:
                        b["oLabel"] = _lit(self.labels[o], "en")
                    if o in self.qid_title:
                        b["oTitle"] = _lit(self.qid_title[o], "en-simple")
                else:
                    b["o"] = {"type": "literal", "value": o, "datatype": "http://www.w3.org/2001/XMLSchema#decimal"}
                rows.append(b)
        return 200, {}, json.dumps({"head": {"vars": []}, "results": {"bindings": rows}}).encode()


# --------------------------------------------------------------------------- wiki: text + split


def test_normalize_text_nfc_newlines_and_controls():
    raw = "Café\r\nline2\rline3\u0007\u001e\u0000 tab\there\x85 "
    out = wiki.normalize_text(raw)
    assert out == "Café\nline2\nline3 tab\there"
    assert unicodedata.is_normalized("NFC", out)
    assert "\x1e" not in out and "\t" in out


def test_split_of_deterministic_ratio_and_nfc_invariant():
    titles = [f"Article {i}" for i in range(20000)]
    splits = [wiki.split_of(t) for t in titles]
    assert splits == [wiki.split_of(t) for t in titles]
    frac = {s: splits.count(s) / len(titles) for s in wiki.SPLITS}
    assert 0.975 < frac["train"] < 0.985
    assert 0.006 < frac["val"] < 0.014 and 0.006 < frac["test"] < 0.014
    assert wiki.split_of("Café") == wiki.split_of("Café")
    # the split is a pure function of sha256(title)
    b = int.from_bytes(hashlib.sha256("Article 7".encode()).digest()[:8], "big") % 10000
    assert wiki.split_of("Article 7") == ("train" if b < 9800 else "val" if b < 9900 else "test")
    with pytest.raises(ValueError):
        wiki.split_of("x", (50, 50, 50))


def test_small_subset_is_independent_of_split():
    titles = [f"T{i}" for i in range(20000)]
    sub = [t for t in titles if wiki.in_small_subset(t)]
    assert 0.08 < len(sub) / len(titles) < 0.12
    assert sum(wiki.split_of(t) != "train" for t in sub) > 0


# --------------------------------------------------------------------------- wiki: parquet + shards


def test_parquet_reading_normalises_and_skips_empty(parquet_path):
    arts = list(wiki.iter_parquet_articles([parquet_path], batch_size=3))
    titles = [a.title for a in arts]
    assert "Empty" not in titles
    assert "Café" in titles  # NFC title
    cafe = next(a for a in arts if a.title == "Café")
    assert "\x1e" not in cafe.text and "\x00" not in cafe.text
    paris = next(a for a in arts if a.title == "Paris")
    assert "\r" not in paris.text and "\x07" not in paris.text


def test_build_shards_index_separator_roundtrip(parquet_path, tmp_path):
    out = tmp_path / "wiki"
    stats = wiki.build_shards(wiki.iter_parquet_articles([parquet_path]), out, shard_bytes=150)
    index = wiki.load_index(out)
    assert stats["duplicates_skipped"] == 1
    assert [e["title"] for e in index].count("Paris") == 1
    assert len(index) == stats["documents"] == 6
    assert len(stats["shards"]) > 3  # small shard_bytes forces rotation
    for e in index:
        assert e["split"] == wiki.split_of(e["title"])
        doc = wiki.read_document(out, e)
        assert doc.startswith(e["title"] + "\n\n")
        assert len(doc.encode("utf-8")) == e["length"]
    # every shard is exactly its indexed documents joined by 0x1E
    for name in stats["shards"]:
        raw = (out / "shards" / name).read_bytes()
        docs = wiki.split_shard_documents(raw)
        expect = [wiki.read_document(out, e).encode() for e in index if e["shard"] == name]
        assert docs == expect
        assert raw.count(wiki.DOC_SEP) == len(expect)
    # exclusion filter for training readers
    got = [e["title"] for e, _ in wiki.iter_documents(out, exclude_titles={"Paris"})]
    assert "Paris" not in got and len(got) == 5


def test_prepare_wiki_is_idempotent(parquet_path, tmp_path):
    msgs = []
    m1 = wiki.prepare_wiki(tmp_path / "w", tmp_path / "c", parquet_paths=[parquet_path], log=msgs.append)
    m2 = wiki.prepare_wiki(tmp_path / "w", tmp_path / "c", parquet_paths=[parquet_path], log=msgs.append)
    assert m1 == m2 and any("skipping" in m for m in msgs)
    (tmp_path / "w" / "index.jsonl").write_text("tampered\n")
    m3 = wiki.prepare_wiki(tmp_path / "w", tmp_path / "c", parquet_paths=[parquet_path], log=msgs.append)
    assert m3["files"] == m1["files"]


# --------------------------------------------------------------------------- wiki: download


class _Resp(io.BytesIO):
    def __init__(self, data: bytes, status: int):
        super().__init__(data)
        self.status = status


class _DroppingResp(_Resp):
    """Delivers ``keep`` bytes then raises a connection error."""

    def __init__(self, data: bytes, status: int, keep: int):
        super().__init__(data[:keep], status)
        self._drop = True

    def read(self, n=-1):
        chunk = super().read(n)
        if not chunk and self._drop:
            raise ConnectionResetError("dropped")
        return chunk


def test_download_resumes_with_range_and_checks_sha(tmp_path):
    payload = bytes(range(256)) * 40
    remote = wiki.RemoteFile("cfg/f.parquet", "https://example.invalid/f", len(payload),
                             hashlib.sha256(payload).hexdigest())
    ranges = []

    def opener(req):
        rng = req.get_header("Range")
        ranges.append(rng)
        if rng is None:
            return _DroppingResp(payload, 200, keep=3000)
        start = int(rng.split("=")[1].rstrip("-"))
        return _Resp(payload[start:], 206)

    path = wiki.download_file(remote, tmp_path, opener=opener, chunk=512, sleep=lambda s: None)
    assert path.read_bytes() == payload
    assert ranges == [None, "bytes=3000-"]
    assert not (tmp_path / "f.parquet.part").exists()
    # cached: no opener call
    assert wiki.download_file(remote, tmp_path, opener=lambda r: pytest.fail("network")) == path


def test_download_cap_and_checksum_mismatch(tmp_path):
    big = wiki.RemoteFile("a/big.parquet", "https://example.invalid/big", 10_000, None)
    with pytest.raises(wiki.DownloadTooLarge):
        wiki.download_file(big, tmp_path, max_bytes=5_000, opener=lambda r: pytest.fail("network"))
    bad = wiki.RemoteFile("a/bad.parquet", "https://example.invalid/bad", 4, "0" * 64)
    with pytest.raises(wiki.ChecksumMismatch):
        wiki.download_file(bad, tmp_path, opener=lambda r: _Resp(b"abcd", 200))
    assert not (tmp_path / "bad.parquet").exists()
    assert not (tmp_path / "bad.parquet.part").exists()  # a corrupt partial is never resumed


class _HeadResp(_Resp):
    def __init__(self, headers: dict):
        super().__init__(b"", 200)
        self.headers = headers


def _opener(get, head_headers=None, log=None):
    """Opener answering HEAD with ``head_headers`` and GET with ``get(req)``."""
    def opener(req):
        if log is not None:
            log.append((req.get_method(), req.get_header("Range")))
        if req.get_method() == "HEAD":
            return _HeadResp(head_headers or {})
        return get(req)
    return opener


@pytest.mark.parametrize("extra", [-5, 5], ids=["short", "long"])
def test_download_final_size_must_match(tmp_path, extra):
    # size known, no sha256: the size check is the only guard against a wrong body
    payload = b"x" * 100
    remote = wiki.RemoteFile("a/f.parquet", "https://example.invalid/f", len(payload), None)
    body = payload[:extra] if extra < 0 else payload + b"y" * extra
    sleeps = []
    with pytest.raises(wiki.ChecksumMismatch):
        wiki.download_file(remote, tmp_path, opener=_opener(lambda r: _Resp(body, 200)), attempts=3,
                           sleep=sleeps.append)
    assert not (tmp_path / "f.parquet").exists()
    if extra < 0:
        assert sleeps == [1.0, 2.0, 4.0]          # short body: resumed, then given up
    else:
        assert not (tmp_path / "f.parquet.part").exists()


def test_download_fallback_never_trusts_unverified_files(tmp_path):
    payload = bytes(range(200)) * 10
    sha = hashlib.sha256(payload).hexdigest()
    fallback = wiki.RemoteFile("cfg/0.parquet", "https://example.invalid/0.parquet", None, None)
    (tmp_path / "0.parquet").write_bytes(b"garbage truncated")
    calls = []
    head = {"Content-Length": str(len(payload)), "X-Linked-Etag": f'"{sha}"'}
    path = wiki.download_file(fallback, tmp_path, opener=_opener(lambda r: _Resp(payload, 200), head, calls),
                              sleep=lambda s: None)
    assert path.read_bytes() == payload                     # garbage replaced, not reused
    assert [m for m, _ in calls] == ["HEAD", "GET"]
    assert json.loads((tmp_path / "0.parquet.verified.json").read_text())["sha256"] == sha
    # verified earlier: reused without network
    assert wiki.download_file(fallback, tmp_path, opener=lambda r: pytest.fail("network")) == path
    # tampered after verification: not reused
    path.write_bytes(payload[:-1] + b"!")
    calls.clear()
    wiki.download_file(fallback, tmp_path, opener=_opener(lambda r: _Resp(payload, 200), head, calls),
                       sleep=lambda s: None)
    assert path.read_bytes() == payload and [m for m, _ in calls] == ["HEAD", "GET"]


def test_download_fallback_size_from_head_and_refusal(tmp_path):
    payload = b"z" * 300
    fallback = wiki.RemoteFile("cfg/1.parquet", "https://example.invalid/1.parquet", None, None)
    # no size from the listing or HEAD: refused before any GET
    calls = []
    with pytest.raises(wiki.UnverifiedDownload):
        wiki.download_file(fallback, tmp_path, opener=_opener(lambda r: pytest.fail("GET"), {}, calls))
    assert [m for m, _ in calls] == ["HEAD"]
    # HEAD gives only Content-Length: a body that closes early is not accepted
    head = {"Content-Length": str(len(payload))}
    with pytest.raises(wiki.ChecksumMismatch):
        wiki.download_file(fallback, tmp_path, opener=_opener(lambda r: _Resp(payload[:120], 200), head),
                           attempts=2, sleep=lambda s: None)
    assert not (tmp_path / "1.parquet").exists()
    # ... and the complete body is
    got = wiki.download_file(fallback, tmp_path, opener=_opener(lambda r: _Resp(payload, 200), head),
                             sleep=lambda s: None)
    assert got.read_bytes() == payload
    # a HEAD size contradicting the listed size is an error
    listed = wiki.RemoteFile("cfg/2.parquet", "https://example.invalid/2", 10, None)
    with pytest.raises(wiki.ChecksumMismatch):
        wiki.download_file(listed, tmp_path, opener=_opener(lambda r: pytest.fail("GET"), {"Content-Length": "11"}))


@pytest.mark.parametrize("code,raised", [(404, True), (403, True), (416, False), (429, False), (503, False)])
def test_download_http_errors(tmp_path, code, raised):
    payload = b"q" * 50
    remote = wiki.RemoteFile("a/e.parquet", "https://example.invalid/e", len(payload),
                             hashlib.sha256(payload).hexdigest())
    tries = []

    def get(req):
        tries.append(req.get_header("Range"))
        if len(tries) == 1:
            raise urllib.error.HTTPError(req.full_url, code, "err", {}, None)
        return _Resp(payload, 200)

    sleeps = []
    if raised:  # 4xx other than 416/429: at once, no retry
        with pytest.raises(urllib.error.HTTPError):
            wiki.download_file(remote, tmp_path, opener=_opener(get), sleep=sleeps.append)
        assert sleeps == [] and len(tries) == 1
    else:
        path = wiki.download_file(remote, tmp_path, opener=_opener(get), sleep=sleeps.append)
        assert path.read_bytes() == payload and len(tries) == 2 and sleeps == [1.0]


def test_download_retries_incomplete_read(tmp_path):
    payload = b"r" * 64
    remote = wiki.RemoteFile("a/i.parquet", "https://example.invalid/i", len(payload),
                             hashlib.sha256(payload).hexdigest())
    n = []

    def get(req):
        n.append(1)
        if len(n) == 1:
            raise http.client.IncompleteRead(b"rr")
        return _Resp(payload, 200)

    assert wiki.download_file(remote, tmp_path, opener=_opener(get), sleep=lambda s: None).read_bytes() == payload


def test_discover_parquet_files_from_tree_and_fallback():
    tree = [{"type": "file", "path": "20231101.simple/train-00000-of-00001.parquet", "size": 10,
             "lfs": {"oid": "ab" * 32, "size": 10}}, {"type": "file", "path": "README.md", "size": 3}]
    files = wiki.discover_parquet_files(get_json=lambda url: tree)
    assert len(files) == 1 and files[0].sha256 == "ab" * 32 and files[0].size == 10
    assert files[0].url.endswith("/resolve/main/20231101.simple/train-00000-of-00001.parquet")
    calls = []

    def gj(url):
        calls.append(url)
        return [] if "/tree/" in url else ["https://huggingface.co/x/0.parquet"]

    files = wiki.discover_parquet_files(get_json=gj)
    assert files[0].url == "https://huggingface.co/x/0.parquet" and files[0].sha256 is None


# --------------------------------------------------------------------------- wikidata


def test_parse_sitelinks_fixture():
    links = wikidata.parse_sitelinks(json.loads((FIX / "sparql_sitelinks.json").read_text()))
    assert links["Paris"] == ("Q90", "Paris")
    assert links["Hydrogen"] == ("Q556", "hydrogen")
    assert links["Bug (2006 movie)"] == ("Q1002251", "")


def test_parse_facts_fixture():
    resp = json.loads((FIX / "sparql_facts.json").read_text())
    facts, objects = wikidata.parse_facts(resp, {"Q90": "Paris", "Q7186": "Marie Curie", "Q556": "hydrogen"})
    keys = [f.key for f in facts]
    assert len(keys) == len(set(keys)) == 5  # duplicate row merged; bnode + genid skipped
    assert ("Q556", "P1086", "1") in keys  # "1.0"^^decimal -> "1"
    by = {f.key: f for f in facts}
    assert by[("Q90", "P17", "Q142")].object_label == "France"
    assert by[("Q7186", "P106", "Q593644")].object_label == ""  # no English label
    assert objects == {"Q142": ("France", "France"), "Q270": ("Warsaw", "Warsaw")}
    assert facts == wikidata.sort_facts(facts)


def test_queries_escape_and_batch():
    q = wikidata.sitelinks_query(['He said "hi"', "back\\slash"])
    assert '"He said \\"hi\\""@en-simple' in q and '"back\\\\slash"@en-simple' in q
    assert "<https://simple.wikipedia.org/>" in q
    fq = wikidata.facts_query(["Q1", "Q2"])
    assert "wd:Q1 wd:Q2" in fq and all(f"wdt:{p} " in fq + " " for p in wikidata.PROPERTIES)


def test_sparql_client_retries_throttles_and_caches(tmp_path):
    t = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        t[0] += s

    replies = [(429, {"Retry-After": "7"}, b"slow down"), (503, {}, b"busy"),
               (200, {}, b'{"results": {"bindings": []}}')]
    seen = []

    def transport(url, body, headers, timeout):
        seen.append((url, headers, body))
        return replies.pop(0)

    c = wikidata.SparqlClient(tmp_path, transport=transport, sleep=sleep, clock=lambda: t[0])
    assert c.query("SELECT 1") == {"results": {"bindings": []}}
    assert len(seen) == 3 and c.requests == 3
    assert "@" not in wikidata.USER_AGENT and wikidata.USER_AGENT == wiki.USER_AGENT  # generic, no personal details
    assert seen[0][1]["User-Agent"] == "ucm-prototype/0.1 (research; contact via repository)"
    assert seen[0][0] == "https://query.wikidata.org/sparql" and b"query=SELECT+1" in seen[0][2]
    assert sleeps[0] >= 7  # Retry-After honoured
    # cached: no transport call, works offline
    off = wikidata.SparqlClient(tmp_path, offline=True, transport=lambda *a: pytest.fail("network"))
    assert off.query("SELECT 1") == {"results": {"bindings": []}}
    with pytest.raises(wikidata.OfflineCacheMiss):
        off.query("SELECT 2")
    bad = wikidata.SparqlClient(tmp_path / "b", transport=lambda *a: (400, {}, b"syntax"), sleep=sleep)
    with pytest.raises(wikidata.SparqlError):
        bad.query("SELECT nonsense")


def _client(tmp_path, replies, **kw):
    sleeps, seen = [], []

    def transport(url, body, headers, timeout):
        seen.append(body)
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    c = wikidata.SparqlClient(tmp_path, transport=transport, sleep=sleeps.append, min_interval=0.0, **kw)
    return c, sleeps, seen


def test_sparql_backoff_grows_on_repeated_errors(tmp_path):
    ok = (200, {}, b'{"results": {"bindings": []}}')
    c, sleeps, seen = _client(tmp_path, [(503, {}, b"busy")] * 4 + [ok])
    assert c.query("SELECT 1") == {"results": {"bindings": []}}
    assert sleeps == [1.0, 2.0, 4.0, 8.0] and len(seen) == 5
    c, sleeps, seen = _client(tmp_path / "x", [(503, {}, b"busy")] * 3, max_retries=2)
    with pytest.raises(wikidata.SparqlError):
        c.query("SELECT 1")
    assert sleeps == [1.0, 2.0] and len(seen) == 3


def test_sparql_default_retries_ride_out_minutes_of_outage_and_a_rerun_resumes_from_the_cache(tmp_path):
    """A home internet drop or a busy Wikidata: the default client waits 1, 2, 4 ... 256, then 300 s (about 13.5
    minutes in all) before it gives up, and a rerun after giving up resends only the queries without a saved answer."""
    ok = (200, {}, b'{"results": {"bindings": []}}')
    reset = urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))
    c, sleeps, seen = _client(tmp_path, [reset, TimeoutError("The read operation timed out")] * 4 + [reset, ok])
    assert c.max_retries == 10
    assert c.query("SELECT 1") == {"results": {"bindings": []}}
    assert len(seen) == 10 and sleeps == [2.0 ** i for i in range(9)]
    c, sleeps, seen = _client(tmp_path / "down", [reset] * 11)
    with pytest.raises(wikidata.SparqlError, match="11 tries"):
        c.query("SELECT 2")
    assert sleeps[-1] == wikidata.MAX_BACKOFF and len(seen) == 11
    assert sum(sleeps) == 2 ** 9 - 1 + wikidata.MAX_BACKOFF        # 811 s (13.5 min) of waiting before it stops
    # the rerun: answers received before the stop come from the cache, only the missing query is sent
    cache = tmp_path / "resume"
    c, _, seen = _client(cache, [ok, ok])
    c.query("SELECT 'a'"), c.query("SELECT 'b'")
    c, _, seen = _client(cache, [ok])
    for q in ("SELECT 'a'", "SELECT 'b'", "SELECT 'c'"):
        c.query(q)
    assert len(seen) == 1 and c.cache_hits == 2


def test_prepare_reports_a_network_stop_in_one_message_without_a_traceback(tmp_path, monkeypatch, capsys):
    def down(*a, **k):
        raise wikidata.SparqlError("no usable answer after 11 tries; last HTTP -1: ConnectionResetError")

    monkeypatch.setattr(prepare, "run", down)
    assert prepare.main(["--out", str(tmp_path / "o")]) == 3
    err = capsys.readouterr().err
    assert err.startswith("stopped: Wikidata or the Wikipedia download did not answer") and "rerun" in err
    assert "Traceback" not in err and "ConnectionResetError" in err
    monkeypatch.setattr(prepare, "run", lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.URLError(TimeoutError("timed out"))))
    assert prepare.main(["--out", str(tmp_path / "o")]) == 3


def test_sparql_truncated_200_and_incomplete_read_are_retried(tmp_path):
    good = b'{"results": {"bindings": [{"x": {"type": "literal", "value": "1"}}]}}'
    truncated = good[:30] + b"\njava.util.concurrent.TimeoutException\n\tat com.bigdata..."
    c, sleeps, seen = _client(tmp_path, [(200, {}, truncated), http.client.IncompleteRead(b"{"),
                                         (200, {}, good)])
    assert c.query("SELECT 1") == json.loads(good)
    assert len(seen) == 3 and sleeps == [1.0, 2.0]
    assert c.cache_path("SELECT 1").read_bytes() == good
    c, _, _ = _client(tmp_path / "t", [(200, {}, truncated)] * 3, max_retries=2)
    with pytest.raises(wikidata.SparqlError, match="invalid JSON"):
        c.query("SELECT 2")
    assert not c.cache_path("SELECT 2").exists()  # a truncated body is never cached


def test_sparql_retry_after_honoured_in_full_or_aborts(tmp_path):
    ok = (200, {}, b"{}")
    # within the cap: the full Retry-After is slept (no silent 300 s cut)
    c, sleeps, seen = _client(tmp_path / "a", [(429, {"Retry-After": "900"}, b"slow"), ok], max_retry_after=1000.0)
    assert c.query("SELECT 1") == {} and sleeps == [900.0]
    # above the cap: stop with a clear error instead of retrying early
    c, sleeps, seen = _client(tmp_path / "b", [(429, {"retry-after": "900"}, b"slow"), ok])
    assert wikidata.MAX_RETRY_AFTER < 900
    with pytest.raises(wikidata.RetryAfterTooLong, match="Retry-After"):
        c.query("SELECT 1")
    assert len(seen) == 1 and sleeps == []
    # HTTP-date form
    now = 1_700_000_000.0
    date = email.utils.formatdate(now + 42, usegmt=True)
    assert wikidata.parse_retry_after(date, now=now) == pytest.approx(42.0)
    assert wikidata.parse_retry_after("soon") is None


def test_sparql_client_rate_limit_one_per_second(tmp_path):
    t = [100.0]
    starts = []

    def transport(url, body, headers, timeout):
        starts.append(t[0])
        t[0] += 0.2  # the request itself takes 0.2 s
        return 200, {}, b"{}"

    def sleep(s):
        t[0] += s

    c = wikidata.SparqlClient(tmp_path, transport=transport, sleep=sleep, clock=lambda: t[0])
    for i in range(4):
        c.query(f"SELECT {i}")
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g >= 1.0 - 1e-9 for g in gaps)


def test_collect_small_mode_expands_and_tsv_roundtrip(tmp_path):
    world = FakeWikidata(
        titles={"Marie Curie": "Q7186", "Warsaw": "Q270", "Poland": "Q36"},
        labels={"Q7186": "Marie Curie", "Q270": "Warsaw", "Q36": "Poland", "Q515": "city", "Q46": "Europe"},
        facts=[("Q7186", "P19", "Q270"), ("Q7186", "P27", "Q36"), ("Q270", "P17", "Q36"),
               ("Q270", "P31", "Q515"), ("Q36", "P30", "Q46")],
    )
    c = wikidata.SparqlClient(tmp_path / "c", transport=world, sleep=lambda s: None)
    facts, ents = wikidata.collect(c, ["Marie Curie"], target_facts=10, seed_fraction=0.1)
    assert {f.key for f in facts} == set(map(tuple, world.facts))
    assert all(e.fetched for e in ents.values() if e.qid in {"Q7186", "Q270", "Q36"})
    wikidata.write_facts_tsv(tmp_path / "f.tsv", facts)
    assert wikidata.read_facts_tsv(tmp_path / "f.tsv") == facts
    wikidata.write_entities_tsv(tmp_path / "e.tsv", ents)
    assert wikidata.read_entities_tsv(tmp_path / "e.tsv") == ents


# --------------------------------------------------------------------------- align


def test_find_mention_word_boundaries_and_case():
    assert align.find_mention("PARIS is big", "Paris") == (0, 5)
    assert align.find_mention("A Parisian cafe", "Paris") is None
    assert align.find_mention("He likes C++ a lot", "C++") == (9, 12)
    assert align.find_mention("number 10 here", "1") is None
    assert align.find_mention("number 1 here", "1") == (7, 8)
    assert align.find_mention("the United  States", "United States") == (4, 18)
    assert align.find_mention("x", "x") is None  # too short
    assert align.find_mention("rock_n_roll", "rock") is None  # underscore is a word char


def test_split_sentences_offsets():
    text = "Title\n\nFirst one. Second (two)! \"Third\" here? 4 more.\nLast"
    spans = align.split_sentences(text)
    sents = [text[s:e] for s, e in spans]
    assert sents == ["Title", "First one.", "Second (two)!", "\"Third\" here?", "4 more.", "Last"]


def test_subject_aliases_strip_parenthetical():
    assert align.subject_aliases("Bug", "Bug (2006 movie)") == ["Bug (2006 movie)", "Bug"]


def test_align_document_records():
    doc = wiki.format_document("Marie Curie", "Marie Curie was a scientist. She was born in Warsaw, Poland.\n\n"
                                              "Curie worked in WARSAW once. Marie Curie lived in Warsawa.")
    facts = [Fact("Q7186", "Marie Curie", "P19", "Q270", "Warsaw"),
             Fact("Q7186", "Marie Curie", "P27", "Q36", "Poland"),
             Fact("Q7186", "Marie Curie", "P106", "Q1", "")]
    recs = list(align.align_document(doc, "Marie Curie", facts, "Marie Curie"))
    # "She was born in Warsaw, Poland." lacks the subject; "Curie worked in WARSAW" lacks a full alias;
    # "lived in Warsawa" is not a word-boundary match -> nothing aligns.
    assert recs == []
    doc2 = wiki.format_document("Hydrogen", "Hydrogen has the atomic number 1 and is light. Hydrogen is in 10 stars.")
    recs = list(align.align_document(doc2, "Hydrogen", [Fact("Q556", "hydrogen", "P1086", "1", "1")], "hydrogen"))
    assert len(recs) == 1
    r = recs[0]
    assert doc2[r["doc_start"]:r["doc_end"]] == r["sentence"]
    assert r["sentence"][slice(*r["subject_span"])].lower() == "hydrogen"
    assert r["sentence"][slice(*r["object_span"])] == "1"


def test_align_facts_uses_title_alias_and_skips_missing_articles():
    docs = {"Bug (2006 movie)": (wiki.format_document("Bug (2006 movie)", "Bug is a 2006 American horror movie."),
                                 "train")}
    ents = {"Q1": Entity("Q1", "Bug", "Bug (2006 movie)", True), "Q2": Entity("Q2", "Nope", "Missing", True)}
    facts = [Fact("Q1", "Bug", "P31", "Q11424", "horror movie"), Fact("Q2", "Nope", "P31", "Q5", "human")]
    recs, stats = align.align_facts(facts, ents, docs.get)
    assert len(recs) == 1 and recs[0]["split"] == "train" and recs[0]["object_label"] == "horror movie"
    assert stats["subjects_without_article"] == 1 and stats["facts_aligned"] == 1


# --------------------------------------------------------------------------- evalsets


def synthetic_world(n_people: int = 400):
    """A small consistent world: countries, cities, people; every entity fully fetched."""
    countries = [(f"Q{1000 + i}", f"Countria{i}") for i in range(12)]
    facts: list[Fact] = []
    labels = {}
    conts = [("Q900", "Eurasia"), ("Q901", "Southland")]
    for q, l in conts:
        labels[q] = l
    labels["Q5"], labels["Q515"], labels["Q6256"] = "human", "city", "country"
    cities = []
    for i, (cq, cl) in enumerate(countries):
        labels[cq] = cl
        capital = (f"Q{2000 + i * 10}", f"Capitol{i}")
        for j in range(3):
            q = f"Q{2000 + i * 10 + j}"
            l = capital[1] if j == 0 else f"Town{i}x{j}"
            labels[q] = l
            cities.append((q, cq))
            facts += [Fact(q, l, "P31", "Q515", "city"), Fact(q, l, "P17", cq, cl)]
        facts += [Fact(cq, cl, "P31", "Q6256", "country"), Fact(cq, cl, "P36", capital[0], capital[1]),
                  Fact(cq, cl, "P30", conts[i % 2][0], conts[i % 2][1]),
                  Fact(cq, cl, "P38", f"Q{3000 + i}", f"coin{i}")]
        labels[f"Q{3000 + i}"] = f"coin{i}"
    for k in range(n_people):
        pq_, pl = f"Q{10000 + k}", f"Person Number{k}"
        labels[pq_] = pl
        city, country = cities[k % len(cities)]
        # every third person is a citizen of their birth country (-> 2-hop answer is stored)
        cit = country if k % 3 == 0 else countries[(k + 5) % len(countries)][0]
        facts += [Fact(pq_, pl, "P31", "Q5", "human"), Fact(pq_, pl, "P19", city, labels[city]),
                  Fact(pq_, pl, "P27", cit, labels[cit])]
        if k % 2 == 0:
            facts.append(Fact(pq_, pl, "P106", "Q82955", "politician"))
    labels["Q82955"] = "politician"
    subjects = {f.subject_qid for f in facts}
    # every 7th person (from k = 1) was seen only as an object: fact set not complete
    incomplete = {f"Q{10000 + k}" for k in range(1, n_people, 7)}
    ents = {q: Entity(q, labels[q], labels[q], q in subjects and q not in incomplete)
            for q in labels if q in subjects}
    return wikidata.sort_facts(facts), ents


@pytest.fixture
def built(tmp_path):
    facts, ents = synthetic_world()
    man = evalsets.build_evalsets(facts, ents, tmp_path / "eval", log=lambda s: None)
    sets = {n[:-6]: evalsets.read_jsonl(tmp_path / "eval" / n) for n in evalsets.EVAL_FILES if n.endswith(".jsonl")}
    return facts, ents, man, sets, tmp_path / "eval"


def test_role_split_is_deterministic_and_by_subject(built):
    facts, ents, man, sets, _ = built
    for f in facts:
        assert evalsets.subject_role(f.subject_qid) == evalsets.subject_role(f.subject_qid)
    tr = {r["subject"] for r in sets["facts_train"]}
    ho = {r["subject"] for r in sets["facts_heldout"]}
    ad = {r["subject"] for r in sets["facts_adaptation"]}
    assert ho and tr and not (tr & ho) and not (tr & ad) and not (ho & ad)
    assert len(sets["facts_train"]) + len(sets["facts_heldout"]) + len(sets["facts_adaptation"]) \
        + len(sets["facts_withheld"]) == len(facts)


def test_one_hop_only_from_heldout(built):
    facts, ents, man, sets, _ = built
    train_keys = {(r["subject"], r["property"], r["object"]) for r in sets["facts_train"]}
    heldout_keys = {(r["subject"], r["property"], r["object"]) for r in sets["facts_heldout"]}
    assert sets["qa_1hop"]
    for q in sets["qa_1hop"]:
        for o in q["answer_ids"]:
            assert (q["subject"], q["property"], o) in heldout_keys
            assert (q["subject"], q["property"], o) not in train_keys


def test_two_hop_answers_are_not_stored_facts(built):
    facts, ents, man, sets, _ = built
    objects_of = {}
    keys = {f.key for f in facts}
    for f in facts:
        objects_of.setdefault(f.subject_qid, set()).add(f.obj)
    assert len(sets["qa_2hop"]) > 10
    assert man["two_hop_stats"]["dropped_answer_stored"] > 0  # the citizen-of-birth-country cases
    for q in sets["qa_2hop"]:
        assert not set(q["answer_ids"]) & objects_of[q["subject"]]
        assert q["subject"] not in q["answer_ids"]
        assert all(tuple(t) in keys for t in q["support"])
        assert evalsets.subject_role(q["subject"]) != "adaptation"


def test_unknown_questions_have_no_supporting_fact(built):
    facts, ents, man, sets, _ = built
    sp = {(f.subject_qid, f.property) for f in facts}
    names = {f.subject_label.lower() for f in facts} | {f.object_label.lower() for f in facts}
    kinds = {q["reason"] for q in sets["qa_unknown"]}
    assert kinds == {"absent", "fabricated"}
    for q in sets["qa_unknown"]:
        assert q["answers"] == ["unknown"]
        if q["reason"] == "absent":
            assert (q["subject"], q["property"]) not in sp
        else:
            assert q["subject_label"].lower() not in names


def test_unknown_subjects_are_complete_and_not_adaptation(built):
    facts, ents, man, sets, _ = built
    table = evalsets.FactTable(facts, ents)
    roles = {q: evalsets.subject_role(q) for q in set(table.label) | set(ents)}
    incomplete = {q for q, e in ents.items() if not e.fetched}
    adaptation = {q for q, r in roles.items() if r == "adaptation"}
    assert incomplete and adaptation & table.props.keys()
    every = evalsets.build_unknown(table, roles, n_absent=10**6)   # all candidates, not a sample
    absent = {r["subject"] for r in every if r["reason"] == "absent"}
    assert len(absent) > 20
    assert not absent & incomplete      # completeness is what makes "unknown" sound
    assert not absent & adaptation      # adaptation subjects are not asked about
    assert not {r["subject"] for r in sets["qa_unknown"]} & (incomplete | adaptation)


def _qids_with_role(role: str, n: int, start: int = 50_000) -> list[str]:
    out, q = [], start
    while len(out) < n:
        if evalsets.subject_role(f"Q{q}") == role:
            out.append(f"Q{q}")
        q += 1
    return out


def composition_world():
    """Cities whose continent is stated (3), derivable through their country (3),
    not derivable (2: country without P30), or open (1: country not fetched)."""
    c1, c2, c3 = "Q1001", "Q1002", "Q1003"
    facts = [Fact(c1, "Alpha", "P31", "Q6256", "country"), Fact(c1, "Alpha", "P30", "Q900", "Eurasia"),
             Fact(c2, "Beta", "P31", "Q6256", "country")]
    home = {2001: c1, 2002: c1, 2003: c1, 2004: c1, 2005: c1, 2006: c1, 2007: c2, 2008: c2, 2009: c3}
    names = {c1: "Alpha", c2: "Beta", c3: "Gamma"}
    for n, country in home.items():
        q, lab = f"Q{n}", f"City{n}"
        facts += [Fact(q, lab, "P31", "Q515", "city"), Fact(q, lab, "P17", country, names[country])]
        if n <= 2003:
            facts.append(Fact(q, lab, "P30", "Q900", "Eurasia"))
    ents = {f.subject_qid: Entity(f.subject_qid, f.subject_label, f.subject_label, True) for f in facts}
    ents[c3] = Entity(c3, "Gamma", "Gamma", False)
    return wikidata.sort_facts(facts), ents


def test_unknown_absent_never_derivable_by_composition():
    facts, ents = composition_world()
    table = evalsets.FactTable(facts, ents)
    roles = {q: "train" for q in set(table.label) | set(ents)}
    unk = [r for r in evalsets.build_unknown(table, roles, n_absent=100, n_fabricated=0) if r["reason"] == "absent"]
    # Q2004-6: Alpha is on Eurasia -> derivable; Q2009: Gamma's facts unknown -> open
    assert sorted((r["subject"], r["property"]) for r in unk) == [("Q2007", "P30"), ("Q2008", "P30")]
    assert evalsets.derivable_objects("Q2004", "P30", table.objects) == {"Q900"}
    assert evalsets.derivable_objects("Q2007", "P30", table.objects) == set()
    rep = evalsets.compute_leakage(facts, {"qa_unknown": unk}, {}, ents, [], set())
    assert rep["checks"]["unknown_absent_derivable"] == 0
    bad = unk + [dict(unk[0], subject="Q2004", subject_label="City2004")]
    assert evalsets.compute_leakage(facts, {"qa_unknown": bad}, {}, ents, [], set())["checks"][
        "unknown_absent_derivable"] == 1


def test_symmetric_inverse_facts_are_withheld(tmp_path):
    (h,), (t1, t2), (a,) = _qids_with_role("heldout", 1), _qids_with_role("train", 2), _qids_with_role("adaptation", 1)
    name = {h: "Held", t1: "TrainOne", t2: "TrainTwo", a: "Adapt"}
    facts = []
    for x, y in ((h, t1), (t1, t2), (a, t1), (a, h)):
        facts += [Fact(x, name[x], "P47", y, name[y]), Fact(y, name[y], "P47", x, name[x])]
    for q in name:
        facts.append(Fact(q, name[q], "P31", "Q6256", "country"))
    facts = wikidata.sort_facts(facts)
    parts = evalsets.split_facts(facts)
    withheld = {f.key for f in parts["withheld"]}
    assert withheld == {(t1, "P47", h), (t1, "P47", a), (a, "P47", h)}
    assert (h, "P47", t1) in {f.key for f in parts["heldout"]}
    assert (t1, "P47", t2) in {f.key for f in parts["train"]}
    assert (a, "P47", t1) in {f.key for f in parts["adaptation"]}

    ents = {q: Entity(q, name[q], name[q], True) for q in name}
    evalsets.build_evalsets(facts, ents, tmp_path / "ev", log=lambda s: None)
    sets = {n[:-6]: evalsets.read_jsonl(tmp_path / "ev" / n) for n in evalsets.EVAL_FILES if n.endswith(".jsonl")}
    q1 = [r for r in sets["qa_1hop"] if r["property"] == "P47"]
    assert q1 and set(q1[0]["answer_ids"]) == {t1, a}
    rep = evalsets.compute_leakage(facts, sets, {}, ents, [], {"Adapt"})
    assert rep["ok"], rep["checks"]
    assert rep["checks"]["onehop_answer_stored_as_inverse"] == 0
    assert rep["marked"]["symmetric_facts_withheld"] == 3
    leak = dict(sets, facts_train=sets["facts_train"] + [{"subject": t1, "property": "P47", "object": h}])
    assert evalsets.compute_leakage(facts, leak, {}, ents, [], {"Adapt"})["checks"][
        "onehop_answer_stored_as_inverse"] == 1


def test_adaptation_alignments_are_not_train_split():
    (a,), (t,) = _qids_with_role("adaptation", 1), _qids_with_role("train", 1)
    docs = {"Adapt": (wiki.format_document("Adapt", "Adapt is a poet."), "train"),
            "Trainee": (wiki.format_document("Trainee", "Trainee is a poet."), "train")}
    ents = {a: Entity(a, "Adapt", "Adapt", True), t: Entity(t, "Trainee", "Trainee", True)}
    facts = [Fact(a, "Adapt", "P106", "Q49757", "poet"), Fact(t, "Trainee", "P106", "Q49757", "poet")]
    recs, stats = align.align_facts(facts, ents, docs.get)
    by = {r["subject"]: r for r in recs}
    assert by[a]["role"] == "adaptation" and by[a]["wiki_split"] == "train" and by[a]["split"] == "excluded"
    assert by[t]["role"] == "train" and by[t]["split"] == "train"
    assert stats["records_excluded_adaptation"] == 1
    sets = {"facts_adaptation": [{"subject": a, "property": "P106", "object": "Q49757"}],
            "facts_train": [{"subject": t, "property": "P106", "object": "Q49757"}]}
    rep = evalsets.compute_leakage(facts, sets, {}, ents, recs, {"Adapt"})
    assert rep["checks"]["alignment_train_split_adaptation_subject"] == 0
    assert rep["marked"]["adaptation_subject_alignments_excluded"] == 1
    bad = [dict(r, split="train") for r in recs]
    assert evalsets.compute_leakage(facts, sets, {}, ents, bad, {"Adapt"})["checks"][
        "alignment_train_split_adaptation_subject"] == 1


def test_edit_pairs_alternative_is_false_and_same_type(built):
    facts, ents, man, sets, _ = built
    keys = {f.key for f in facts}
    assert sets["edit_pairs"]
    for e in sets["edit_pairs"]:
        assert (e["subject"], e["property"], e["old_object"]) in keys
        assert (e["subject"], e["property"], e["new_object"]) not in keys
        assert evalsets.subject_role(e["subject"]) == "train"
    p19 = [e for e in sets["edit_pairs"] if e["property"] == "P19"]
    assert p19 and all(e["type_basis"] == "shared_class" for e in p19)  # city -> another city


def test_adaptation_set_and_exclusion_list(built):
    facts, ents, man, sets, ev = built
    excl = set((ev / "adaptation_exclude_titles.txt").read_text().splitlines())
    ad = {r["subject"] for r in sets["facts_adaptation"]}
    assert ad and {ents[q].title for q in ad} == excl
    assert all(r["subject"] in ad for r in sets["adaptation"])


def test_build_is_deterministic(tmp_path):
    facts, ents = synthetic_world()
    m1 = evalsets.build_evalsets(facts, ents, tmp_path / "a", log=lambda s: None)
    m2 = evalsets.build_evalsets(list(reversed(facts)), ents, tmp_path / "b", log=lambda s: None)
    assert m1["files"] == m2["files"] and m1["counts"] == m2["counts"]


def test_compute_leakage_ok_and_detects_injected_leak(built):
    facts, ents, man, sets, ev = built
    excl = set((ev / "adaptation_exclude_titles.txt").read_text().splitlines())
    rep = evalsets.compute_leakage(facts, sets, {}, ents, [], excl)
    assert rep["ok"], rep["checks"]
    leaked = dict(sets)
    leaked["facts_train"] = sets["facts_train"] + sets["facts_heldout"][:1]
    rep2 = evalsets.compute_leakage(facts, leaked, {}, ents, [], excl)
    assert not rep2["ok"] and rep2["checks"]["subjects_train_and_heldout"] == 1
    bad_unknown = dict(sets)
    q = sets["qa_1hop"][0]
    bad_unknown["qa_unknown"] = [{"reason": "absent", "subject": q["subject"], "property": q["property"],
                                  "answers": ["unknown"], "subject_label": "x"}]
    assert evalsets.compute_leakage(facts, bad_unknown, {}, ents, [], excl)["checks"]["unknown_absent_has_fact"] == 1
    rep3 = evalsets.compute_leakage(facts, sets, {}, ents, [], set())
    assert rep3["checks"]["adaptation_article_not_in_exclusion_list"] > 0


def _inject(name: str, facts, sets):
    """Return (sets, alignments, exclude_override) violating the hard check ``name`` once."""
    s = {k: list(v) for k, v in sets.items()}
    ho = s["facts_heldout"][0]["subject"]
    ad = s["facts_adaptation"][0]["subject"]
    tr = s["facts_train"][0]
    one, two = s["qa_1hop"][0], s["qa_2hop"][0]
    stored = next(f.obj for f in facts if f.subject_qid == two["subject"])
    absent = {"reason": "absent", "answers": ["unknown"], "subject_label": "x"}
    align_, excl = [], None
    if name == "subjects_train_and_heldout":
        s["facts_train"].append(s["facts_heldout"][0])
    elif name == "subjects_train_and_adaptation":
        s["facts_train"].append(s["facts_adaptation"][0])
    elif name == "subjects_heldout_and_adaptation":
        s["facts_heldout"].append(s["facts_adaptation"][0])
    elif name == "onehop_pair_in_train_or_adaptation_facts":
        s["qa_1hop"].append({"subject": tr["subject"], "property": tr["property"], "answer_ids": [tr["object"]]})
    elif name == "onehop_answer_not_heldout_fact":
        s["qa_1hop"][0] = dict(one, answer_ids=one["answer_ids"] + ["Q999999"])
    elif name == "twohop_answer_is_stored_fact":
        s["qa_2hop"][0] = dict(two, answer_ids=two["answer_ids"] + [stored])
    elif name == "twohop_support_missing":
        s["qa_2hop"][0] = dict(two, support=two["support"] + [["Q1", "P17", "Q2"]])
    elif name == "twohop_uses_adaptation_subject":
        s["qa_2hop"][0] = dict(two, bridges=two["bridges"] + [ad])
    elif name == "unknown_absent_has_fact":
        s["qa_unknown"].append(dict(absent, subject=facts[0].subject_qid, property=facts[0].property))
    elif name == "unknown_absent_derivable":       # a city's continent, through its country
        s["qa_unknown"].append(dict(absent, subject="Q2001", property="P30"))
    elif name == "unknown_fabricated_name_exists":
        s["qa_unknown"].append({"reason": "fabricated", "answers": ["unknown"], "subject": None,
                                "subject_label": facts[0].subject_label, "property": "P17"})
    elif name == "unknown_gold_not_unknown":
        s["qa_unknown"][0] = dict(s["qa_unknown"][0], answers=["Paris"])
    elif name == "edit_new_object_already_true":
        s["edit_pairs"][0] = dict(s["edit_pairs"][0], new_object=s["edit_pairs"][0]["old_object"])
    elif name == "edit_old_fact_not_train":
        s["edit_pairs"][0] = dict(s["edit_pairs"][0], subject=ho)
    elif name == "adaptation_qa_subject_in_train_or_heldout":
        s["adaptation"].append({"subject": tr["subject"], "property": "P31", "answer_ids": []})
    elif name == "adaptation_article_not_in_exclusion_list":
        excl = set()
    elif name == "onehop_answer_stored_as_inverse":
        s["facts_train"].append({"subject": "Q77", "property": "P47", "object": ho})
        s["qa_1hop"].append({"subject": ho, "property": "P47", "answer_ids": ["Q77"]})
    elif name == "adaptation_answer_stored_as_inverse":
        s["facts_train"].append({"subject": "Q77", "property": "P47", "object": ad})
        s["adaptation"].append({"subject": ad, "property": "P47", "answer_ids": ["Q77"]})
    elif name == "alignment_train_split_adaptation_subject":
        align_ = [{"split": "train", "subject": ad, "property": "P31", "object": "Q5"}]
    else:
        raise AssertionError(f"no injection for hard check {name}")
    return s, align_, excl


def test_every_hard_leakage_check_counts_an_injected_violation(built):
    facts, ents, man, sets, ev = built
    excl = set((ev / "adaptation_exclude_titles.txt").read_text().splitlines())
    base = evalsets.compute_leakage(facts, sets, {}, ents, [], excl)
    assert base["ok"] and set(base["checks"].values()) == {0}
    for name in base["checks"]:                       # a new hard check needs an injection here
        s, al, ex = _inject(name, facts, sets)
        rep = evalsets.compute_leakage(facts, s, {}, ents, al, excl if ex is None else ex)
        assert rep["checks"][name] >= 1, name
        assert not rep["ok"], name


# --------------------------------------------------------------------------- end to end (offline)


def test_prepare_pipeline_offline_end_to_end_and_idempotent(parquet_path, tmp_path):
    world = FakeWikidata(
        titles={"Paris": "Q90", "Marie Curie": "Q7186", "Hydrogen": "Q556", "Bug (2006 movie)": "Q1002251",
                "Warsaw": "Q270", "Café": "Q30022", "Poland": "Q36", "France": "Q142"},
        labels={"Q90": "Paris", "Q7186": "Marie Curie", "Q556": "hydrogen", "Q1002251": "Bug", "Q270": "Warsaw",
                "Q30022": "coffeehouse", "Q36": "Poland", "Q142": "France", "Q5": "human", "Q515": "city",
                "Q46": "Europe", "Q11424": "movie", "Q169470": "physicist"},
        facts=[("Q90", "P17", "Q142"), ("Q90", "P31", "Q515"), ("Q90", "P30", "Q46"),
               ("Q7186", "P31", "Q5"), ("Q7186", "P19", "Q270"), ("Q7186", "P27", "Q36"),
               ("Q7186", "P106", "Q169470"), ("Q270", "P17", "Q36"), ("Q270", "P31", "Q515"),
               ("Q556", "P1086", "1"), ("Q1002251", "P31", "Q11424")],
    )
    out = tmp_path / "out"
    m1 = prepare.run(out, parquet_paths=[parquet_path], sparql_transport=world, log=lambda s: None)
    calls = len(world.calls)
    assert calls > 0
    m2 = prepare.run(out, parquet_paths=[parquet_path], sparql_transport=world, log=lambda s: None)
    assert len(world.calls) == calls  # everything served from cache
    assert m1["files"] == m2["files"]
    assert m1["steps"]["leakage_ok"] is True
    assert m1["steps"]["wikidata"]["facts"] == len(world.facts)
    for rel in ("wiki/index.jsonl", "wikidata/facts.tsv", "align/alignments.jsonl", "eval/qa_1hop.jsonl",
                "eval/leakage.json"):
        assert rel in m1["files"]
    recs = align.read_alignments(out / "align" / "alignments.jsonl")
    pairs = {(r["subject"], r["property"], r["object"]) for r in recs}
    assert ("Q556", "P1086", "1") in pairs  # "Hydrogen has the atomic number 1"
    assert ("Q90", "P17", "Q142") in pairs  # "Paris is the capital city of France."
    assert ("Q7186", "P19", "Q270") not in pairs  # "She was born in Warsaw" has no subject mention
    rep = evalsets.leakage_report(out, write=False)
    assert rep["ok"]
    # every listed file hash is current
    for rel, digest in m2["files"].items():
        assert wiki.sha256_file(out / rel) == digest
