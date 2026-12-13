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
**Stage 1.2** is a pre-registered comparison of four learning rules on that
same model, data and budget: (A) backpropagation, (B) predictive coding with
local updates, (C) Forward-Forward with local updates, (D) backpropagation
plus the online Hebbian plastic layer. The registration is
[experiments/s1/PREREG.md](experiments/s1/PREREG.md); the code map is in
[DESIGN_S1.md](DESIGN_S1.md#s12-the-learning-rule-study); how to run it is
[below](#s12-learning-rule-study-prereg). Only CPU dev/smoke runs exist so
far; they are labelled "dev/smoke, not study" and are not results.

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
    train/              S1.1 training, plus the S1.2 learning rules
      data.py           byte stream, physics episode and alignment loaders, split guard
      train_bp.py       backprop trainer CLI (run directory, checkpoints, resume)
      local_rules.py    S1.2 shared rule loop, HARD RULE guard, parameter owners, batch digest
      train_pc.py       S1.2 arm B: predictive coding (local updates)
      train_ff.py       S1.2 arm C: Forward-Forward (local updates per block)
      train_hybrid.py   S1.2 arms A and D: backprop wrapper; D adds the learned plastic layer
    experiments_s1.py   S1.2 comparison harness (guard, runs, eval, gates, statistics)
    eval/               S1.1 evaluation
      metrics.py        pure metric functions (bpb, QA, rollouts, baselines)
      run.py            evaluation CLI (bpb, qa, physics, edit, adapt, stats suites)
    data/               Stage 1 data pipeline
      wiki.py           Simple English Wikipedia: download, normalise, split, shard
      wikidata.py       bounded Wikidata fact set (cached, rate-limited SPARQL)
      align.py          distant supervision: sentences that mention a fact
      evalsets.py       leakage-controlled eval sets and leakage report
      prepare.py        CLI that runs every data step
  experiments/s1/
    PREREG.md           S1.2 pre-registration (FREEZE.md and results/ come later)
  scripts/
    run_s1_gpu.sh       S1.2 study on CUDA: Linux, WSL, RunPod
    run_s1_gpu.ps1      S1.2 study on CUDA: native Windows (PowerShell)
  tests/                pytest suite; fixtures/ holds small offline inputs
```

## Set up a virtual environment

Python 3.11 or newer. The CPU build of torch is enough; no GPU is needed.

```bash
cd unified
python3 -m venv .venv
. .venv/bin/activate
pip install --index-url https://download.pytorch.org/whl/cpu torch
pip install numpy pyarrow pyyaml pytest   # pyyaml: YAML run configs (JSON also works)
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

## S1.2: learning-rule study (PREREG)

The study compares four learning rules on the S1.1 model (arms A to D,
[PREREG.md](experiments/s1/PREREG.md) section 2). One command runs every
(arm, seed) pair in the registered order, evaluates each final checkpoint,
checks the gates and writes the statistics:

```bash
python -m ucm.experiments_s1 --config s1 --study --data data_cache/s1 \
    --out experiments/s1/results/study1 --arms A,B,C,D --seeds 101,102,103 --device cuda --amp
```

**HARD RULE.** The study seeds (101, 102, 103) and the `s1` config run only
with `--study`, and `--study` runs only with a committed, unmodified
`experiments/s1/FREEZE.md`, a clean git tree, the study data recorded in
FREEZE.md (`small: false`, `leakage_ok: true`) and an `--out` that is a new
subdirectory of `experiments/s1/results/` (rerunning the same command on
that directory resumes the study). Development uses the
`smoke` or `tiny` preset, dev seeds >= 900 and an output directory named
`dev-*`; everything it writes is labelled "dev/smoke, not study". The
harness and every trainer refuse anything else before writing a file.

### Dev/smoke run (CPU)

```bash
cd unified
python -m ucm.experiments_s1 --config smoke --data data_cache/dev --out runs/dev-s1_smoke \
    --arms A,B,C,D --seeds 901 --device cpu --steps 200
```

`--steps` overrides the smoke preset's 300 steps. On 4 CPUs this took 21
minutes: 11 for training the four arms, 10 for evaluation, gates and
statistics (dev/smoke, not study). Other development
options: `--arm-config FILE` (per-arm `lr` and `rule_config`, schema
below), `--eval-profile tiny|smoke|s1`, `--max-hours H` (wall-clock cap per
run), `--resamples N`, `--allow-open-gates`, `--quiet`, and `--plan-only`
(prints the budget and config hashes for FREEZE.md; trains and writes
nothing).

### Before the study (once, in this order)

1. Commit `experiments/s1/PREREG.md` (its registering commit).
2. Prepare the full data set: `python -m ucm.data.prepare --out data_cache/s1`
   (the GPU scripts do this). Its manifest must say `small: false` and
   `leakage_ok: true`.
3. Tune on the dev data with dev seed 900 (PREREG section 9: the fixed grid,
   at most 12 `smoke` runs of 3,000 steps per arm). One configuration:

   ```bash
   echo '{"arms": {"B": {"lr": 3e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05}}}}' > tune.json
   python -m ucm.experiments_s1 --config smoke --data data_cache/dev --out runs/dev-tune-B-01 \
       --arms B --seeds 900 --steps 3000 --arm-config tune.json --device cuda --amp
   ```

   Select by the final `val_bpb` in `runs/dev-tune-*/runs/<arm>-s900/logs/train.jsonl`,
   then rerun the selected configuration on seeds 901 and 902. Rule keys:
   B `inference_iters` (n_inf), `state_lr` (gamma_inf); C `theta`, `rho`.
   B's `step_control` stays `"backtrack"` (a registered fixed setting, not
   tuned). The study `lr` is `0.6 x` the selected smoke `lr`.
4. Write `experiments/s1/FREEZE.md` with the tuning table and one fenced
   block whose info string is `freeze-json`:

   ```freeze-json
   {"arms": {"A": {"lr": 6e-4}, "B": {"lr": 1.8e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05}},
             "C": {"lr": 6e-4, "rule_config": {"theta": 2.0, "rho": 0.5}}, "D": {"lr": 6e-4}},
    "data_manifest_sha256": "<sha256 of data_cache/s1/manifest.json>",
    "shared_config_sha256": "<from --plan-only>"}
   ```

   (the values above are placeholders; the harness requires both hashes, an
   explicit `lr` per arm equal to a grid value x 0.6, and `inference_iters`,
   `state_lr`, `theta` and `rho` on their grids). Get the hashes with
   `python -m ucm.experiments_s1 --config s1 --data data_cache/s1 --out plan --arms A,B,C,D --seeds 101,102,103 --plan-only --arm-config arms.json`,
   where `arms.json` holds the `"arms"` block. Commit FREEZE.md. The tree
   must then be clean (`unified/data_cache/` and `unified/runs/` are
   git-ignored; keep the venv outside the repository).

### Run the study on the RTX 2060 Super (8 GB, fp16)

The scripts create a venv outside the repository, install the CUDA build of
torch, run the tests, prepare the data if needed and start the harness with
`--amp` (fp16 autocast and a GradScaler; bf16 is never used). They are
idempotent: after any interruption (Ctrl-C, reboot, driver reset) rerun the
same command and finished (arm, seed) pairs are skipped while an
interrupted run resumes from its last checkpoint. `UCM_MODE=dev` (`-Mode
dev`) runs the `smoke` preset on the small data set with seeds 900-902 as a
GPU pipeline check (not study).

**WSL2 (recommended on Windows).** Install the current NVIDIA Windows
driver (it provides CUDA inside WSL; do not install a Linux driver in WSL)
and Ubuntu under WSL2. Clone the repository inside the Linux file system
(for example `~/Crossengin-demo`, not under `/mnt/c`, which is much slower).
Then:

```bash
sudo apt install python3.11 python3.11-venv   # or any Python 3.11+
cd ~/Crossengin-demo
UCM_PYTHON=python3.11 bash unified/scripts/run_s1_gpu.sh
```

Ubuntu 24.04 (the current WSL default) has no `python3.11` package; use its
Python 3.12 and install the venv module first:
`sudo apt install python3-venv` (or `python3.12-venv`), then run
`bash unified/scripts/run_s1_gpu.sh`. A venv left without pip by an earlier
attempt is recreated on the next run.

Optional settings: `UCM_CUDA_TAG` (wheel index tag, default `cu126`),
`UCM_TORCH_SPEC`, `UCM_VENV` (default `~/.venvs/ucm-s1`), `UCM_DATA`,
`UCM_TAG` (results tag, default `study1`), `UCM_SKIP_TESTS=1`. A relative
`UCM_VENV` or `UCM_DATA` is taken relative to the directory you run the
script from. The venv remembers the wheel index it was set up with: if the
CUDA check reports that CUDA is not available, rerun with a `UCM_CUDA_TAG`
your driver supports (`nvidia-smi` shows its highest CUDA version) and the
script reinstalls torch from that index. Run it in `tmux` or `screen`, and
keep Windows from sleeping.

**Native Windows (PowerShell).**

```powershell
powershell -ExecutionPolicy Bypass -File unified\scripts\run_s1_gpu.ps1
powershell -ExecutionPolicy Bypass -File unified\scripts\run_s1_gpu.ps1 -Mode dev   # GPU check, not study
```

Parameters: `-Python`, `-Venv`, `-CudaTag`, `-TorchSpec`, `-Data`, `-Tag`,
`-SkipTests` (same behaviour as the bash script: a relative `-Venv` or
`-Data` is relative to the current directory, and a new `-CudaTag`
reinstalls torch).

**RunPod (or another rented GPU).** All 12 study runs must use one GPU type
(PREREG section 6), so pick one type and stay on it. Use a pod with a
persistent network volume (mounted at `/workspace`) of at least 60 GB, and
keep the repository, the venv, the data and the results on it, so a stopped
pod loses nothing:

```bash
cd /workspace && git clone <repository URL> Crossengin-demo && cd Crossengin-demo
tmux new -s s1
UCM_VENV=/workspace/venvs/ucm-s1 UCM_CUDA_TAG=cu126 bash unified/scripts/run_s1_gpu.sh
```

After a pod restart, reattach the volume and rerun the same command. Copy
`unified/experiments/s1/results/<tag>/` back (without `ckpt/`) when it is
done.

### Expected time and disk

No `s1` run exists yet (HARD RULE), so these are estimates, not
measurements:

* **Training.** The registered budget is 50,000 steps per run. Let `W_A` be
  A's wall-clock on seed 101; the harness caps every run at
  `min(72 h, 3 W_A)` (a capped run is evaluated where it stopped and flagged
  `capped`). On the dev/smoke CPU run (smoke preset, seed 901, 200 steps)
  the median seconds per step were A 0.30, B 1.59, C 0.44 and D 0.54, that
  is B 5.2x, C 1.5x and D 1.8x A (dev/smoke, not study; GPU ratios will
  differ, and D's sequential plastic loop may cost relatively more there).
  With those ratios B reaches the cap (it would stop at about 57% of its
  steps), and one seed takes about `W_A (1 + 3 + 1.5 + 1.8) = 7.3 W_A`, so
  the study takes about `22 W_A` plus evaluation. For `W_A` between 8 h
  and 24 h on the RTX 2060 Super that is roughly 7 to 22 days of continuous
  running. The hard upper bound is 72 h per run, 864 h (36 days) in all.
* **Contingency K1.** If A101's median seconds per step over steps 500-1,500
  projects more than 72 h for 50,000 steps, stop it at step 1,500 and set
  the budget of all 12 runs to `floor(48 h / s_per_step / 1000) * 1000`
  steps (add `"steps"` to the freeze-json block and commit FREEZE.md), then
  restart A101 from scratch in a new results directory (`UCM_TAG=study1-k1`;
  the harness refuses to continue an `--out` whose FREEZE.md changed). Report
  it as "planned contingency invoked". The first
  hour of A101 therefore tells you the real schedule: read `elapsed_s` and
  `step` in `experiments/s1/results/<tag>/runs/A-s101/logs/train.jsonl`.
* **Evaluation.** The registered evaluation (full QA sets, 2 MB val and
  test text, 512 physics episodes, 128 adaptation steps) takes an estimated
  0.5 to 2 hours per run on the GPU.
* **Disk.** About 130 MB per `s1` checkpoint (weights plus AdamW state);
  every checkpoint is kept (every 2,500 steps), about 3 GB per run and
  35 GB for the study. The full data set needs a few GB more.

### Where results go

`unified/experiments/s1/results/<tag>/` (default tag `study1`; dev runs:
`unified/runs/dev-*/`):

```
manifest.json      git sha, FREEZE.md sha256, data and config hashes, GPU, run statuses
runs/<arm>-s<seed>/   trainer run directory (config.json, manifest.json, logs/train.jsonl,
                   ckpt/), harness.json, eval/ (eval.json, metrics.json, qa_predictions.jsonl,
                   items.tsv, adapt_steps.json, harness_eval.json)
results.tsv        one row per arm, seed and metric (P1-P12 and the secondary metrics)
items.tsv          one row per run, metric and item (numerators and denominators)
gates.tsv          gates G1-G5 and item alignment
compute.tsv        seconds per step, peak memory, analytic FLOPs per byte
stats.tsv          the 36 primary tests (Delta, per-seed Delta, CI, raw and Holm p, outcome)
secondary.tsv      descriptive comparisons (B vs C, secondary metrics)
decision.json      the decision rule of PREREG section 8.2
```

`results.tsv` is written only when every planned run is evaluated, and the
statistics only when every gate is closed (no peeking, PREREG section 7.3).
While the study runs, a `.gitignore` with `*` keeps the results directory
out of git; to commit the results afterwards, replace that line with the
patterns in the file's comment (checkpoints are never committed).
`REPORT.md` (results, hypothesis scoring, deviations, dev disclosure) is
written by hand from these files; DESIGN_S1.md lists the points of the
code that read the registered text in a particular way and belong in its
"Deviations" table.
