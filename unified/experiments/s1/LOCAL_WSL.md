# Running the S1 study on your own RTX 2060 Super (Windows 11 + WSL2, step by step)

This guide runs the whole registered study ([PREREG.md](PREREG.md), with
**Amendments 1 to 6** at its end) on your own PC: the NVIDIA GeForce RTX
2060 Super (8 GB) under Windows 11, inside **WSL2 Ubuntu 24.04** (a Linux
system that runs inside Windows). It covers the timing probe, tuning, the 12
study runs (arms A, B, C and D on seeds 101, 102 and 103) and their
evaluations. Nothing is dropped.

It is the alternative to the RunPod path ([RUNPOD.md](RUNPOD.md)): there is
no rental cost, the only cost is electricity, and on this path there is **no
time limit and no budget limit** (PREREG Amendment 4): every run trains all
its 20,000 steps, however long it takes. The 72-hour cap per run and the
contingency K1 of the pre-registration apply only to the RunPod path, not
here.

Everything is done by one script, `unified/scripts/local_s1.sh`, one phase
per step. Every phase can be rerun after any interruption (a reboot, a
Windows update, a closed window): it continues where it stopped.

> **How long?** The time of every phase depends on the speed of your GPU on
> this model, which is measured by the `probe` phase (step 9). The `plan`
> phase (step 10) then prints the expected hours of every run and of the
> whole study. Your first probe (before Amendment 4's faster memory search)
> measured arm A at about 5.6 seconds per training step and arm B at 44 to
> 76 seconds per step: at those speeds one A run takes about 31 hours and
> one B run 10 to 18 days. Expect the whole study to take **weeks to
> months** of running time, and setup a few hours.

Commands you type are in grey boxes. Type them exactly; lines starting with
`#` are comments and need not be typed.

## 0. What you need

- The PC with the RTX 2060 Super, Windows 11, an administrator account, a
  stable internet connection.
- About **50 GB free on the Windows drive C:** (the study needs about 40 GB
  inside Linux; see step 1.4).
- A GitHub account with write access to `amoufaq5/Crossengin-demo` (only to
  send results back; reading needs no account).
- A few weeks during which the PC can run day and night, and is not used for
  games or other GPU work while the study runs.

## 1. Windows preparation

### 1.1 Update the NVIDIA driver (on Windows, not in Linux)

The GPU driver is installed **in Windows only**. WSL2 uses the Windows driver
automatically. **Never install an NVIDIA driver inside Ubuntu** (no
`apt install nvidia-driver-...`, no `.run` installer): it breaks GPU access.

1. Open the **NVIDIA App** (or go to nvidia.com, Drivers).
2. Install the newest **Game Ready** or **Studio** driver for the GeForce RTX
   2060 SUPER, Windows 11. Any driver from the 570 series or newer supports
   CUDA 12.8, which the script needs (the script checks it and tells you if
   the driver is too old).
3. Restart the PC.

### 1.2 The PC must never sleep while the study runs

1. Windows **Settings**, **System**, **Power & battery** (on a desktop:
   **Power**), **Screen, sleep & hibernate timeouts**.
2. Set "Make my device sleep after" (plugged in) to **Never**. The screen may
   turn off; that is fine.
3. Power mode: **Best performance** (or Balanced). Not "Best power efficiency".

### 1.3 Windows Update

Windows may restart the PC for updates. A restart does not lose results (the
runs continue from their last checkpoint, step 13), but it loses time. To
avoid surprises: **Settings**, **Windows Update**, **Pause updates** (up to a
few weeks), and set **Active hours**. Resume updates when the study is done.

### 1.4 Disk space

Linux in WSL2 lives in one virtual disk file on drive C:, which grows as
needed. The whole study needs about **40 GB** inside it:

| Item | Estimate |
|---|---|
| Python environment (PyTorch with its CUDA libraries, numpy, pyarrow, pytest) | 8 GB |
| Repository checkout | 0.5 GB |
| Full study data and its download cache | 4 GB |
| Dev data (probe and tuning) | 0.3 GB |
| Timing probe caches | 0.5 GB |
| Tuning: 40 small runs, each keeping only its last checkpoint | 2 GB |
| Study: 12 runs x 9 checkpoints of about 130 MB, logs, evaluation files | 16 GB |
| **Total** | **about 32 GB**, plus a margin: plan for 40 GB |

Check in Windows Explorer ("This PC") that drive C: has at least **50 GB
free**, and keep it so for the whole study. Inside Linux, `df` shows the
*maximum* size of the virtual disk (about 1 TB), not the free space of C:,
so Linux alone cannot tell when C: is full; a full C: can stop a run or
damage the Linux disk. The script therefore also looks at C: (as `/mnt/c`):
`setup` refuses to start when C: cannot hold what the study still needs,
and `study` and `status` print a WARNING when C: runs low. If Linux lives
on another Windows drive, tell the script with
`export UCM_WSL_HOST_DRIVE=/mnt/d` (that drive's letter). The script cannot
stop Windows or other programs from filling C: meanwhile: look at C:'s
free space now and then.

### 1.5 If C: is too small: move Ubuntu to another drive

If another drive (for example E:) has more room, Ubuntu can move there with
everything in it (`~/ucm-s1`, the Python environment, the data); nothing has
to be redone. Do this before step 2 if you already know C: is too small, or
whenever `setup` stops with `the Windows drive /mnt/c ... has ... GB free`.

1. In Windows Explorer, right-click the drive, **Properties**: it needs at
   least **50 GB free** and **File system: NTFS** (an exFAT or FAT32 drive
   cannot hold the WSL disk).
2. Close every Ubuntu window (a running tmux session stops; rerun its phase
   afterwards, it continues where it stopped).
3. In **PowerShell as administrator**, one line at a time (`E:` is the
   example drive):

   ```powershell
   wsl --update
   wsl --shutdown
   wsl -l -v
   mkdir E:\WSL
   wsl --manage Ubuntu-24.04 --move E:\WSL\Ubuntu-24.04
   ```

   Use the name that `wsl -l -v` shows in its NAME column, in both places:
   it is `Ubuntu-24.04` when installed as in step 2, but may be just
   `Ubuntu` (then `wsl --manage Ubuntu --move E:\WSL\Ubuntu`). A wrong name
   gives `WSL_E_DISTRO_NOT_FOUND` and changes nothing. The move copies the
   whole Linux disk and can take several minutes without showing progress;
   wait for the prompt. C: gets the space back. If `--move` is not a valid
   option even after `wsl --update`, stop and ask the owner: the older way
   (export, unregister, import) deletes the original along the way.
4. Open **Ubuntu 24.04** again and check that your files are there:
   `ls ~/ucm-s1/s1` (once you have them) and `df -h /mnt/e`.
5. Tell the script which Windows drive now holds Ubuntu (lower-case letter):

   ```bash
   echo 'export UCM_WSL_HOST_DRIVE=/mnt/e' >> ~/.bashrc
   export UCM_WSL_HOST_DRIVE=/mnt/e
   ```

Keep working in the Linux home directory (`~/ucm-s1`) as before; never put
study files under `/mnt/e` (the Windows side of that drive).

### 1.6 RAM for Linux: `.wslconfig`

WSL2 gives Linux only **half of the PC's RAM** by default (a 32 GB PC: about
16 GB for Linux). The study's evaluation holds two memories of all training
facts at once, which needs about **10 GiB** inside Linux (PREREG.md
Amendment 3, A3.5: a peak of about 7.8 GiB at the study size, measured at a
smaller size and extrapolated, plus about 1.5 GiB for the CUDA runtime and
the model, rounded up; 1 GiB = 1,024 x 1,024 x 1,024 bytes). With
too little RAM, Linux stops the program with the one word `Killed` (the
first timing probe ended that way, before the memory bank was made
smaller). `setup` and `probe` print a WARNING when Linux has less than that.

Check what Linux has now (in Ubuntu):

```bash
grep MemTotal /proc/meminfo
```

The number is in kB (units of 1,024 bytes): 16,000,000 kB is about
15.3 GiB. `setup` and `probe` warn when it is below 9,961,472 kB (95% of
10 GiB; Linux shows a little less than `.wslconfig` gives it). If it is
below that:

1. In Windows, open Notepad and type exactly these two lines (the PC needs
   at least 14 GB of RAM in all, so that Windows keeps about 4 GB):

   ```ini
   [wsl2]
   memory=10GB
   ```

2. **File**, **Save as**, folder `C:\Users\<you>` (your Windows user
   folder; type `%UserProfile%` in the address bar to get there), file name
   `.wslconfig` (with the dot, no `.txt`: choose "Save as type: All files").
3. In PowerShell: `wsl --shutdown`, then open Ubuntu again and check
   `grep MemTotal /proc/meminfo` once more. Tmux sessions stop with the
   shutdown; rerun their phase, it continues where it stopped.

If the PC has less than 14 GB of RAM, tell the owner before tuning.

## 2. Install WSL2 with Ubuntu 24.04

1. Click Start, type `PowerShell`, right-click **Windows PowerShell**,
   **Run as administrator**.
2. Type:

   ```powershell
   wsl --install -d Ubuntu-24.04
   ```

3. When it says so, **restart the PC**.
4. After the restart an **Ubuntu** window opens by itself (or open "Ubuntu
   24.04" from the Start menu). Wait until it asks for a user name. Choose a
   short user name (lower case, no spaces) and a password. Remember the
   password: `sudo` asks for it. (Typing a password shows nothing on the
   screen; that is normal.)
5. Check that it is WSL **version 2**: in PowerShell (not as administrator)

   ```powershell
   wsl -l -v
   ```

   The line `Ubuntu-24.04` must show `2` under VERSION. If it shows `1`:
   `wsl --set-version Ubuntu-24.04 2`.
6. In the **Ubuntu** window, check the GPU:

   ```bash
   nvidia-smi
   ```

   It must print a table with **NVIDIA GeForce RTX 2060 SUPER** and, at the
   top right, `CUDA Version: 12.8` (or higher). If it says "command not
   found", try `/usr/lib/wsl/lib/nvidia-smi`; if that does not work either,
   update the Windows driver (step 1.1), then in PowerShell `wsl --shutdown`
   and open Ubuntu again.

From now on, everything is typed in the **Ubuntu** window unless stated
otherwise.

## 3. Ubuntu packages

```bash
sudo apt update
sudo apt install -y git python3-venv python3-pip tmux
```

(Ubuntu 24.04 already has Python 3.12, which the study needs: 3.11 or newer.)

## 4. GitHub token (only to send results back)

The script pushes the probe, the tuning summary and the results to their own
branches. It needs a token that can do exactly that and nothing else.

1. In a browser: GitHub, your picture, **Settings**, **Developer settings**,
   **Personal access tokens**, **Fine-grained tokens**, **Generate new
   token**.
2. Name `s1-local`; expiration 90 days; resource owner `amoufaq5`.
3. Repository access: **Only select repositories**, then
   `amoufaq5/Crossengin-demo`.
4. Repository permissions: **Contents: Read and write** (Metadata: read is
   added automatically). Nothing else.
5. Generate and copy the token (it starts with `github_pat_`). Keep it in
   your password manager.

**How to give it to the script.** The token is never written into a file.
In the terminal where you run a phase that pushes (`push-tune`, `study`,
`push-results`), type:

```bash
read -rs GITHUB_TOKEN; export GITHUB_TOKEN
```

then paste the token and press **Enter**. **Nothing appears while you paste,
not even dots: that is on purpose** (like a password). Paste with a
**right-click** or **Ctrl+Shift+V** (plain Ctrl+V may type a hidden `^V`
instead). After Enter you get a new prompt line; that is all.

Then check it (this prints only the token's first 11 characters and its
length, never the token itself, and asks GitHub whether it may push; the
script is the one from step 5):

```bash
bash ~/ucm-s1/s1/Crossengin-demo/unified/scripts/local_s1.sh check-token
```

- `token OK: GitHub accepts it and it can push to amoufaq5/Crossengin-demo`:
  done.
- `is not set or empty`: nothing arrived. Type the `read` line again and
  paste with a right-click.
- `contains spaces or control characters`: the paste typed an extra
  character. Type the `read` line again (it replaces the old value).
- `bad credentials`: the token is mistyped, revoked or expired; paste again,
  or generate a new one.
- `cannot push` or `does not let this token see`: in the token's settings,
  Repository access must include `amoufaq5/Crossengin-demo` and Contents must
  be **Read and write**.

Never type `echo $GITHUB_TOKEN`: it would show the whole token.

The token lasts until that terminal (or tmux window) is closed; in a new one,
type the `read` line again (and `check-token` if you like). **Never put it in
`~/.bashrc`** or any other file, and never paste it into a chat. Inside tmux
(step 6), type the line inside the tmux window itself.

## 5. Get the script

Work in your Linux home directory, **never under `/mnt/c`** (that is the
Windows drive seen from Linux: very slow, and the script refuses it).

```bash
mkdir -p ~/ucm-s1/s1 && cd ~/ucm-s1/s1
git clone --branch claude/zealous-keller-NTz2n https://github.com/amoufaq5/Crossengin-demo.git
L=~/ucm-s1/s1/Crossengin-demo/unified/scripts/local_s1.sh
```

(Use the branch name the owner gives you; at the time of writing it is
`claude/zealous-keller-NTz2n`. The clone needs no password: the repository
is public.)

Every new terminal needs the `L=...` line again. You may add it to
`~/.bashrc` (it holds no secret):

```bash
echo 'L=~/ucm-s1/s1/Crossengin-demo/unified/scripts/local_s1.sh' >> ~/.bashrc
```

`bash $L --help` lists all phases. Every phase also takes `--dry-run`, which
only prints what it would do.

## 6. tmux: keep long phases running

Long phases (setup, probe, tune, study) run inside **tmux**, so that a closed
window does not stop them:

```bash
tmux new -s s1          # starts a tmux session named s1
```

- Leave it running: press `Ctrl-b`, then `d` ("detach"). The work goes on.
- Come back: `tmux attach -t s1`.
- After a reboot the old session is gone: start a new one with
  `tmux new -s s1`.

Keep the Ubuntu window open (minimized is fine) for the whole study: WSL may
stop Linux some time after its last window is closed.

## 7. Your electricity price (the `--usd-per-hour` number)

The pre-registration records the cost of every phase in USD per hour. Here
that is your electricity cost per hour while the PC runs. On this path it is
**recorded only, never a limit** (Amendment 4): no phase stops for money.

```
usd_per_hour = power of the PC under load (kW) x electricity tariff (USD per kWh)
```

- **Power.** With a plug-in power meter, read the watts while the probe runs
  and divide by 1,000. Without one, use **0.30 kW** (an RTX 2060 Super draws
  up to about 175 W; with CPU, board and screen a PC is about 250 to 350 W).
- **Tariff.** On your electricity bill: price per kWh. If it is not in USD,
  convert it to USD (the budget is in USD).
- **Example:** 0.30 kW x 0.25 USD/kWh = **0.075** USD per hour. Type
  `--usd-per-hour 0.075`.

Write the number down; the owner may ask for it. You give it **once**, to
`setup` (step 8): the script remembers it (in `~/ucm-s1/s1/state/usd_per_hour`;
it is not a secret) and every later phase uses it and prints
`electricity price: 0.075 USD per hour (remembered ...)`. To change it, add
`--usd-per-hour <new price>` to any phase once. The script records it in the
spend ledger of every phase.

## 8. Setup (once; later only to update)

Inside tmux:

```bash
bash $L setup --ref claude/zealous-keller-NTz2n --usd-per-hour 0.075
```

(with your branch and your price). It:

1. checks Python (3.11+), the NVIDIA driver (CUDA 12.8+) and the free disk;
2. checks out the branch in `~/ucm-s1/s1/Crossengin-demo` (the same folder
   you cloned; it must have no local changes);
3. builds the Python environment `~/ucm-s1/s1/venv-cu128` (downloads about
   3 GB);
4. **checks the GPU**: PyTorch must see the GPU, list its architecture
   `sm_75` and run a small fp16 calculation on it. Expected line:
   `GPU check: NVIDIA GeForce RTX 2060 SUPER (sm_75) is supported by PyTorch ...; fp16 matmul ok`;
5. runs the unit tests (several minutes);
6. downloads and prepares the full study data and the small dev data (the
   longest part: up to a few hours, depending on your connection);
7. ends with `study data ok (small: false, leakage_ok: true), manifest sha256 ...`
   and `setup done`.

**If the GPU check stops** with "has no kernels for this GPU (..., sm_75)" or
"an fp16 matmul on the GPU did not run": this PyTorch build does not support
the RTX 2060 Super. The message gives the fix: use the CUDA 12.6 build. Type

```bash
echo 'export UCM_CUDA_TAG=cu126' >> ~/.bashrc
export UCM_CUDA_TAG=cu126
bash $L setup
```

It builds a second environment, `venv-cu126`, and checks the GPU again.
Once that check passes, the script remembers the build
(`~/ucm-s1/s1/state/cuda_tag`) and every later phase uses `venv-cu126`,
even in a terminal without the `export` line. The script then also says
that `venv-cu128` is no longer used; you may delete it to free about 8 GB
(`rm -rf ~/ucm-s1/s1/venv-cu128`). Tell the owner which build you use.

`probe`, `tune` and `study` repeat this GPU check (a few seconds) before
they start, so a wrong build is caught at once and not in the middle of a
run.

Rerunning `setup` later (for example after the owner merged FREEZE.md) only
updates the checkout and checks; it takes a minute.

## 9. Timing probe

Inside tmux:

```bash
bash $L probe
```

It runs each arm for 150 training steps of the real study model on dev seed
900 and the **dev data** (labelled "timing probe, not study"; it records only
seconds per step and memory: no loss, no evaluation). Arm B is timed three
times (n_inf 4, 8, 16), then the small `smoke` model is timed too.

Lines look like `[timing probe, not study] s1 A: 1.2345 s/step, peak 5123 MB,
bank 1860 MB on cuda, peak host RAM 4321 MB` (the memory bank's share of the
GPU memory and the most RAM the probe has used so far; PREREG Amendment 3).

**What to expect, and how long.** Every 10 steps of every timing the probe
prints a progress line such as `[timing probe, not study] s1 B@inference_iters=8:
step 40/150, 3056 s elapsed, 76.40 s/step so far`, so a long timing never
looks like a hang. Each timing is 150 steps, so its length is 150 times its
seconds per step. Your first probe (before Amendment 4, with the exact
memory scoring) measured, quoted from its output:

- `s1 A: 5.6458 s/step, peak 6703 MB`: about 14 minutes for A;
- `s1 B@inference_iters=4: 44.1902 s/step`: about 1.8 hours;
- `s1 B@inference_iters=8: 76.4083 s/step`: about 3.2 hours;
- B with 16 inference iterations was not measured yet; with twice the
  iterations of the timing before, expect it to take up to about twice as
  long (an estimate, not a measurement). C, D and the small `smoke` model
  follow; their times were not measured yet either.

So the probe takes **many hours, most of them in arm B**, and the GPU at
97% and 160 W in `nvidia-smi` is normal meanwhile. Amendment 4 makes the
memory search faster on the GPU (an fp16 pre-search on the tensor cores with
an exact rescoring), so after you update (`bash $L setup`) the times are
expected to be several times shorter. **Run the probe again after that
update** (it replaces the first `probe.json`): the plan and FREEZE.md use
the new timings, not the first ones. The new probe records which memory
search it timed (a line `memory read: s1 fp16 pre-search M=64 (...)`), and
`bash $L plan` refuses a probe without that record (one made before the
update) with the message `... does not record its memory read mode: it
predates PREREG.md Amendment 4 ...; run the timing probe again ...`.

**Arm B is the slow arm, and Amendment 5 speeds it up.** Your probe with
Amendment 4 measured, quoted from its output: `s1 A: 4.3514 s/step`, `s1
B@inference_iters=4: 31.4488 s/step` and `s1 B@inference_iters=8: 53.7082
s/step`, so B would take most of the study's weeks. PREREG Amendment 5 (your
decision) lets B search the whole memory once per training step and then
reuse the 64 best entries it found for the other reads of that step. After
you update (`bash $L setup`), **run the timing probe again**, so that the
plan and FREEZE.md use B's new times (`plan` refuses a probe made before
Amendment 5 and tells you to run it again). During the study every B run logs,
every 50 steps, how often a read's best entries were not among the reused
64 (`memory_candidates` in its log and manifest); this only measures and
never changes training. Send that number with the results as usual.

