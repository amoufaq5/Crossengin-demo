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
    experiments_s1.py   S1.2 comparison harness (guard, runs, eval, gates, statistics,
                        budget pause rule; --timing-probe)
    probe.py            timing probe of PREREG Amendment 1 (seconds per step, peak memory only)
    budget.py           budget plan (GPU choice, steps per run) and spend ledger (Amendment 1)
    tune.py             tuning queue: registered grids, fixed reduced grid, selection (dev/smoke)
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
    PREREG.md           S1.2 pre-registration, with Amendments 1 to 6 (FREEZE.md and results/ come later)
    RUNPOD.md           step-by-step guide: the study on RunPod within 60 USD
    LOCAL_WSL.md        step-by-step guide: the study on the owner's RTX 2060 Super (Windows 11 + WSL2)
  scripts/
    run_s1_gpu.sh       S1.2 study on CUDA: Linux, WSL (UCM_MODE=setup: environment and data only)
    runpod_s1.sh        RunPod phases: setup, probe, push-probe, plan, tune, push-tune, study, push-results, status
    local_s1.sh         the same phases on the owner's own GPU (runpod_s1.sh in local mode; PREREG Amendment 2),
                        plus bench-read (exact vs fp16 pre-search memory reads; dev benchmark, not study)
    bench_memory_read.py  memory-read benchmark and mismatch measurement (PREREG Amendment 4; dev, not study)
    pc_candidate_drift.py arm B's memory-candidate drift and gradient comparison (PREREG Amendment 5; dev, not study)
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
   then rerun the selected configuration on seeds 901 and 902. `python -m
   ucm.tune run --data data_cache/dev --root runs/tune --device cuda --amp
   [--reduced]` runs the whole queue this way (training only, resumable),
   applies the selection rule and writes `tune_summary.json`,
   `tune_table.tsv` and the frozen `arms` block (dev/smoke, not study). Rule keys:
   B `inference_iters` (n_inf), `state_lr` (gamma_inf); C `theta`, `rho`.
   B's `step_control` stays `"backtrack"` (a registered fixed setting, not
   tuned). The study `lr` is `0.6 x` the selected smoke `lr`.
4. Write `experiments/s1/FREEZE.md` with the tuning table and one fenced
   block whose info string is `freeze-json`:

   ```freeze-json
   {"arms": {"A": {"lr": 6e-4}, "B": {"lr": 1.8e-4, "rule_config": {"inference_iters": 8, "state_lr": 0.05}},
             "C": {"lr": 6e-4, "rule_config": {"theta": 2.0, "rho": 0.5}}, "D": {"lr": 6e-4}},
    "data_manifest_sha256": "<sha256 of data_cache/s1/manifest.json>",
    "shared_config_sha256": "<from --plan-only>",
    "steps": 20000, "gpu": "<GPU name from the timing probe>", "usd_per_hour": "<price entered from the deploy page>",
    "projection": {"s_per_step": {"A": 0.0, "B": 0.0, "C": 0.0, "D": 0.0}, "...": "from ucm.budget plan"}}
   ```

   (the values above are placeholders; the harness requires both hashes, an
   explicit `lr` per arm equal to a grid value x 0.6, and `inference_iters`,
   `state_lr`, `theta` and `rho` on their grids, and, since PREREG
   Amendment 1, `steps` (a multiple of 1,000 from 10,000 to 50,000), `gpu`,
   `usd_per_hour` and `projection`, all four written by `python -m
   ucm.budget plan`; on RunPod the `tune` phase drafts the whole block). Get the hashes with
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

**RunPod (the 60 USD plan of PREREG Amendment 1).** Follow
[experiments/s1/RUNPOD.md](experiments/s1/RUNPOD.md), a beginner's step by
step guide. One script, `scripts/runpod_s1.sh`, runs the phases `setup`,
`probe`, `plan`, `tune`, `push-tune`, `study`, `push-results` and
`status` (plus `push-probe`) on a pod whose persistent disk is mounted at
`/workspace`: either a Community Cloud pod's volume disk (kept while the pod
is stopped) or a Secure Cloud network volume. Everything (the repository,
one venv with the cu128 PyTorch build for every GPU, the data, the tuning
runs, the results and the spend ledger) lives there, and every phase
resumes where it stopped. The repository is cloned without a credential;
`GITHUB_TOKEN` is used only to push (probes, tuning summary, and the small
study results after every finished run). Prices are never built in: the
operator enters the price the deploy page shows. `--dry-run` prints the
commands without running them. All 12 study runs use one GPU type (PREREG
section 6), chosen by measurement (Amendment 1).

