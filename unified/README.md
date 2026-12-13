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

**Stage 1.0** is the foundation: hypervector operations, the memory, a 2-D
physics simulator and the data preparation pipeline, with tests.
**Stage 1.1** adds the model (encoders, a predictive core of gated linear
recurrences with routed columns, fast weights and a memory reader, and the
heads), the checked reasoning loop over the memory, a backprop trainer and an
evaluation CLI. The contract between these parts is
[ucm/INTERFACES_S11.md](ucm/INTERFACES_S11.md). S1.1 numbers so far come from
CPU smoke runs only; they show that the pipeline runs end to end and are not
results.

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
    INTERFACES_S11.md   S1.1 contract: shapes, batch dict, checkpoint and run layout
    model/              S1.1 model (not a transformer, trained from scratch)
      config.py         ModelConfig and the tiny / smoke / s1 presets
      encoders.py       byte patches, physics set encoder, actions, facts
      core.py           PredictiveCore: scanned gated recurrences, column router,
                        top-down prediction, moments, plastic layer, memory reader
      heads.py          next-patch bytes, next latent, physics, value, binding
      losses.py         the S1.1 objective (byte CE, latent, vc, phys, value, bind, balance)
      model.py          UnifiedModel: forward, sessions, checkpoints, rollouts, parse codes
    reason.py           codebooks, memory from facts, parsers, checked multi-hop reasoner
    train/              S1.1 training
      data.py           byte stream, physics episode and alignment loaders, split guard
      train_bp.py       backprop trainer CLI (run directory, checkpoints, resume)
    eval/               S1.1 evaluation
      metrics.py        pure metric functions (bpb, QA, rollouts, baselines)
      run.py            evaluation CLI (bpb, qa, physics, edit, adapt, stats suites)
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
pip install pyyaml        # optional: YAML run configs (JSON always works)
```

For CUDA, install the CUDA build of torch instead of the CPU one.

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

## Train

```bash
cd unified
# CPU smoke run (about 3 steps/s on 4 CPUs with the smoke preset)
python -m ucm.train.train_bp --config smoke --data data_cache/s1 --out runs/smoke --steps 3000 --device cpu
# GPU run of the s1 preset
python -m ucm.train.train_bp --config s1 --data data_cache/s1 --out runs/s1 --device cuda --amp
```

* `--config` is a preset (`tiny`, `smoke`, `s1`) or a JSON/YAML file
  `{"preset": "smoke", "model": {...}, "train": {...}}` whose keys override
  `ModelConfig` (`ucm/model/config.py`) and `TrainConfig`
  (`ucm/train/train_bp.py`).
* Other options: `--steps N` (also the length of the cosine schedule),
  `--seed S`, `--log-every N`, `--ckpt-every N`, `--amp`.
* The run directory holds `manifest.json` (command, git sha, configs, data
  hashes, seeds, environment, status), `config.json`, `ckpt/step-*.pt`,
  `ckpt/last.pt`, `logs/train.jsonl` (loss terms and diagnostics per log
  step, plus `val_bpb` every `val_every` steps), `logs/moments.jsonl`
  (moment events per level and column) and `cache/` (physics episodes).
* The text stream reads the `train` wiki split without the adaptation
  articles. The align stream and the memory bank use `eval/facts_train.jsonl`
  only. A data directory whose manifest says `leakage_ok: false` is refused.

### Resume

```bash
python -m ucm.train.train_bp --data data_cache/s1 --out runs/smoke --resume                    # from <out>/ckpt/last.pt
python -m ucm.train.train_bp --data data_cache/s1 --out runs/smoke --resume runs/smoke/ckpt/step-0001000.pt
```

`--config` is not needed with `--resume`. The trainer keeps the newest
`keep_ckpts` (default 3) step checkpoints plus `last.pt`. Resuming from an
older step checkpoint while later ones exist in `--out` would mix two
branches, so it is refused; add `--branch NAME` to continue in
`<out>/branches/NAME` (the original run is left as it is), or use a new
`--out`.

A checkpoint stores the model, optimizer, scheduler, grad scaler, step, RNG
states, loader positions and the carried recurrent state, so a resumed CPU
run repeats the uninterrupted one exactly (tested). On resume the model and
train configs come from the checkpoint; `--steps`, `--log-every`,
`--ckpt-every` and `--amp` still apply. Ctrl-C finishes the running step,
writes a checkpoint and marks the run `interrupted`; that checkpoint is an
exact resume point (a second Ctrl-C stops at once and rolls the unfinished
step back). Any other error (for example a non-finite loss) marks the run
`crashed`, records the error in `manifest.json` and writes an emergency
checkpoint at the last completed step.

### RTX 2060 Super (fp16, no bf16)

The target GPU (Turing, 8 GB) has fp16 tensor cores but no bf16. `--amp`
turns on `torch.autocast("cuda", dtype=torch.float16)` with a
`torch.amp.GradScaler`; bf16 is refused by the config check. The parallel
scans, the losses, the fast-weight update and the memory similarities run in
float32 inside autocast. The `s1` preset sets `amp="fp16"`; on CPU `--amp`
prints a note and runs float32. If memory runs short, lower `text_batch`,
`text_seq_patches` or `phys_batch` in a config file. Seeds make CPU runs
repeatable; on CUDA the trainer sets `CUBLAS_WORKSPACE_CONFIG` and
deterministic algorithms (warn only), so small differences are still
possible.

## Evaluate

```bash
python -m ucm.eval.run --ckpt runs/smoke/ckpt/last.pt --data data_cache/s1 --out runs/smoke/eval --device cpu --max-items 200
```

Suites (`--suite`, default all): `bpb` (val bits per byte, plus a byte-unigram
baseline fitted on the train split), `qa` (1-hop, 2-hop and unknown sets, for
the template "oracle" parse and the learned parse, with the train memory and
the open-book memory), `physics` (open-loop rollouts against
constant-velocity and ballistic baselines), `edit` (edit immediacy),
`adapt` (adaptation facts, plastic-session bpb and forgetting) and `stats`
(parameters, MACs per byte, throughput, seconds per step). The CLI writes
`eval.json` and the same content as `metrics.json`, plus
`qa_predictions.jsonl` with one trace per answer, to `runs/<name>/eval/`
(`--out runs/<name>` is redirected there). `--amp` applies on CUDA. The
learned parse is gated: its thresholds are calibrated on training questions
and reported under `qa.<condition>.learned.calibration`; a question whose
parsed subject or relation is not confidently identified is answered
"unknown"; answers reached from a wrong subject never count as correct.

Downloaded and derived data must never be committed. `unified/data_cache/`,
`unified/runs/` and `*.npz` files under `unified/` are git-ignored. Licences,
attribution duties and the eval leakage policy are in
[DATA_LICENSES.md](DATA_LICENSES.md).