**Then arm D was the slow arm, and Amendment 6 makes it lighter.** Your probe
with Amendment 5 measured, quoted from its output: `s1 D: step 150/150, 15293
s elapsed, 101.95 s/step so far` with `peak 14868 MB` at 1 micro-batch, `s1 D
(2 micro-batches): step 150/150, 6182 s elapsed, 41.21 s/step so far` with
`peak 8750 MB`, and it was still at 4 micro-batches (`23.60 s/step so far`,
warm-up). D kept every step of its fast weights in GPU memory for the
gradient. PREREG Amendment 6 (your decision) lets D recompute them during the
gradient instead, in pieces of 16 steps: exactly the same numbers (tested
bit for bit on CPU), far less GPU memory, so D needs fewer micro-batches and
should be faster. Only D changed, so only D is timed again. After you update
(`bash $L setup`), inside tmux:

```bash
bash $L probe --arms D
bash $L plan
```

`probe --arms D` times only arm D (in the `s1` and the `smoke` model, 150
steps each as before, with the K2 retries) and puts its new times into your
existing `probe.json`; the other arms' times stay as they are. It prints
`re-timing arm D only into ...` at the start and `arm D merged into ...` at
the end. It refuses if there is no probe of this machine yet (run `bash $L
probe` first) or if your probe is older than Amendment 5 (then the whole
probe must run again). `bash $L plan` refuses a probe whose D was timed
before Amendment 6 with the message `... predates PREREG.md Amendment 6 ...;
re-time arm D with this code before planning: bash $L probe --arms D ...`.
Send the D lines of the re-time and the new plan to the owner.