**Local RTX 2060 Super under WSL2 (PREREG Amendment 2).** Follow
[experiments/s1/LOCAL_WSL.md](experiments/s1/LOCAL_WSL.md). `scripts/local_s1.sh`
runs the same phases on the owner's own GPU (workspace `~/ucm-s1`, the price
is the electricity cost per hour, setup checks that the PyTorch build runs on
`sm_75`). An arm that does not fit in 8 GB trains with 2, 4 or 8
micro-batches (contingency K2, `ucm/train/micro.py`: the same batch and
update; the probe finds the count, FREEZE.md records it as `"micro_batches"`).

**No time or budget limit on the local path; fp16 pre-search (PREREG
Amendment 4).** With FREEZE.md's `"local_limits": "none"` (valid only with
the local RTX 2060 Super) the study harness applies no wall-clock cap, no
contingency K1 and no budget pause: every run trains its 20,000 steps
however long it takes, the ledger still records the electricity, and
`ucm.budget plan --local` prints the projected hours of every run and of
the whole study instead of the 72 h / K1 lines. The RunPod path is
unchanged. On CUDA the memory reader (`MemoryReader`, every arm, training
and evaluation) first scores every key with an fp16 tensor-core GEMM with
fp32 accumulation and keeps the top M = 64 candidates per query
(`memory_presearch` "fp16", `memory_presearch_m` 64 in the `s1` and `smoke`
presets), then rescores those exactly in float32 and keeps the top 8. Both
stages break exactly equal scores toward the lower entry id (the fp16 stage
keeps the top M in the order score, then row, in every block and merge), so
among entries with equal keys a read prefers the lower ids even when such a
group is larger than M or spans blocks, provided equal keys get bit-equal
fp16 scores (`bench-read` checks this on the GPU with planted groups of 100
and 300). The pre-search settings are one pair: "off" with M 0 or "fp16"
with M > 0; any other pair is refused. probe.json and every run manifest
record the read mode (and the fp16 GEMM mode), and `plan --local` refuses a
probe made before Amendment 4. CPU keeps the exact float32 scoring
bit for bit. Measured on the development CPU with the fp16 product emulated
(dev/smoke, not study): no selection differed beyond exact ties at M >= 16
on the real small-data bank and on synthetic banks of 50,000 and 200,000
entries; the real bank's many equal keys make the tie order differ in about
a quarter of its queries (PREREG A4.2). `local_s1.sh bench-read` measures
speed and mismatch on the GPU at the study size.

