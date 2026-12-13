# ucm: unified cognitive model (Stage 1)

`ucm` is a research prototype of CrossEngin's Option 1, the "unified network":
one network that is not a transformer, trained from scratch, built from

* a shared hypervector (HDC/VSA) code,
* an editable associative memory that keeps CrossEngin's evidence model
  (Beta alpha/beta beliefs, source tiers, evidence grades, promotion states,
  licences, retraction cascade),
* a predictive core (a world model),
* a checked reasoning loop.

It lives in `unified/` and does not change the NOVA code in the rest of the
repository. See [DESIGN_S1.md](DESIGN_S1.md) for which parts exist now and
which come later.

**Stage 1.0 is the foundation only**: hypervector operations, the memory, a
2-D physics simulator and the data preparation pipeline, with tests. The model
itself comes in later PRs (S1.1 to S1.3).

## Layout

```
unified/
  pyproject.toml        package metadata (name: ucm), pytest settings
  README.md             this file
  DESIGN_S1.md          Stage 1 plan: components and what each stage adds
  DATA_LICENSES.md      licences of the downloaded data and how it is handled
  ucm/
    hv.py               hypervector algebra: bind, bundle, permute, similarity,
                        cleanup, codebooks, bit packing, fact codes
    memory.py           AssociativeMemory: key/value codes plus belief and
                        provenance metadata (sqlite + numpy memmap storage)
    sim/physics2d.py    deterministic 2-D ball simulator and dataset generator
    data/               Stage 1 data pipeline
      wiki.py           Simple English Wikipedia: download, normalise, split, shard
      wikidata.py       bounded Wikidata fact set (cached, rate-limited SPARQL)
      align.py          distant supervision: sentences that mention a fact
      evalsets.py       leakage-controlled eval sets and leakage report
      prepare.py        CLI that runs every data step
  tests/                pytest suite; fixtures/ holds small offline inputs
```

## Set up a virtual environment

Python 3.11 or newer. The CPU build of torch is enough; no GPU is needed.

```bash
cd unified
python3 -m venv .venv
. .venv/bin/activate
pip install --index-url https://download.pytorch.org/whl/cpu torch
pip install numpy pyarrow pytest
```

Optionally install the package itself in editable mode (`pip install -e .`).
The tests do not need this: `pyproject.toml` puts `unified/` on the pytest
path.

## Run the tests

```bash
cd unified
python -m pytest -q tests
```

The tests make no network calls. HTTP is replaced by fakes, and the inputs
come from `tests/fixtures/`. The same command runs in CI
(`.github/workflows/unified.yml`).

## Prepare data

```bash
cd unified
python -m ucm.data.prepare --out data_cache/s1 --small   # smoke run: ~10% of articles, ~5k facts
python -m ucm.data.prepare --out data_cache/s1           # full Stage 1 set
```

Other options:

* `--cache-dir <dir>` sets where downloads and SPARQL responses are cached
  (default `<out>/cache`).
* `--max-download-mb 600` caps the parquet download, in MiB.
* `--target-facts N` sets how many Wikidata facts to collect.
* `--offline` uses cached SPARQL responses only.

The command downloads one Simple English Wikipedia parquet file from Hugging
Face and queries the Wikidata SPARQL endpoint (at most one request per second).
Re-runs use the cache and write byte-identical files. Each step writes a
`manifest.json`, and `<out>/manifest.json` lists the sha256 of every output.

Downloaded and derived data must never be committed. `unified/data_cache/`,
`unified/runs/` and `*.npz` files under `unified/` are git-ignored. Licences,
attribution duties and the eval leakage policy are in
[DATA_LICENSES.md](DATA_LICENSES.md).