**Contingency K2 (out of memory).** If an arm does not fit in the 8 GB, you
see `CUDA out of memory with 1 micro-batch (PREREG.md section 10, K2)` and
the probe times it again with 2, then 4, then 8 micro-batches (the same
training update, computed in smaller pieces; PREREG Amendment 2, A2.4). It
also does so when memory use is above 90% of the GPU (`ran, but peak ... is
above 90% ...`). That is planned and needs nothing from you. Tell the owner
only in two cases:

- a line says `does not fit even with 8 micro-batches`: the arm ran out of
  memory at every count;
- a line says `WARNING: it ran with every count tried, but its peak memory
  stayed above 90%`: the arm runs, but with less spare memory than the rule
  asks for. This is **not** out of memory; the owner decides.

How long: see above (each of the 12 timings is 150 steps; retries add more).
Then it prints a first plan for this machine.

### 9.1 Memory-read benchmark (once, after the probe)

```bash
bash $L bench-read
```

It measures the faster memory search of Amendment 4 on your GPU (labelled
"dev benchmark, not study"): a made-up memory bank of the study's size
(944,173 entries, built on the GPU; it never reads the study data), read
with the exact float32 scoring and with the fp16 pre-search, 8,192 and 2,048
queries at a time as in a training step. It takes a few minutes and prints
lines such as `timing random n=8192 pre-search M=64: ... s per read`,
`speed-up random n=8192 M=64: x...` and `mismatch near n=8192 M=64: top-8 id
set differs ...`. It also checks the tie rule on your GPU with two groups of
100 and 300 entries that share one key (`tie rule ...: yes` per check, then
`tie rule (lower entry id among equal keys, Amendment 4): held in every
check`; if a line says `VIOLATED`, tell the owner before the study). Do not
run it while the study runs (it needs the GPU's
memory). **Send all its lines to the owner**: they go into the report.

