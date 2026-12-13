# Data licences and data handling (Stage 1, `ucm.data`)

The Stage 1 pipeline (`python -m ucm.data.prepare --out <dir> [--small]`)
downloads and derives data at run time. **No downloaded or derived data is
committed to git**: everything lives under the `--out` directory (and its
`cache/`), which must stay outside the repository or be git-ignored. The code
itself is covered by the repository licence; the data is not.

## Sources

| Source | What we use | Licence | Obligations |
|---|---|---|---|
| Simple English Wikipedia, dump 2023-11-01, via Hugging Face dataset [`wikimedia/wikipedia`](https://huggingface.co/datasets/wikimedia/wikipedia), config `20231101.simple` | article title + text (one parquet file, ~157 MB) | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) (text also GFDL) | **Attribution**: credit "Wikipedia contributors" and link the source; **ShareAlike**: anything that redistributes the text or adapted text (shards, alignment sentences, eval questions quoting sentences) must be released under CC BY-SA 4.0 too; indicate changes (we normalise to NFC, strip control characters, prepend the title). |
| Wikidata Query Service (`https://query.wikidata.org/sparql`) | truthy statements for P31, P279, P17, P36, P47, P30, P19, P27, P106, P50, P1086, P37, P38 and English labels of items that have a simplewiki article | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) | None legally; we still record the endpoint and queries (cached raw JSON) for provenance. |

Derived files and their licence status:

* `wiki/shards/*.bin`, `wiki/index.jsonl` -- adapted Wikipedia text: CC BY-SA 4.0.
* `align/alignments.jsonl` -- contains Wikipedia sentences: CC BY-SA 4.0.
* `wikidata/facts.tsv`, `wikidata/entities.tsv` -- Wikidata (CC0); the
  `simplewiki_title` column is a title, not text.
* `eval/*.jsonl` -- built from Wikidata facts and labels with our own
  question templates: CC0 content; safe to share. They do not quote article
  sentences.
* Model weights trained on the shards are an open question for ShareAlike;
  treat checkpoints as derived from CC BY-SA text until decided otherwise.

## Access etiquette

* Hugging Face: one file download, resume-safe (HTTP Range), verified against
  the git-LFS sha256 published by the Hub tree API; capped at 600 MiB by
  default (`--max-download-mb`). If only the `/parquet` fallback listing is
  available, the size (and, when sent, the sha256) come from an HTTP HEAD;
  with no size the download is refused, and a cached file is reused only if
  it matches the record of an earlier verified download. HTTP 4xx other
  than 416/429 stops the download at once.
* Wikidata: generic User-Agent `ucm-prototype/0.1 (research; contact via
  repository)` (no personal details), at most one request per second,
  exponential backoff on HTTP 429 / 5xx, connection errors and truncated
  HTTP 200 bodies. `Retry-After` is honoured in full; if it asks for more
  than 300 s (`wikidata.MAX_RETRY_AFTER`) the run stops with
  `RetryAfterTooLong` instead of retrying early (re-run later). Every valid
  raw response is cached under `cache/sparql/` keyed by sha256(query), so
  re-runs make no requests.

## Leakage policy (eval sets)

Facts are split by sha256(subject QID): train 85%, heldout 10%, adaptation 5%
(`ucm.data.evalsets.ROLE_BUCKETS`). The wiki text is split independently by
sha256(title) into train/val/test 98/1/1.

* **Heldout subjects' articles are NOT removed from the training shards.**
  Removing them would drop ~10% of general text and bias the corpus toward
  non-heldout topics. Instead the overlap is explicit and measured:
  `eval/marked_articles.tsv` lists every heldout/adaptation subject article,
  and `leakage_report()` (written to `eval/leakage.json`) counts e.g.
  `heldout_facts_stated_in_train_text` (heldout facts whose answer sentence
  appears in a train-split article, by distant supervision). Read 1-hop
  results as "recall from text, without memory" with that rate in mind.
* **Heldout facts never enter memory**: 1-hop questions come only from
  heldout facts; the report checks no question's (subject, property) is in
  the train or adaptation fact files. The symmetric property P47 (shares
  border with) would leak through its inverse: a train fact
  `Russia P47 Japan` answers the heldout question about Japan. Such facts
  (train or adaptation subject, heldout object; or train subject,
  adaptation object) go to `facts_withheld.jsonl` instead of a loadable
  part, and the hard check `onehop_answer_stored_as_inverse` (and
  `adaptation_answer_stored_as_inverse`) verifies it.
* **Adaptation subjects** are withheld from memory *and* from training text:
  a training loader must pass `eval/adaptation_exclude_titles.txt` to
  `ucm.data.wiki.iter_documents(..., exclude_titles=...)`; the report checks
  the list covers every adaptation subject article. Alignments of
  adaptation subjects carry `split = "excluded"` (plus `role` and the
  original `wiki_split`), and the hard check
  `alignment_train_split_adaptation_subject` verifies that no `split ==
  "train"` alignment has an adaptation subject. (Other articles may still
  mention an adaptation fact in passing; this is not measured.)
* **2-hop** questions are kept only when no stored fact links the subject to
  any answer, so the answer must be composed. **Unknown** questions use a
  subject whose fact set was fetched in full and a property it has no fact
  for and whose answer cannot be composed from the fact set either (no
  chain `s p1 x, x p c` of the 2-hop compositions, e.g. a city's continent
  through its country; hard check `unknown_absent_derivable`), or a
  fabricated name matching no label/title.

`leakage_report()["ok"]` is true only when all hard checks are zero.
