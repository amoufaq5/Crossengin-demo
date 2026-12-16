# Running the S1 study on RunPod (step by step)

This guide runs the whole registered study ([PREREG.md](PREREG.md), with
**Amendment 1** at its end) on one rented GPU type for a total of at most
**60 USD**: setup, timing probes, tuning, the 12 study runs (arms A, B, C and
D on seeds 101, 102 and 103) and their evaluations. Nothing is dropped to
save money: if the money does not fit, the number of training steps of
every run goes down equally (never below 10,000), and if even that does not
fit, the study does not start.

Everything is done by one script, `unified/scripts/runpod_s1.sh`, with one
phase per step. Each phase can be rerun after any interruption: it continues
where it stopped. `bash $S1 --help` lists the phases.

> **Prices.** This guide quotes no price as a fact. RunPod's prices change
> and differ between Community Cloud and Secure Cloud. Wherever the script
> needs a price, you type the number the RunPod deploy page shows you for
> that pod, and every plan is computed from it.

## 0. What you need

- A RunPod account with credit: the 60 USD budget plus a few USD of margin
  (see section 1).
- A GitHub account with write access to `amoufaq5/Crossengin-demo` (only to
  push results; reading the repository needs no account, it is public).
- About two weeks of calendar time in which a pod can run (you can stop
  between phases; see section 9).

## 1. RunPod account and credit

1. Sign up at runpod.io.
2. Billing: add **60 USD** of credit plus a few USD of margin (for example
   65 USD in all), and turn off automatic top-up. The margin matters: when
   the balance reaches 0 USD, RunPod stops your pods, and the last push of
   the results must still happen. The budget rule itself counts only 60 USD.

## 2. Where the files live, and how big the disk must be

Everything (the repository, the Python environment, the data, the tuning
runs, the results and the spend ledger) lives under `/workspace/s1`. Choose
one of two kinds of persistent disk for `/workspace`:

- **(a) Community Cloud pod with a volume disk (recommended: usually the
  lower price).** When you deploy the pod you give it a *volume disk*
  mounted at `/workspace`. It survives **stopping** and restarting *that
  same pod*, but it is deleted when the pod is **terminated**, and it lives
  on that pod's host: if the host goes away, the disk can be lost. That is
  why the study pushes its small results (no checkpoints) to GitHub after
  every finished run (section 10). Each pod has its own disk, so the two
  GPU types are probed on two pods that exchange their probe through GitHub
  (section 7).
- **(b) Secure Cloud pod with a network volume.** A network volume is a
  disk that lives independently of any pod (Storage, **New Network
  Volume**, in a data center that offers both GPU types). Network volumes
  are available for Secure Cloud pods only, which are usually more
  expensive per hour. Pods can be terminated at any time and a new pod
  attached to the same volume sees everything.

**Disk size: 50 GB.** The setup phase refuses to start when `/workspace`
cannot hold 40 GB (free space plus what is already there). The estimate:

| Item | Estimate |
|---|---|
| Python environment (`venv-cu128`: PyTorch with its CUDA libraries, numpy, pyarrow, pytest) | 8 GB |
| Repository checkout | 0.5 GB |
| Full study data and its download cache | 4 GB |
| Dev data (tuning, probe) | 0.3 GB |
| Timing probes (caches) | 0.5 GB |
| Tuning: 40 smoke runs, each keeping only its last checkpoint (about 20 MB) plus logs and caches; up to 31 checkpoints of the run in progress | 2 GB |
| Study: 12 runs x 9 checkpoints (8 every 2,500 steps + the last) x about 130 MB, plus logs, evaluation files and caches | 16 GB |
| **Total** | **about 32 GB** |

The check asks for 40 GB (the estimate plus a margin); a 50 GB disk leaves
room on top. Storage is billed while the disk exists (also while a pod is
stopped); the deploy page shows its price. Add an estimate of it to the
ledger (section 6).

## 3. GitHub token (fine-grained, one repository; used only to push)

The pod pushes probes, the tuning summary and the results to their own
branches. It needs a token that can do exactly that and nothing else.

1. GitHub, your picture, **Settings**, **Developer settings**, **Personal
   access tokens**, **Fine-grained tokens**, **Generate new token**.
2. Name `s1-runpod`; expiration 60 days; resource owner `amoufaq5`.
3. Repository access: **Only select repositories**, then
   `amoufaq5/Crossengin-demo`.
4. Repository permissions: **Contents: Read and write** (Metadata: read
   is added automatically). Nothing else.
5. Generate and copy the token (it starts with `github_pat_`). Do not paste
   it anywhere except the next step.