## 10. Plan, and what to send

```bash
bash $L plan
```

It prints a table and these lines (PREREG Amendment 4: no time or budget
limit on this path, so the plan shows how long things take instead of
limits):

- `local path, no time or budget limit (PREREG.md Amendment 4): every run trains its 20000 registered steps however long it takes; ...`
- `projected training time of one run (...): A ... h, B ... h (n_inf 16), C ... h, D ... h`
- `per arm (3 seeds): A ... h = ... days, B ...`
- `whole study: training ... h + evaluation allowance 12.0 h = ... h = about ... days of running time`
- `projected electricity (information only): ... USD ...`
- `micro-batches per arm (contingency K2 ...): A=1 B=1 C=1 D=1`
- `FREEZE.md fragment: "local_limits": "none" ...`

Before tuning, B is planned at 16 inference iterations (an upper bound);
after tuning the final plan uses B's selected value. There is no 72-hour
warning and no K1 line any more: they do not apply on this path.

**Send the whole plan output to the owner** (copy it from the terminal) and
wait for the owner's go before tuning.

## 11. Tuning, then FREEZE.md

When the owner says go, inside tmux:

```bash
bash $L tune
```

It runs the registered tuning grid (dev/smoke, not study: the small `smoke`
model, dev data, seed 900, 3,000 steps per configuration, then the selected
configuration of each arm on seeds 901 and 902; on this path always the full
grid), then the final plan and a draft of FREEZE.md's data block (with
`"local_limits": "none"`). The plan printed in step 10 gives its
expected hours. It continues where it stopped after an interruption.

