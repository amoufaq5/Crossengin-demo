"""Stage 1 data pipeline (general knowledge) for the unified cognitive model.

Submodules (import them explicitly; this file imports nothing heavy):

* ``ucm.data.wiki``     -- Simple English Wikipedia: download (resume-safe,
  sha256-checked), text normalisation, deterministic train/val/test split by
  sha256(title), raw UTF-8 byte shards with a 0x1E document separator, index.
* ``ucm.data.wikidata`` -- bounded Wikidata fact set over items that have a
  simplewiki article: rate-limited, cached SPARQL client, ``facts.tsv``.
* ``ucm.data.align``    -- distant supervision: sentences in the subject's
  article that mention both the subject and the object of a fact.
* ``ucm.data.evalsets`` -- leakage-controlled eval sets (1-hop, 2-hop,
  unanswerable, edit pairs, adaptation) and ``leakage_report()``.
* ``ucm.data.prepare``  -- CLI running every step:
  ``python -m ucm.data.prepare --out <dir> [--small]``.

Licences of the downloaded data are listed in ``unified/DATA_LICENSES.md``.
Downloaded and derived data never goes into git.
"""

__all__ = ["wiki", "wikidata", "align", "evalsets", "prepare"]