**Arm B reuses its memory candidates within a training step (PREREG
Amendment 5).** B's energy reads the memory at every evaluation (each
inference iteration, each backtracking check, the weight-gradient energy),
which made B the slow arm (owner's probe with Amendment 4: 31.4488 to 53.7082
s/step at 4 and 8 iterations against A's 4.3514). Now, per training step and stream,
`train_pc.chained_nodes` computes once, from the float32 forward-value
query at the memory level, the top M = 64 bank rows per query position
(`MemoryReader.candidates`: the Amendment 4 fp16 pre-search on CUDA, the
exact float32 top 64 on CPU or with the pre-search off; ties to the lower
entry id), and every later read of that step scores only those 64 exactly
in float32 and keeps the top 8 with the same tie rule
(`MemoryReader.forward(..., candidates=...)`); weights, r, ids, top_sim
and gradients are computed as before, and no gradient flows through the
selection. Only B's training-time inference changes: B's evaluation (the
plain forward pass), A, C and D, and the forward pass that gives B's held
state keep the full search. A read differs from a full search only when its
true top 8 leave the cached 64 (drift). On log steps a monitor checks every
candidate read of every memory stream against a full search (no gradient,
no RNG, no state change: it never changes training) and writes the counts
to `logs/train.jsonl` (`pc.memory_candidates`) and the manifest
(`memory_candidates`); `scripts/pc_candidate_drift.py` measures drift and
the gradient difference against the full-search step on dev runs
(dev/smoke, not study; numbers in PREREG A5).

**Arm D recomputes its plastic loop during backward (PREREG Amendment 6).**
With the gradient through F (arm D), `PlasticLayer.forward` used to keep
every fast-weight matrix F_t `[B, M, C, C]` of every step and level for
backward, which made D the memory-heavy, slow arm (owner's probe with
Amendment 5: peak 14868 MB at 1 micro-batch and 101.95 s/step; 41.21 s/step
at 2 micro-batches, still above the 90% headroom). Now, in a training step,
the loop runs in segments of `model.config.PLASTIC_CHECKPOINT_SEGMENT` = 16
steps under `torch.utils.checkpoint` (non-reentrant): backward keeps each
segment's starting F and recomputes the segment with the same ops in the
same order, so the loss and every gradient (eta and lambda included) are
bit-identical on CPU (`tests/test_plastic_checkpoint.py`). Evaluation,
step/session mode and arms A, B and C are untouched. The segment length is
an implementation setting (no config field, no config hash), recorded as
`"plastic_checkpoint"` in the manifests and in probe.json. Only D is timed
again: `bash local_s1.sh probe --arms D` merges D's new timings into the
existing probe.json, and `plan --local` refuses a probe whose D predates the
amendment. Dev measurement on CPU (dev/smoke, not study): one plastic level
at the s1 shape with batch 2 keeps 105.5 MB for backward with the full loop
against 4.4 MB with segments (PREREG A6.3).

**Memory bank storage and host RAM (PREREG Amendment 3).** The study's
memory bank codes are exactly +1/-1, so `MemoryBank` stores them as int8 and
the reader rebuilds each scoring chunk and the selected rows as
`code.float() / norm`, bit for bit the float32 unit rows of before (reads,
losses and gradients `torch.equal`; `tests/test_compact_bank.py`). The study
bank (about 944,000 entries x 1024) takes about 1.9 GB on the GPU instead of
about 15.5 GB. On the host, bipolar fact memories keep only their packed bit
rows (no float32 code cache; in-RAM memories keep entry metadata in their
dict only), codebooks cache packed bits, reasoners share one packed entity
matrix, reads and clean-ups of +1/-1 queries are scored in exact blocks
(other queries normalise one float32 copy in place), eval fact files are
streamed, the align stream takes its codes from the codebook's packed bits
(no float32 cache of drawn codes) and `MemoryBank.from_memory` fills one
preallocated int8 tensor: same values everywhere. Host RAM measured on the
development CPU at 400,000 bank entries or fewer and extrapolated linearly to
the study's 944,173 (dev/smoke, not study; CUDA runtime and model not
included): training (bank build, then 24,000 align batches) 1.89 GiB peak at
398,706 entries, about 4.5 GiB at the study size; evaluation 3.30 GiB at
400,000 entries, about 7.8 GiB at the study size, its maximum in the
adaptation protocol (the open-book steps: 3.05 GiB, about 7.2 GiB); the code
before used 1.88 GiB against 0.49 GiB in the same evaluation at 30,000
entries. Real-valued (`hv_kind="real"`) banks and memories keep float32. In
local mode, setup and probe warn when Linux has less than 95% of 10 GiB of
RAM (7.8 GiB plus 1.5 GiB for the CUDA runtime and the model, rounded up;
LOCAL_WSL.md section 1.6, `.wslconfig`).

**Internet drops** (both paths): training and evaluation never use the network.
`setup` and the push phases retry a clone, fetch or push after a growing wait
(`UCM_NET_WAITS`, default 15 to 240 s, about 8 minutes) and abort a stalled
transfer after a minute. Rerunning them continues where they stopped. A push
that does not go through loses nothing, and `status` shows it until the next
push succeeds (LOCAL_WSL.md section 14).

### Expected time and disk

No `s1` run exists yet (HARD RULE), so these are estimates, not
measurements. PREREG Amendment 1 (registered before any study run) sets a
total budget of 60 USD on one rented GPU type and **20,000 steps per run**
(the warm-up stays 1,000 steps; the cosine decay then runs over the
remaining steps to the same final learning rate).