Store it in RunPod: **Secrets**, **Create Secret**, name `GITHUB_TOKEN`,
value: the token. The script uses it only to push, only to
`https://github.com/...`, and never writes it to a file, a log, the git
configuration or a command line (any credential helper the pod image has is
switched off for these pushes).

## 4. Deploy a pod

1. **Pods**, **Deploy**. GPU: **RTX 5090** or **A40** (section 7 says
   which, when), 1 GPU, on-demand (not spot).
2. Filters: set **CUDA version 12.8** (or newer). The script installs the
   PyTorch build for CUDA 12.8 on every GPU and refuses a pod whose driver
   is older.
3. Template: a **RunPod PyTorch** template whose image has **Python 3.11 or
   newer** and **CUDA 12.8** (the image name shows both, e.g. `py3.11` or
   `py3.12` and `cu128`/`cuda12.8`). Older templates (`py3.10`) do not work:
   setup stops and prints the fix. The script installs its own PyTorch.
   If the image has a newer Python under another name (`ls /usr/bin/python3.1*`),
   you can also run setup with `UCM_PYTHON=python3.12 bash $S1 setup`.
4. Cloud and disk:
   - (a) **Community Cloud**; **Edit Template**: container disk 20 GB,
     **volume disk 50 GB**, volume mount path `/workspace`.
   - (b) **Secure Cloud**; select your network volume (50 GB), mount path
     `/workspace`; container disk 20 GB.
5. **Edit Template**, environment variables:
   - `GITHUB_TOKEN` = `{{ RUNPOD_SECRET_GITHUB_TOKEN }}` (this is how a
     RunPod secret becomes an environment variable; the braces are typed
     as shown);
   - `UCM_USD_PER_HOUR` = the price per hour **the deploy page shows for
     this pod**, for example `0.62`. Write it down too: section 7 needs it.
6. **Deploy**.

## 5. Open the web terminal

Pod, **Connect**, **Start Web Terminal**, **Connect to Web Terminal**. Run
everything below in that terminal. Long phases run inside `tmux`, so a
closed browser tab does not stop them:

```bash
which tmux || (apt-get update && apt-get install -y tmux)
tmux new -s s1          # later, after reconnecting: tmux attach -t s1
```

## 6. First setup (on every new pod disk)

```bash
mkdir -p /workspace/s1 && cd /workspace/s1
BRANCH=<branch the owner names>
git clone --branch "$BRANCH" https://github.com/amoufaq5/Crossengin-demo.git
S1=/workspace/s1/Crossengin-demo/unified/scripts/runpod_s1.sh
bash $S1 setup --ref "$BRANCH"
```

(The clone needs no credential: the repository is public. The token is used
only for pushes, by the script.)

Check the token once (it prints only the token's first 11 characters and
its length, and asks GitHub whether the token may push):
`bash $S1 check-token` should end with `token OK: GitHub accepts it and it can
push to amoufaq5/Crossengin-demo`. Otherwise it says what to fix (bad
credentials: the secret's value is wrong; cannot push: the token needs
Contents read and write on this repository).

`setup` checks Python, the driver and the disk, checks out the branch,
creates the Python environment (`venv-cu128`), runs the unit tests,
downloads and prepares the full study data once (`data_cache/s1`; it must
show `small: false` and `leakage_ok: true`) and the small dev data used by
the probe and by tuning (`data_cache/dev`). The first time this takes a
while (downloads); later it takes a minute.

Add the storage estimate to the ledger (it then counts against the budget);
use the storage price the deploy page showed, for the weeks the disk will
exist:

```bash
cd /workspace/s1/Crossengin-demo/unified
python3 -m ucm.budget ledger --file /workspace/s1/ledger.jsonl add --usd 2 --note "disk storage estimate"
```

Every later terminal: set `S1` again (or add the line to `~/.bashrc`).

## 7. Timing probes and GPU choice (the exact sequence)

The probe runs each arm for 150 training steps of the real `s1` model on dev
seed 900, on the **dev data**, with the memory bank padded to the size of
the study's bank (it reads only the number of training facts from the study
data's manifest). It records only seconds per step and peak memory
(labelled "timing probe, not study"; no loss, no evaluation). If a line
says `CUDA out of memory`, stop and send the output to the owner (that is
contingency K2 of the pre-registration, an owner decision).

**With (a) Community Cloud pod disks:**

1. Deploy pod 1, an **RTX 5090** (section 4), open the terminal, do the
   first setup (section 6), then:
   ```bash
   bash $S1 probe
   ```
   It probes, prints a plan for this GPU type alone, and pushes the probe
   and this pod's ledger to the branch `s1-probes-study1` (look for the line
   `pushed to s1-probes-study1`; if it is missing, run `bash $S1 push-probe`).
   **Stop** pod 1 (not terminate: its disk keeps the environment and data).