When it is done, give the token (step 4) and push:

```bash
read -rs GITHUB_TOKEN; export GITHUB_TOKEN
bash $L push-tune
```

**Send back:** the last 30 lines of the `tune` output and the line
`pushed to s1-tune-study1`. The owner gives this to the assistant, which
writes `experiments/s1/FREEZE.md` from the pushed files (including the
micro-batch counts), commits it and merges it into the study branch. Wait
for the owner's go.

## 12. The study

After the owner says FREEZE.md is merged, inside tmux:

```bash
read -rs GITHUB_TOKEN; export GITHUB_TOKEN     # so the results are pushed after every run
bash $L setup                                   # fetches the branch with FREEZE.md
bash $L study
```

The harness checks everything the pre-registration requires before it
writes anything (FREEZE.md committed, a clean checkout, the study data, the
GPU name recorded in FREEZE.md, the frozen settings) and refuses otherwise.
It runs A101, B101, C101, D101, then seed 102, then 103, and evaluates each
run when it finishes. Lines look like
`A-s101: training rule bp (20000 steps, seed 101)` and periodic
`step 1500/20000 ... loss ...`. After every evaluated run the small results
(no checkpoints) are pushed to the branch `s1-results-study1`.

Detach with `Ctrl-b d`. Look at the progress once or twice a day (in another
terminal or after attaching):

