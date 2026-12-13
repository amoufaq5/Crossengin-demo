"""Simple English Wikipedia ingestion: download, normalise, split, shard.

Source: Hugging Face dataset ``wikimedia/wikipedia``, config
``20231101.simple`` (one parquet file, ~157 MB; columns id, url, title, text).
Licence: CC BY-SA 4.0 (see ``unified/DATA_LICENSES.md``).

Pipeline (all deterministic):

1. ``discover_parquet_files`` lists the parquet file(s) via the Hub tree API
   (which also gives the git-LFS sha256 and byte size); falls back to the
   ``/parquet`` API (URLs only) if the tree API gives nothing.
2. ``download_file`` streams to ``<name>.part`` and resumes with an HTTP
   ``Range`` request after an interruption; the finished file is renamed into
   place only after its size and sha256 match. For a fallback URL the size
   (and, where the Hub sends it, the sha256) come from an HTTP HEAD request;
   without at least a size the download is refused (``UnverifiedDownload``),
   and a cached file is reused only if a ``.verified.json`` record written
   after a verified download still matches it.
3. ``iter_parquet_articles`` reads rows with pyarrow in record batches.
4. ``normalize_text`` applies Unicode NFC, turns CR/CRLF into LF and removes
   control characters (Unicode category Cc) except TAB and LF. This also
   removes 0x1E, so the document separator can never occur inside a document.
5. ``split_of`` assigns train/val/test from sha256(NFC title) -- 98/1/1 by
   default, measured in buckets of 1/10000.
6. ``build_shards`` writes raw UTF-8 bytes per split into ``shards/<split>-
   NNNNN.bin``; every document is ``title + "\\n\\n" + text`` followed by one
   0x1E byte. ``index.jsonl`` has one line per document with its shard, byte
   offset and byte length (separator excluded).

Heldout / adaptation subjects of the eval sets are *not* removed here; they
are marked later by ``ucm.data.evalsets`` (see ``leakage_report``) and a
reader can skip titles with ``iter_documents(..., exclude_titles=...)``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional, Sequence

HF_DATASET = "wikimedia/wikipedia"
HF_CONFIG = "20231101.simple"
HF_TREE_API = "https://huggingface.co/api/datasets/{dataset}/tree/main/{config}"
HF_PARQUET_API = "https://huggingface.co/api/datasets/{dataset}/parquet/{config}/train"
HF_RESOLVE = "https://huggingface.co/datasets/{dataset}/resolve/main/{path}"
USER_AGENT = "ucm-prototype/0.1 (research; contact via repository)"

DOC_SEP = b"\x1e"
SPLITS = ("train", "val", "test")
BUCKETS = 10_000
# (train, val, test) sizes in buckets of 1/10000 -> 98% / 1% / 1%.
DEFAULT_SPLIT = (9_800, 100, 100)
# --small keeps articles whose *second* hash bucket is below this (10%).
SMALL_SUBSET_BUCKETS = 1_000
DEFAULT_SHARD_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_DOWNLOAD_BYTES = 600 * 1024 * 1024

# Control characters to strip: C0 except TAB (0x09) and LF (0x0A), DEL, C1.
_CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class DownloadTooLarge(RuntimeError):
    """Raised when a download would exceed the configured byte cap."""


class ChecksumMismatch(RuntimeError):
    """Raised when a finished download does not match its expected sha256/size."""


class UnverifiedDownload(RuntimeError):
    """Raised when neither the listing nor an HTTP HEAD gives a size to verify a download against."""


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

@dataclass(frozen=True)
class RemoteFile:
    """A file on the Hub: repo path, download URL, size in bytes, sha256 hex (or None)."""

    path: str
    url: str
    size: Optional[int]
    sha256: Optional[str]


@dataclass(frozen=True)
class Article:
    """One Wikipedia article after normalisation. ``page_id`` is the MediaWiki page id."""

    page_id: str
    url: str
    title: str
    text: str


# --------------------------------------------------------------------------- hashing / split


def sha256_bytes(data: bytes) -> str:
    """Return the sha256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str, chunk: int = 1 << 20) -> str:
    """Return the sha256 hex digest of a file, read in ``chunk``-byte blocks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def hash_bucket(key: str, part: int = 0, buckets: int = BUCKETS) -> int:
    """Map ``key`` to an integer bucket in ``[0, buckets)``.

    Uses bytes ``[8*part, 8*part+8)`` of sha256(UTF-8 key) as a big-endian
    integer, so different ``part`` values give independent assignments
    (part 0 = train/val/test split, part 1 = small-subset selection).
    """
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[8 * part: 8 * part + 8], "big") % buckets


def split_of(title: str, split: Sequence[int] = DEFAULT_SPLIT) -> str:
    """Return ``"train"``, ``"val"`` or ``"test"`` for an article title.

    ``split`` gives the bucket counts (out of 10000) for train, val, test;
    the default is 98/1/1 percent. The title is NFC-normalised first so that
    equivalent spellings land in the same split.
    """
    if sum(split) != BUCKETS:
        raise ValueError(f"split buckets must sum to {BUCKETS}, got {split}")
    b = hash_bucket(unicodedata.normalize("NFC", title), part=0)
    if b < split[0]:
        return "train"
    if b < split[0] + split[1]:
        return "val"
    return "test"


def in_small_subset(title: str, keep_buckets: int = SMALL_SUBSET_BUCKETS) -> bool:
    """True if ``title`` belongs to the ``--small`` subset (default 10% of articles)."""
    return hash_bucket(unicodedata.normalize("NFC", title), part=1) < keep_buckets


def title_order_key(title: str) -> str:
    """Deterministic, content-independent ordering key: sha256 hex of the NFC title."""
    return sha256_bytes(unicodedata.normalize("NFC", title).encode("utf-8"))


# --------------------------------------------------------------------------- text


def normalize_text(text: str) -> str:
    """Normalise article text: NFC, CR/CRLF -> LF, drop control chars except TAB/LF, strip ends."""
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub("", text)
    return text.strip()


def format_document(title: str, text: str) -> str:
    """Return the shard document string for an article: ``title``, a blank line, ``text``."""
    return f"{title}\n\n{text}"


# --------------------------------------------------------------------------- HTTP / download


def _default_open(req: urllib.request.Request, timeout: float = 60.0):
    """Open ``req`` with urllib (honours HTTPS_PROXY and SSL_CERT_FILE from the environment)."""
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_json(url: str, opener: Callable = _default_open) -> object:
    """GET ``url`` and decode its JSON body."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with opener(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def discover_parquet_files(
    dataset: str = HF_DATASET,
    config: str = HF_CONFIG,
    get_json: Callable[[str], object] = fetch_json,
) -> list[RemoteFile]:
    """List the parquet files of ``dataset``/``config`` on the Hub, sorted by path.

    Primary source is the tree API (gives size and LFS sha256). If it lists
    no parquet file, the ``/parquet`` API is used (URLs only, no checksum).
    """
    tree = get_json(HF_TREE_API.format(dataset=dataset, config=config))
    files: list[RemoteFile] = []
    if isinstance(tree, list):
        for entry in tree:
            path = entry.get("path", "")
            if entry.get("type") != "file" or not path.endswith(".parquet"):
                continue
            lfs = entry.get("lfs") or {}
            files.append(RemoteFile(
                path=path,
                url=HF_RESOLVE.format(dataset=dataset, path=path),
                size=lfs.get("size", entry.get("size")),
                sha256=lfs.get("oid"),
            ))
    if not files:
        urls = get_json(HF_PARQUET_API.format(dataset=dataset, config=config))
        for i, url in enumerate(urls if isinstance(urls, list) else []):
            files.append(RemoteFile(path=f"{config}/train-{i:05d}.parquet", url=url, size=None, sha256=None))
    return sorted(files, key=lambda f: f.path)


