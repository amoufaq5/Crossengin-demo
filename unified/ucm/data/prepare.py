"""CLI: run the whole Stage 1 data pipeline.

Usage::

    python -m ucm.data.prepare --out <dir> [--small] [--cache-dir <dir>]
                               [--max-download-mb 600] [--target-facts 5000] [--offline]

Steps (each writes its own ``manifest.json``):

1. ``wiki``     -> ``<out>/wiki``      (download + shards + index)
2. ``wikidata`` -> ``<out>/wikidata``  (facts.tsv, entities.tsv)
3. ``align``    -> ``<out>/align``     (alignments.jsonl)
4. ``evalsets`` -> ``<out>/eval``      (JSONL sets, leakage.json)
5. top-level ``<out>/manifest.json`` with the sha256 of every output file
   (everything under ``<out>`` except ``cache/`` and the manifest itself).

Idempotent: the parquet download and every SPARQL response are cached under
``<cache-dir>`` (default ``<out>/cache``); the wiki shards are skipped when
their manifest matches; later steps are deterministic functions of the
cached inputs, so a re-run rewrites byte-identical files.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import urllib.error
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import align, evalsets, wiki, wikidata


def file_hashes(root: Path, skip_dirs: Sequence[str] = ("cache",), skip_files: Sequence[str] = ("manifest.json",)) -> dict:
    """sha256 of every file under ``root`` (relative POSIX path -> hex), skipping cache dirs and the top manifest."""
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if rel.parts[0] in skip_dirs or (len(rel.parts) == 1 and rel.name in skip_files):
            continue
        out[rel.as_posix()] = wiki.sha256_file(p)
    return out


def run(
    out: Path | str,
    small: bool = False,
    cache_dir: Optional[Path | str] = None,
    max_download_mb: int = 600,
    target_facts: int = wikidata.SMALL_TARGET_FACTS,
    offline: bool = False,
    parquet_paths: Optional[Sequence[Path | str]] = None,
    sparql_transport: Optional[Callable] = None,
    log: Callable[[str], None] = print,
) -> dict:
    """Run all steps into ``out`` and return the top-level manifest.

    ``parquet_paths`` / ``sparql_transport`` let tests run fully offline.
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    cache = Path(cache_dir) if cache_dir else out / "cache"

    wiki_man = wiki.prepare_wiki(out / "wiki", cache, small=small,
                                 max_download_bytes=max_download_mb * 1024 * 1024,
                                 parquet_paths=parquet_paths, log=log)

    titles = sorted((e["title"] for e in wiki.load_index(out / "wiki")), key=wiki.title_order_key)
    kwargs = {"transport": sparql_transport} if sparql_transport is not None else {}
    client = wikidata.SparqlClient(cache / "sparql", offline=offline, log=log, **kwargs)
    wd_man = wikidata.prepare_wikidata(out / "wikidata", client, titles, small=small,
                                       target_facts=target_facts, log=log)

    facts = wikidata.read_facts_tsv(out / "wikidata" / "facts.tsv")
    entities = wikidata.read_entities_tsv(out / "wikidata" / "entities.tsv")
    al_man = align.prepare_align(out / "align", out / "wiki", facts, entities, log=log)
    ev_man = evalsets.build_evalsets(facts, entities, out / "eval", log=log)
    leak = evalsets.leakage_report(out)
    log(f"leakage: ok={leak['ok']} marked={leak['marked']}")

    manifest = {
        "pipeline": "ucm.data.prepare",
        "small": small,
        "steps": {
            "wiki": {"stats": wiki_man["stats"], "sources": wiki_man["sources"]},
            "wikidata": wd_man["counts"],
            "align": al_man["stats"],
            "evalsets": ev_man["counts"],
            "leakage_ok": leak["ok"],
        },
        "files": file_hashes(out),
        "licences": {"simplewiki": "CC BY-SA 4.0", "wikidata": "CC0 1.0"},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    log(f"prepare: wrote {len(manifest['files'])} files under {out}")
    return manifest


NETWORK_HINT = ("Wikidata or the Wikipedia download did not answer for several minutes (the internet is down "
                "or the service is busy). Everything received so far is saved; rerun the same setup command "
                "later and it continues where it stopped.")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse CLI arguments and run the pipeline; returns the process exit code."""
    ap = argparse.ArgumentParser(prog="python -m ucm.data.prepare", description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--small", action="store_true", help="smoke run: 10%% of articles, ~5k facts")
    ap.add_argument("--cache-dir", default=None, help="download/SPARQL cache (default <out>/cache)")
    ap.add_argument("--max-download-mb", type=int, default=600, help="cap on the parquet download, MiB")
    ap.add_argument("--target-facts", type=int, default=wikidata.SMALL_TARGET_FACTS,
                    help="fact target in --small mode")
    ap.add_argument("--offline", action="store_true", help="use cached SPARQL responses only")
    args = ap.parse_args(argv)
    try:
        run(args.out, small=args.small, cache_dir=args.cache_dir, max_download_mb=args.max_download_mb,
            target_facts=args.target_facts, offline=args.offline)
    except wiki.DownloadTooLarge as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 2
    except (wikidata.SparqlError, urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        # SparqlError covers RetryAfterTooLong; URLError and OSError (timeouts, resets) the Wikipedia download
        print(f"stopped: {NETWORK_HINT}\n  (last error: {str(exc)[:300]})", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