* **Timing probe.** Before tuning, `python -m ucm.experiments_s1
  --timing-probe --config s1 --data data_cache/dev --probe-study-data
  data_cache/s1 --out runs/dev-probe-<gpu> --seeds 900 --device cuda --amp`
  (`ucm/probe.py`) times exactly 150 real training steps of every arm (B at
  each `n_inf` of its grid) on the GPU, discards the first 30 and writes only
  the median seconds per step and the peak memory to `probe.json` (labelled
  "timing probe, not study"; no loss, no evaluation). Batches come from the
  dev data; the memory bank is padded with random entries to the study bank
  size, taken from the training-fact count in the study data's manifest
  (else 100,000). It refuses `--study`, study seeds, seeds below 900, an
  `--out` not named `dev-probe-*`, data that are not `small: true`, and any
  other step count for `s1`.
* **Budget rule.** `python -m ucm.budget plan --probe <probe.json> ...
  --price "NAME=USD_PER_HOUR" ...` projects `spent + 1.15 x (tuning + price
  x (training + evaluation))` with training = sum over arms of 3 seeds x
  steps x (seconds per step + validation overhead) and a fixed evaluation
  allowance of 1 GPU-hour per run. At 20,000 steps within 60 USD it keeps
  20,000; otherwise every arm gets `floor(fit / 1000) * 1000` steps (at
  least 10,000); below that the study does not start. Among the probed GPU
  types it picks the lowest projected total (not the lowest hourly price).
  If the tuning grid projects over 8 USD, B and C use the fixed 6-configuration
  half grid of Amendment 1 (`python -m ucm.tune queue --reduced`).
* **Pause rule.** In the study the harness recomputes the projection before
  every run from the spend ledger (`--ledger`) and the measured speed and
  evaluation time so far, and stops at that run boundary (exit code 3) when
  it exceeds the budget. It continues only with a raised `--budget-usd` or
  `--accept-overrun` (owner decisions). Nothing is dropped.
* **Training time.** `steps x seconds per step` per run, from the probe;
  the wall-clock cap stays `min(72 h, 3 W_A)` per run (`W_A`: A's
  wall-clock on seed 101). On the dev/smoke CPU run (smoke preset, seed
  901, 200 steps) the median seconds per step were A 0.30, B 1.59, C 0.44
  and D 0.54 (dev/smoke, not study; GPU ratios will differ). At a price of
  `r` USD per pod-hour (entered by the operator), 60 USD buy `60 / r`
  pod-hours for all phases together and `60 / (1.15 r)` after the reserve
  (at a hypothetical 0.50 USD/h: 120 and about 104); `ucm.budget plan`
  prints both for the entered price, and A101's projected training time.
* **Contingency K1** (Amendment 1, A1.7), applied by the harness itself. At
  step 1,500 of A101 it takes the median seconds per step over steps
  500-1,500 from the train log; if they project more than 72 h for the
  FREEZE steps (new steps `floor(48 h / s / 1000) * 1000`), or the budget
  projection with A's measured speed exceeds the budget (new steps by the
  budget rule), it stops A101 with a checkpoint, records the decision and
  the step count (at least 10,000, else the owner decides) in the manifest
  and exits with code 4. The owner then sets `"steps"` in the freeze-json
  block, commits FREEZE.md, and A101 restarts from scratch in a new results
  directory. Report it as "planned contingency invoked".
* **Evaluation.** The registered evaluation (full QA sets, 2 MB val and
  test text, 512 physics episodes, 144 adaptation steps) is budgeted at
  1 GPU-hour per run until measured times replace the allowance.
* **Disk.** About 130 MB per `s1` checkpoint (weights plus AdamW state);
  every study checkpoint is kept (every 2,500 steps), 8 per run at 20,000
  steps plus the last one, about 1.2 GB per run and 14 GB for the study.
  Tuning runs keep only their last checkpoint (about 20 MB each). With the
  CUDA environment (about 8 GB) and the data, the whole RunPod plan needs
  about 32 GB (estimate in RUNPOD.md section 2); setup refuses less than
  40 GB, and a 50 GB disk is recommended.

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