def _header(headers, name: str) -> Optional[str]:
    """Case-insensitive header lookup on a mapping or ``http.client.HTTPMessage``."""
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except AttributeError:
        return None
    if value is None and isinstance(headers, dict):
        value = {k.lower(): v for k, v in headers.items()}.get(name.lower())
    return value


def head_remote(remote: RemoteFile, opener: Callable = _default_open) -> tuple[Optional[int], Optional[str]]:
    """HTTP HEAD ``remote.url``; return (size in bytes or None, sha256 hex or None).

    The size comes from ``X-Linked-Size`` (Hub LFS redirect) or
    ``Content-Length``; the sha256 from ``X-Linked-Etag`` or ``ETag`` when it
    is a 64-hex-digit value (the Hub sends the LFS sha256 there). Errors give
    (None, None).
    """
    req = urllib.request.Request(remote.url, headers={"User-Agent": USER_AGENT}, method="HEAD")
    try:
        with opener(req) as resp:
            headers = getattr(resp, "headers", None)
    except (OSError, urllib.error.URLError, http.client.HTTPException):
        return None, None
    size = None
    for name in ("X-Linked-Size", "Content-Length"):
        v = _header(headers, name)
        if v is not None and str(v).strip().isdigit():
            size = int(str(v).strip())
            break
    sha = None
    for name in ("X-Linked-Etag", "ETag"):
        v = _header(headers, name)
        if v:
            v = str(v).strip()
            v = v[2:] if v.startswith("W/") else v
            v = v.strip('"').lower()
            if _SHA256_RE.match(v):
                sha = v
                break
    return size, sha