```bash
bash $L status
```

It shows the electricity spent so far, about how many hours (and days) of
training and evaluation are left at the speeds measured so far, each run's
step and status, and whether the results are also on GitHub (step 14).

**No time or budget limit (PREREG Amendment 4).** With FREEZE.md's
`"local_limits": "none"` the harness says at the start `local path without
limits ...`: every run trains all its 20,000 steps however long it takes.
There is no per-run time cap, no contingency K1 check at step 1,500 and no
budget pause on this path (those are rules of the RunPod path). Before every
run it prints one line `electricity: spent ... USD ...; about ... h (= ...
days) of training and evaluation left ...; no budget or time limit on the
local path`. A B run alone can take one to several weeks; the study as a
whole weeks to months. That is expected: let it run, check `status` once a
day, and rerun the same command after any interruption (step 13).

`bash $L study --budget-usd <new>` and `bash $L study --accept-overrun` are
options of the RunPod path; here they are not needed and change nothing.
Only if FREEZE.md does not have `"local_limits": "none"` (ask the owner) do
the RunPod rules apply: then a `PAUSED before ...` (exit code 3) or
`STOPPED by contingency K1` (exit code 4) means: do not rerun, send the lines
and `bash $L status` to the owner.

**Out of memory during the study.** If a run stops with `CUDA out of memory
... rerun the same command`, rerun `bash $L study`: the run continues from
its last checkpoint. If it happens again, tell the owner.