2. Deploy pod 2, an **A40**, with its price, open the terminal, do the
   first setup (section 6), then:
   ```bash
   bash $S1 probe
   bash $S1 plan --price "RTX 5090=<pod 1's price>" --price "A40=<pod 2's price>"
   ```
   `plan` fetches pod 1's probe and ledger from the branch (pod 1's spend is
   added to this pod's ledger once), applies the budget rule of Amendment 1
   to both types and prints a table, a line `chosen: <GPU> ... <steps> steps
   per run ...`, A101's projected training time with the minute at which K1
   is checked, and how many pod-hours the budget is at the chosen price.
   The choice is the cheapest **total**, not the cheapest hour. If it says
   **NO GPU type fits**, stop here and send the output to the owner.
3. If the **A40** was chosen: stay on pod 2 for section 8 and **terminate**
   pod 1 (that deletes its disk).
   If the **RTX 5090** was chosen: run `bash $S1 push-probe` on pod 2, then
   **terminate** pod 2. **Start** pod 1 again, open the terminal and run the
   same `plan` command there (it fetches pod 2's probe and ledger), then
   section 8. If pod 1 cannot start because its host has no free GPU,
   terminate it, deploy a new RTX 5090 pod, do the first setup and run the
   same `plan` command (it uses the pushed probe; no new probe is needed).

**With (b) a network volume:** the same steps, but both pods attach the
volume, so the probes and the ledger are already there; terminate each pod
when its step is done and run `plan` (same command) on the pod of the
chosen type.

## 8. Tuning, then FREEZE.md

On the pod of the **chosen** type (with its price), inside tmux:

```bash
bash $S1 tune
```

`tune` runs the registered tuning grid (dev/smoke, not study: smoke preset,
dev data, seed 900, 3,000 steps per configuration; the reduced grid of
Amendment 1 if the plan said so), reruns the selected configuration of each
arm on seeds 901 and 902, then makes the final budget plan on this GPU and a
draft of FREEZE.md's data block. Each finished tuning run keeps only its
last checkpoint. When it is done:

```bash
bash $S1 push-tune
```

It pushes the tuning table, the probes, the plans and the ledger (no model
checkpoints) to the branch `s1-tune-study1`.

**Send back:** the last 30 lines of the `tune` output and the `push-tune`
line `pushed to s1-tune-study1`. The owner gives this to the assistant,
which writes `experiments/s1/FREEZE.md` from the pushed files, commits it
and merges it into the study branch. While you wait: (a) **stop** the pod;
(b) terminate it.

## 9. Stopping and resuming (saving money)

- A running pod costs money every minute, even when nothing runs.
- (a) Between phases, **stop** the pod (Pods, the pod, Stop). The volume disk
  keeps everything and costs only its storage price. To continue, start
  the same pod again and rerun `bash $S1 setup` (it only checks and
  updates), then the phase. A stopped pod may find no free GPU on its host
  when you start it again; then wait, or terminate it and deploy a new pod
  of the same type (first setup again; the results so far are on GitHub,
  see section 10, but a study in progress then starts its current run
  again from its beginning: tell the owner).
- (b) Between phases, **terminate** the pod; deploy a new pod of the same
  GPU type with the network volume, run `bash $S1 setup`, then the phase.
- A probe, the tuning queue and the study all continue where they stopped
  (finished runs are skipped, an interrupted run resumes from its last
  checkpoint).
- Idle time with the pod running, and storage, are not in the ledger
  automatically. Add them with
  `python3 -m ucm.budget ledger --file /workspace/s1/ledger.jsonl add --usd <amount> --note idle`
  (the amount is shown in RunPod's billing page).

## 10. The study

After the owner says FREEZE.md is merged, start (a) or deploy (b) a pod of
the chosen type (same price) and, inside tmux:

```bash
bash $S1 setup          # fetches the branch with FREEZE.md (it must be clean)
bash $S1 study
```

The harness checks everything the pre-registration requires before it
writes anything (FREEZE.md committed, clean tree, the study data, the GPU
name and the registered budget recorded in FREEZE.md, the frozen settings)
and refuses otherwise. It runs A101, B101, C101, D101, then seed 102, then
103, and evaluates each run as soon as it finishes. After every evaluated
run it pushes the small results (no checkpoints) to the branch
`s1-results-study1`; a push error prints a warning and the study goes on.
Detach from tmux with `Ctrl-b d`; reattach with `tmux attach -t s1`.

**Contingency K1 is automatic.** At step 1,500 of A101 (the plan printed
roughly when: often within minutes) the harness checks both K1 rules of
Amendment 1 (time: more than 72 h projected for A101; money: projected
total over the budget). If neither fires, A101 just continues. If one
fires, the harness stops A101 cleanly with a checkpoint and the script
prints `STOPPED by contingency K1` (exit code 4) with lines `K1 check at
step 1500 of A-s101: ...` that say which rule fired and the step count it
gives (or that the owner must decide). **Do not rerun.** Send those lines
and the output of `bash $S1 status` to the owner. After the owner commits
the new FREEZE.md: `bash $S1 setup`, then `bash $S1 study --tag study2`
(a new results directory; later phases use `--tag study2` too).

Check `bash $S1 status` once or twice a day.

**Budget pause.** Before each run the harness recomputes the projection.
If it goes over the budget it stops with `PAUSED before <run>` and exit code
3. Send `bash $S1 status` to the owner. Continue only if the owner decides
to, with `bash $S1 study --budget-usd <new budget>` or
`bash $S1 study --accept-overrun` (with a raised budget, also run
`bash $S1 status --budget-usd <new budget>`). Every pause and every such
decision stays recorded in the results' `manifest.json`.

**If the pod loses its internet connection.** Training and evaluation need no
network; the study keeps running. The push after each run is retried briefly;
if it does not go through, the study continues and the next push sends
everything. `status` shows a `NOTE: the last push of the results ... did not go
through` line until a push succeeds; `push-results` sends them by hand. The
push phases and `setup` retry for a few minutes and can simply be rerun; they
continue where they stopped (LOCAL_WSL.md section 14 has the full table).

## 11. Reading `status`

```
spent so far: 23.10 USD over 33.50 h          <- from the ledger (every phase so far)
  setup: 1.20 h, 0.83 USD
  ...
study: 5/12 runs evaluated; remaining 40.1 h = 27.67 USD (+15% reserve)
projected total: 54.92 USD of 60.00 USD budget
  A-s101   trained   step 20000  evaluated True
  B-s101   training  step 7350   evaluated False
  K1 check at step 1500 of A-s101: ... Not triggered; the run continues.
```

(The numbers above only show the layout; they are not results.) The
projection uses the measured speed of the runs so far and the measured
evaluation times, so it gets more accurate as the study goes on.

## 12. When the study ends

```bash
bash $S1 push-results
```

It pushes `experiments/s1/results/study1/` without checkpoints and caches,
plus the ledger, to the branch `s1-results-study1`. Check on GitHub that
the branch has `stats.tsv`, `decision.json` and `gates.tsv`, then:

1. Send the `push-results` line to the owner.
2. **Terminate the pod** (with (a) this deletes the disk and its checkpoints:
   only after the push is confirmed).
3. (b) Optionally delete the network volume (Storage, the volume, Delete),
   only after the push is confirmed.
4. Revoke the GitHub token (GitHub, Developer settings, the token, Delete).

## 13. Cost and time: estimates only

No study number exists yet; the real numbers come from the probe. The
budget rule (Amendment 1, A1.4) projects the total as

```
projected = spent + 1.15 x (tuning + price x (training hours + evaluation hours))
training hours   = sum over arms of 3 seeds x steps x (seconds per step + overhead) / 3600
evaluation hours = 12 runs x 1.0 h (a fixed allowance; replaced by measured times during the study)
```

| Phase | What sets its cost | Estimate before the probe |
|---|---|---|
| Setup (per pod disk) | downloads, data preparation, unit tests | about 0.5 to 1.5 h the first time, minutes later |
| Timing probe (per GPU type) | 6 timings x 150 steps of `s1`, plus `smoke` | under 1 h |
| Tuning | 32 smoke runs of 3,000 steps + 8 reruns; reduced grid (20 + 8) if it projects over 8 USD | at most about 8 USD on the full grid, by the rule |
| Study training | 12 runs x steps x seconds per step of each arm | the largest part; set by `plan` |
| Evaluation | 12 runs | 12 h allowance |
| Reserve | 15% of everything not yet spent | |
| Disk storage | 50 GB for the study's duration | the deploy page's storage price x the weeks |

**Pod-hours.** At a price of `r` USD per pod-hour (the number you enter),
60 USD buy `60 / r` pod-hours for **all** phases together, and `60 / (1.15 r)`
after the 15% reserve. For example, at a hypothetical 0.50 USD/h: 120
pod-hours in all, about 104 after the reserve. `plan` prints both numbers
for the price you entered, and the actual table for each GPU type.