def _verified_record(dest: Path) -> Path:
    """Path of the record written after a verified download of ``dest``."""
    return dest.with_name(dest.name + ".verified.json")


def _cached_ok(dest: Path, remote: RemoteFile) -> bool:
    """True if ``dest`` may be reused: its sha256 matches the expected one, or (no
    expected sha256) it still matches the record of an earlier verified download."""
    if remote.sha256 is not None:
        return sha256_file(dest) == remote.sha256
    rec = _verified_record(dest)
    if not rec.exists():
        return False
    try:
        info = json.loads(rec.read_text())
    except ValueError:
        return False
    if remote.size is not None and info.get("size") != remote.size:
        return False
    return dest.stat().st_size == info.get("size") and sha256_file(dest) == info.get("sha256")


def download_file(
    remote: RemoteFile,
    dest_dir: Path | str,
    max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    opener: Callable = _default_open,
    chunk: int = 1 << 20,
    attempts: int = 5,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda s: None,
) -> Path:
    """Download ``remote`` into ``dest_dir`` resume-safely and return the final path.

    * An existing final file whose sha256 matches is reused (no network). With
      no expected sha256 (``/parquet`` fallback listing) a file is reused only
      if it matches the ``.verified.json`` record of an earlier verified
      download; anything else is deleted and downloaded again.
    * A remote without a size or sha256 is completed with an HTTP HEAD
      (``head_remote``). No size from either source -> ``UnverifiedDownload``
      (nothing is downloaded); a HEAD size that contradicts the listing ->
      ``ChecksumMismatch``.
    * Partial data lives in ``<name>.part``; a new attempt sends
      ``Range: bytes=<have>-`` and appends on HTTP 206 (restarts on 200).
    * Raises ``DownloadTooLarge`` before starting if the announced size is
      over ``max_bytes`` (bytes), or as soon as the received bytes exceed it.
    * Raises ``ChecksumMismatch`` (and deletes the partial file) if the
      finished size or sha256 differs from the announced values; a body that
      ends early is resumed, and still short after ``attempts`` raises too.
    * HTTP 4xx other than 416 (range not satisfiable: restart from byte 0)
      and 429 (retried with backoff) is raised at once (``HTTPError``).
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / Path(remote.path).name
    if dest.exists() and _cached_ok(dest, remote):
        log(f"cached {dest} ({dest.stat().st_size} bytes)")
        return dest
    if remote.size is not None and remote.size > max_bytes:
        raise DownloadTooLarge(f"{remote.path} is {remote.size} bytes > cap {max_bytes} bytes")
    if remote.size is None or remote.sha256 is None:
        h_size, h_sha = head_remote(remote, opener)
        if remote.size is not None and h_size is not None and h_size != remote.size:
            raise ChecksumMismatch(f"{remote.path}: HEAD size {h_size} != listed size {remote.size}")
        remote = RemoteFile(remote.path, remote.url, remote.size if remote.size is not None else h_size,
                            remote.sha256 or h_sha)
        if remote.size is None:
            raise UnverifiedDownload(f"{remote.path}: no size or checksum from the listing or an HTTP HEAD "
                                     f"of {remote.url}; refusing an unverifiable download")
        if dest.exists() and _cached_ok(dest, remote):
            log(f"cached {dest} ({dest.stat().st_size} bytes)")
            return dest
    if dest.exists():
        dest.unlink()
    _verified_record(dest).unlink(missing_ok=True)
    if remote.size is not None and remote.size > max_bytes:
        raise DownloadTooLarge(f"{remote.path} is {remote.size} bytes > cap {max_bytes} bytes")
    part = dest.with_name(dest.name + ".part")
    for attempt in range(attempts):
        have = part.stat().st_size if part.exists() else 0
        if remote.size is not None and have > remote.size:
            part.unlink()
            have = 0
        if remote.size is not None and have == remote.size:
            break
        headers = {"User-Agent": USER_AGENT}
        if have:
            headers["Range"] = f"bytes={have}-"
        req = urllib.request.Request(remote.url, headers=headers)
        try:
            with opener(req) as resp:
                status = getattr(resp, "status", 200)
                if status == 206:
                    mode = "ab"
                else:  # 200: full body (server ignored or did not get a range)
                    mode, have = "wb", 0
                with open(part, mode) as f:
                    while True:
                        block = resp.read(chunk)
                        if not block:
                            break
                        have += len(block)
                        if have > max_bytes:
                            raise DownloadTooLarge(f"{remote.path} exceeded cap {max_bytes} bytes")
                        f.write(block)
            log(f"downloaded {have} bytes of {remote.path}")
            if have >= remote.size:
                break
            log(f"body ended early ({have}/{remote.size} bytes); attempt {attempt + 1}/{attempts}")
            sleep(min(60.0, 2.0 ** attempt))
        except DownloadTooLarge:
            raise
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code not in (416, 429):
                raise
            if exc.code == 416:  # our Range is past the end: restart from scratch
                part.unlink(missing_ok=True)
            log(f"download failed (HTTP {exc.code}); attempt {attempt + 1}/{attempts}")
            sleep(min(60.0, 2.0 ** attempt))
        except (OSError, urllib.error.URLError, http.client.HTTPException) as exc:  # connection drop -> resume
            log(f"download interrupted ({exc!r}); attempt {attempt + 1}/{attempts}")
            sleep(min(60.0, 2.0 ** attempt))
    else:
        raise ChecksumMismatch(f"{remote.path}: download incomplete after {attempts} attempts")
    size = part.stat().st_size
    if size != remote.size:
        part.unlink()
        raise ChecksumMismatch(f"{remote.path}: size {size} != expected {remote.size}")
    got = sha256_file(part)
    if remote.sha256 is not None and got != remote.sha256:
        part.unlink()
        raise ChecksumMismatch(f"{remote.path}: sha256 {got} != expected {remote.sha256}")
    os.replace(part, dest)
    _verified_record(dest).write_text(json.dumps({"size": size, "sha256": got, "url": remote.url,
                                                  "expected_sha256": remote.sha256}, sort_keys=True))
    return dest


# --------------------------------------------------------------------------- parquet reading


def iter_parquet_articles(paths: Iterable[Path | str], batch_size: int = 2048) -> Iterator[Article]:
    """Yield normalised ``Article`` rows from parquet files (columns id, url, title, text).

    Rows with an empty title or empty normalised text are skipped.
    """
    import pyarrow.parquet as pq

    for path in paths:
        pf = pq.ParquetFile(str(path))
        cols = [c for c in ("id", "url", "title", "text") if c in pf.schema_arrow.names]
        for batch in pf.iter_batches(batch_size=batch_size, columns=cols):
            data = batch.to_pydict()
            n = batch.num_rows
            for i in range(n):
                title = normalize_text(str(data["title"][i] or ""))
                text = normalize_text(str(data["text"][i] or ""))
                if not title or not text:
                    continue
                yield Article(
                    page_id=str(data["id"][i]) if "id" in data else "",
                    url=str(data["url"][i]) if "url" in data else "",
                    title=title,
                    text=text,
                )


# --------------------------------------------------------------------------- shards


class _ShardWriter:
    """Append documents for one split, rotating to a new shard after ``shard_bytes`` bytes."""

    def __init__(self, shard_dir: Path, split: str, shard_bytes: int):
        self.shard_dir, self.split, self.shard_bytes = shard_dir, split, shard_bytes
        self.n = -1
        self.f = None
        self.pos = 0
        self.names: list[str] = []
        self._open_next()

    def _open_next(self) -> None:
        if self.f is not None:
            self.f.close()
        self.n += 1
        name = f"{self.split}-{self.n:05d}.bin"
        self.names.append(name)
        self.f = open(self.shard_dir / name, "wb")
        self.pos = 0

    def write(self, doc: bytes) -> tuple[str, int]:
        """Write one document plus separator; return (shard name, byte offset of the document)."""
        if self.pos > 0 and self.pos + len(doc) + 1 > self.shard_bytes:
            self._open_next()
        offset = self.pos
        self.f.write(doc)
        self.f.write(DOC_SEP)
        self.pos += len(doc) + 1
        return self.names[-1], offset

    def close(self) -> None:
        if self.f is not None:
            self.f.close()
            self.f = None


def build_shards(
    articles: Iterable[Article],
    out_dir: Path | str,
    shard_bytes: int = DEFAULT_SHARD_BYTES,
    split: Sequence[int] = DEFAULT_SPLIT,
    keep: Optional[Callable[[str], bool]] = None,
) -> dict:
    """Write byte shards and ``index.jsonl`` for ``articles`` under ``out_dir``; return stats.

    Output (written to a temporary directory, then moved into place):
    ``out_dir/shards/<split>-NNNNN.bin`` and ``out_dir/index.jsonl`` with one
    JSON object per document: title, page_id, url, split, shard, offset,
    length (bytes, separator excluded). ``keep(title)`` filters articles.
    Duplicate titles keep the first occurrence.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "shards.tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    writers = {s: _ShardWriter(tmp, s, shard_bytes) for s in SPLITS}
    seen: set[str] = set()
    stats = {s: {"documents": 0, "bytes": 0} for s in SPLITS}
    duplicates = 0
    index_tmp = out_dir / "index.jsonl.tmp"
    with open(index_tmp, "w", encoding="utf-8") as idx:
        for art in articles:
            if keep is not None and not keep(art.title):
                continue
            if art.title in seen:
                duplicates += 1
                continue
            seen.add(art.title)
            s = split_of(art.title, split)
            doc = format_document(art.title, art.text).encode("utf-8")
            shard, offset = writers[s].write(doc)
            stats[s]["documents"] += 1
            stats[s]["bytes"] += len(doc)
            idx.write(json.dumps({
                "title": art.title, "page_id": art.page_id, "url": art.url, "split": s,
                "shard": shard, "offset": offset, "length": len(doc),
            }, ensure_ascii=False) + "\n")
    shard_names = []
    for w in writers.values():
        w.close()
        shard_names.extend(w.names)
    final = out_dir / "shards"
    if final.exists():
        shutil.rmtree(final)
    os.replace(tmp, final)
    os.replace(index_tmp, out_dir / "index.jsonl")
    return {
        "splits": stats,
        "documents": sum(v["documents"] for v in stats.values()),
        "duplicates_skipped": duplicates,
        "shards": sorted(shard_names),
    }