Exit codes of `study`: 0 done; 2 refused or error (read the message);
130 interrupted (rerun to continue); 3 (budget pause) and 4 (K1 stop) occur
only without `"local_limits": "none"`.

## 13. After a reboot, a Windows update or a closed window

No result is lost: every run continues from its last checkpoint (saved
every 2,500 steps; at most those steps are trained again). Time is counted
as follows: while a run trains, the harness writes its training time so far
into the run's `harness.json` every minute. When you rerun the command after
the reboot, it first closes the cut-off piece with that time (it prints
`the previous training segment was cut off ... counted in the run's training
time ...`), so the training time before the reboot counts in the run's
measured training time (there is no time cap on this path, Amendment 4), and
the steps trained again count again. The time the PC was off does not
count.

```bash
# open Ubuntu
tmux attach -t s1 || tmux new -s s1
L=~/ucm-s1/s1/Crossengin-demo/unified/scripts/local_s1.sh   # unless it is in ~/.bashrc
read -rs GITHUB_TOKEN; export GITHUB_TOKEN                   # for the phases that push
bash $L study                                                # the same command as before
```

The same holds for `setup`, `probe` and `tune`: rerun the same command.

## 14. If the internet drops

**Do not stop or restart anything because the internet is down.** Training and
evaluation do not use the internet at all: the probe, plan, tune and study
phases keep running offline. Only `setup` (downloads) and the `push-...`
phases (sending results to GitHub) need it, and both continue where they
stopped when you rerun them.

| Phase | Needs internet? | If the connection drops |
|---|---|---|
| `setup` | yes (clone, Python packages, study data) | It retries for a few minutes, then stops with a message. Rerun the same `setup` command when the connection is back: the data download resumes from where it stopped (finished files are kept, half-downloaded ones continue), and finished packages are not downloaded again. The Wikidata part can also stop when Wikidata itself is busy (`stopped: Wikidata or the Wikipedia download did not answer ...`): wait a while and rerun; every answer received is kept. |
| `probe`, `plan`, `tune` | no | Nothing happens; keep it running. |
| `study` | no (only the push after each run) | Training and evaluation go on. The push after each finished run is retried briefly; if it does not go through, the study prints a WARNING and **continues with the next run**. Nothing is lost: the results stay on this PC, and the push after the next run sends everything that is missing. |
| `push-probe`, `push-tune`, `push-results` | yes | It retries for about 8 minutes, then stops with `Nothing is lost: the files stay on this machine`. Rerun the same command when the connection is back. |

`bash $L status` tells you whether the results on this PC are also on
GitHub:

- `results last pushed to s1-results-study1 at ...`: everything is up to date
  as of that time;
- `NOTE: the last push of the results ... did not go through`: the results
  are safe on this PC; they go up with the push after the next run, or type
  `bash $L push-results` (with the token, step 4) when the internet is back.

A slow or frozen connection is treated like a dropped one: a transfer that
stays below 1 KB/s for a minute is stopped and retried, so nothing hangs for
hours.

## 15. When the study ends

```bash
read -rs GITHUB_TOKEN; export GITHUB_TOKEN
bash $L push-results
```

It pushes `experiments/s1/results/study1/` without checkpoints, plus the
spend ledger, to the branch `s1-results-study1`. Check on GitHub that the
branch has `stats.tsv`, `decision.json` and `gates.tsv`. Then:

1. Send the `push-results` line to the owner.
2. Keep `~/ucm-s1` until the owner confirms (it holds the checkpoints).
3. Revoke the GitHub token (GitHub, Developer settings, the token, Delete).
4. Resume Windows updates.

## 16. What to send back, phase by phase

| After | Send to the owner |
|---|---|
| setup | the last 10 lines (the `GPU check` line, `study data ok ...`, `setup done`), and `UCM_CUDA_TAG=cu126` if you needed it |
| probe | any `out of memory`, `does not fit` or `WARNING` lines, and the `s/step` line of every timing |
| bench-read | all its lines |
| plan | the whole plan output (including any `WARNING` line) |
| tune + push-tune | the last 30 lines of `tune` and the `pushed to s1-tune-study1` line |
| study start | the first 20 lines (with the `local path without limits ...` line) |
| during the study | `bash $L status` once a day (or when asked) |
| repeated out of memory (or a pause / K1 stop, which happen only without `"local_limits": "none"`) | the lines it printed and `bash $L status` |
| a push that did not go through for a day or more | the `NOTE: the last push ...` line from `status` |
| end | the `push-results` line |

## 17. Troubleshooting

- **`nvidia-smi not found` / `does not see a GPU`:** update the Windows
  driver (step 1.1), then in PowerShell `wsl --shutdown`, reopen Ubuntu,
  check `nvidia-smi`. Do not install Linux NVIDIA drivers.
- **`... is on a Windows drive (/mnt/<drive>)`:** you are in a folder under
  `/mnt/c`. Type `cd ~` and use the paths of step 5.
- **`the cu128 PyTorch build needs CUDA 12.8 or newer`:** update the Windows
  driver, or use `UCM_CUDA_TAG=cu126` (step 8).
- **`the Windows drive /mnt/c, which holds the WSL virtual disk, has ... GB
  free`:** free space on C: (Windows Settings, System, Storage), or move
  Ubuntu to a drive with more room (step 1.5), then rerun the same command.
  Never delete files inside `~/ucm-s1` to make room without asking the
  owner (it would not free space on C: anyway).
- **`give this machine's electricity cost per hour once`:** the price was
  never given on this PC: add `--usd-per-hour <price>` (step 7) once.
- **Ubuntu is killed during data preparation, tests, the probe or a run
  (`Killed`, out of RAM), or `this Linux has ... GiB of RAM`:** WSL2 uses at
  most half of the PC's RAM by default. Give Linux about 10 GiB with
  `C:\Users\<you>\.wslconfig` (step 1.6), then `wsl --shutdown` in
  PowerShell, reopen Ubuntu and rerun the phase.
- **`GITHUB_TOKEN is not set`:** type `read -rs GITHUB_TOKEN; export GITHUB_TOKEN`
  in that terminal (inside tmux: in the tmux window), paste the token
  (right-click; nothing is shown), Enter. Then `bash $L check-token`.
- **The token "does not paste" (nothing appears):** that is normal for
  `read -rs`; press Enter and run `bash $L check-token` (step 4).
- **`has local changes to tracked files`:** do not edit files in
  `~/ucm-s1/s1/Crossengin-demo`; ask the owner before resetting anything.