def load_index(wiki_dir: Path | str) -> list[dict]:
    """Read ``index.jsonl`` from ``wiki_dir`` as a list of dicts (file order)."""
    with open(Path(wiki_dir) / "index.jsonl", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def read_document(wiki_dir: Path | str, entry: dict) -> str:
    """Return the document text (``title\\n\\ntext``) for one index entry."""
    with open(Path(wiki_dir) / "shards" / entry["shard"], "rb") as f:
        f.seek(entry["offset"])
        return f.read(entry["length"]).decode("utf-8")


def iter_documents(
    wiki_dir: Path | str,
    split: Optional[str] = None,
    exclude_titles: Optional[set[str]] = None,
) -> Iterator[tuple[dict, str]]:
    """Yield ``(index_entry, document_text)`` in index order.

    ``split`` restricts to one split; ``exclude_titles`` skips those titles
    (used to keep adaptation-set articles out of training text).
    """
    wiki_dir = Path(wiki_dir)
    handles: dict[str, object] = {}
    try:
        for entry in load_index(wiki_dir):
            if split is not None and entry["split"] != split:
                continue
            if exclude_titles and entry["title"] in exclude_titles:
                continue
            fh = handles.get(entry["shard"])
            if fh is None:
                fh = handles[entry["shard"]] = open(wiki_dir / "shards" / entry["shard"], "rb")
            fh.seek(entry["offset"])
            yield entry, fh.read(entry["length"]).decode("utf-8")
    finally:
        for fh in handles.values():
            fh.close()


def split_shard_documents(shard_bytes: bytes) -> list[bytes]:
    """Split the raw bytes of a shard into documents on the 0x1E separator."""
    parts = shard_bytes.split(DOC_SEP)
    return parts[:-1] if parts and parts[-1] == b"" else parts


# --------------------------------------------------------------------------- step


def prepare_wiki(
    out_dir: Path | str,
    cache_dir: Path | str,
    small: bool = False,
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    shard_bytes: int = DEFAULT_SHARD_BYTES,
    parquet_paths: Optional[Sequence[Path | str]] = None,
    log: Callable[[str], None] = print,
) -> dict:
    """Run the wiki step into ``out_dir`` (usually ``<out>/wiki``) and return its manifest.

    Downloads the parquet into ``cache_dir`` unless ``parquet_paths`` is
    given. Idempotent: if ``manifest.json`` exists with the same inputs and
    settings and every listed output still hashes the same, nothing is redone.
    ``small`` keeps only the 10% ``in_small_subset`` articles.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    sources = []
    if parquet_paths is None:
        remotes = discover_parquet_files()
        total = sum(r.size or 0 for r in remotes)
        log(f"wiki: {len(remotes)} parquet file(s), {total} bytes announced")
        if total > max_download_bytes:
            raise DownloadTooLarge(f"simplewiki parquet total {total} bytes > cap {max_download_bytes} bytes")
        parquet_paths = []
        for r in remotes:
            p = download_file(r, Path(cache_dir) / "hf" / HF_CONFIG, max_bytes=max_download_bytes, log=log)
            parquet_paths.append(p)
            sources.append({"path": r.path, "url": r.url, "size": r.size, "sha256": r.sha256})
    else:
        for p in parquet_paths:
            sources.append({"path": Path(p).name, "url": None, "size": Path(p).stat().st_size, "sha256": None})
    for s, p in zip(sources, parquet_paths):
        s["local_sha256"] = sha256_file(p)

    settings = {
        "dataset": HF_DATASET, "config": HF_CONFIG, "small": small,
        "small_subset_buckets": SMALL_SUBSET_BUCKETS if small else None,
        "split_buckets": list(DEFAULT_SPLIT), "shard_bytes": shard_bytes,
        "document_format": "title LF LF text, then 0x1E", "normalisation": "NFC; CRLF->LF; strip Cc except TAB/LF",
        "inputs": [s["local_sha256"] for s in sources], "version": 1,
    }
    man_path = out_dir / "manifest.json"
    if man_path.exists():
        old = json.loads(man_path.read_text())
        if old.get("settings") == settings and _outputs_match(out_dir, old.get("files", {})):
            log("wiki: outputs up to date, skipping")
            return old

    keep = in_small_subset if small else None
    stats = build_shards(iter_parquet_articles(parquet_paths), out_dir, shard_bytes=shard_bytes, keep=keep)
    files = {"index.jsonl": sha256_file(out_dir / "index.jsonl")}
    for name in stats["shards"]:
        files[f"shards/{name}"] = sha256_file(out_dir / "shards" / name)
    manifest = {"step": "wiki", "settings": settings, "sources": sources, "stats": stats, "files": files,
                "licence": "CC BY-SA 4.0 (Wikipedia contributors)"}
    man_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
    log(f"wiki: {stats['documents']} documents -> {len(stats['shards'])} shards")
    return manifest


def _outputs_match(base: Path, files: dict) -> bool:
    """True if every ``relative path -> sha256`` in ``files`` exists under ``base`` with that hash."""
    if not files:
        return False
    for rel, digest in files.items():
        p = base / rel
        if not p.exists() or sha256_file(p) != digest:
            return False
    return True
