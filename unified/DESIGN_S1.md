# Stage 1 design (Option 1, "unified network")

Option 1 is one network that is not a transformer, trained from scratch. It
has four parts that share one code:

| Part | What it does | Stage |
|---|---|---|
| (a) Hypervector code (HDC/VSA) | Every symbol (entity, relation, role, predicate, simulator object) is a fixed-length vector. Structure is built with `bind`, `bundle` and `permute`, and read back with `unbind` and `cleanup`. | **S1.0** (`ucm/hv.py`) |
| (b) Editable associative memory | Key/value codes, each with CrossEngin's evidence metadata: Beta alpha/beta belief (integer milli, as in NOVA), source tier A/B/C, evidence grade, licence, promotion state, `derived_from` parents and a retraction cascade. Entries can be written, edited, deleted and retracted without retraining. | **S1.0** (`ucm/memory.py`) |
| (c) Predictive core (world model) | Learns to predict the next state from the current state and an action. Trained on the 2-D simulator, text bytes and sentence-fact alignments together. | Simulator and data in **S1.0** (`ucm/sim/physics2d.py`, `ucm/data/`). Model in **S1.1** (`ucm/model/`, `ucm/train/`) |
| (d) Checked reasoning loop | Proposes an answer from memory and the core, checks it (memory beliefs, simulator rollouts, consistency), and abstains when the check does not pass. | Memory-checked loop in **S1.1** (`ucm/reason.py`, `ucm/eval/`). Simulator checks in **S1.3** |

## Stages

* **S1.0, foundation (this PR).** Hypervector ops; the memory with the
  evidence model and on-disk storage; a deterministic 2-D ball simulator
  (SI units, energy never rises when `restitution <= 1`); the data pipeline
  (Simple English Wikipedia shards, a bounded Wikidata fact set, distant-
  supervision alignments, leakage-controlled eval sets); offline tests and CI.
  There is no trained model yet.
* **S1.1, predictive core.** A small model that is not a transformer,
  trained from scratch on simulator episodes. It is scored on next-state
  error and rollout drift, against a constant-velocity baseline and a
  physics-aware baseline.
* **S1.2, language and facts through the shared code.** Byte-level encoder
  over the wiki shards into hypervectors. Facts are written into the
  associative memory (`fact_code`) and answered from it. Scored on the 1-hop,
  2-hop, unanswerable and edit-pair eval sets. (The byte encoder, the fact
  path and these eval sets landed with S1.1. S1.2 is now the pre-registered
  comparison of four learning rules on that model; see "S1.2: the
  learning-rule study" below.)
* **S1.3, checked reasoning loop.** Propose, check and abstain over memory
  and core, with the evidence model gating what can be read. Scored on
  accuracy, abstention on the unanswerable set, and the success of edits and
  retractions.

## The four-rule comparison

The memory has to behave like CrossEngin's knowledge graph on four evidence
rules. Each rule is implemented against the cited NOVA source and checked in
`tests/test_memory.py`. Later stages are compared on the same four rules: a
trained network that breaks one of them does not count as a replacement.

| Rule | CrossEngin (NOVA) | `ucm.memory` |
|---|---|---|
| 1. Belief update | Beta alpha/beta in integer milli, prior (1, 1). A tier A/B/C observation adds 3.0 / 1.5 / 0.6. FORMAL pins the mean near 0.999 (`atom_store.nova`, `source_authority.nova`). | `observe` / `observe_graded`. Same integers, so `mean_milli` equals `bel_mean` bit for bit. |
| 2. Read gate | Retracted, QUARANTINED and REJECTED entries are never usable. CANDIDATE and CONTESTED entries are usable only on request (`promotion.nova` `cand_is_usable`). | `read` and `readable` apply the same filter, plus an optional `min_mean`. |
| 3. Edit protection and "learned enough" | Protected when the licence is user-taught or the mean is above 0.8. "Learned enough" means strength >= 12 and mean >= 0.75 (low stakes), or strength >= 20 and mean >= 0.85 (high stakes) (`promotion.nova`, `confidence_thresholds.nova`). | `is_protected`, `is_high_confidence`, `learned_enough`. Edits are versioned and keep their history. |
| 4. Retraction cascade | Retracting an atom retracts everything derived from it. Each retraction is logged for audit (`atom_store.nova` retraction log). | `retract` walks `derived_from` breadth-first and logs (clock, id, root). Retracted entries stay stored but are never readable, and are frozen: `edit`, `observe` and `observe_graded` refuse them and `reencode` skips them. |

Licence handling (`licence_clean`, `govern`) goes with rule 2. Unclean
licences are quarantined when the entry is created.

## S1.1: what exists

S1.1 adds the model, the reasoning loop, training and evaluation. The
contract between these parts (shapes, batch dict, state, checkpoint and run
directory layout) is [ucm/INTERFACES_S11.md](ucm/INTERFACES_S11.md). How to
train, resume and evaluate is in [README.md](README.md).

| Design part | Where | How it is implemented |
|---|---|---|
| Text encoder | `model/encoders.py` `ByteEncoder` | Raw UTF-8 bytes in fixed patches of P = 4 bytes (`bytes_to_patches`, pad byte 0). Byte embedding, a 1-D conv over the P bytes, then a linear map to D. |
| Physics encoder | `PhysicsEncoder` | Per-ball MLP over position, velocity, radius, mass and box features, then masked mean and max pooling. Permutation invariant; padded balls never change the output (tested). |
| Action encoder | `ActionEncoder` | MLP over the impulse (kg*m/s) and the target ball's features; index -1 means no action. |
| Fact encoder | `FactEncoder` | Linear map K -> D of a fact hypervector `bundle(bind(R_s,s), bind(R_r,r), bind(R_o,o))` from `ucm.hv`. A modality embedding (text, phys, fact) is added to every input. |
| Gated linear recurrence | `model/core.py` `RecurrentLevel`, `linear_scan` | `h_t = a_t*h_{t-1} + b_t*(W_x u_t)` with `a_t, b_t` computed from the input only, so a level is one diagonal linear recurrence. Training uses a chunked parallel scan (Hillis-Steele inside chunks of 64 steps, a sequential carry between chunks); inference uses `step`. Scan = sequential loop (atol 1e-5, T up to 1000, gradcheck), forward = repeated step, and forward over T = two chunks of T/2 with the carried state are all tested. |
| Columns and router | `ColumnRouter` | H = M*C units in M columns. Softmax over M, top-k kept and renormalised; active drive scaled by k*g_c, so the router gets gradient through the gate values. Inactive columns keep h and F bit-identical (tested). Switch-style balance loss `M * sum_c f_c P_c` per level. |
| Hierarchy | `PredictiveCore` | L levels. Top-down: `TD_l(h^l_{t-1})` predicts level l-1's state (level 0 predicts the encoded input). Bottom-up: level l+1 receives `[y^l ; err^l]`. Latent loss is MSE against stop-gradient targets. |
| Moment events | `PredictiveCore._surprise` | Per-column normalised RMS error above `moment_threshold` (0.5). Returned as a bool `[B,T,L,M]` tensor, counted in `logs/moments.jsonl`, logged per event in `SessionState.moment_log`. With `moment_gain > 0` (session or step mode) a moment boosts the plastic modulator; the default gain 0 keeps forward and step identical. |
| Memory read | `MemoryReader`, `MemoryBank` | At level L // 2: `q = W_q h` in K, top-k cosine over the bank keys (selection without gradient, the k similarities recomputed with gradient), softmax(sim / 0.1), weighted sum of unit-norm values, `W_o` back to H and added to the state. Gradient reaches W_q and W_o, never the stored codes (tested). The bank is a snapshot built through the public memory API, so the read gate of rule 2 holds for the model. Text and align streams read it; physics reads none. |
| Plastic layer | `PlasticLayer` | Per column `post = tanh((W_slow + F) pre)`, `F <- clip(lambda F + eta m_t post (x) pre)` with the Frobenius norm clipped to `plastic_bound`. `m_t` is the detached normalised surprise of the level. F lives in `CoreState` (per sequence), never in the parameters. `eta`, `lambda` are config values; `plastic_learnable` makes them parameters for the later hybrid rule. |
| Sessions | `model.SessionState` | Explicit session object: h and F persist across `step` and `read_text` calls until `reset()`. |
| Heads | `model/heads.py` | Next-patch bytes (P softmaxes over 256; "causal" mode also feeds byte j the target bytes before it), next latent per level, per-ball residual physics decoder in real units, value head in m, binding head with slots s, r1, r2, o in K. |
| Objective | `model/losses.py` | `byte_ce + 0.1 latent + 0.04 vc + phys + 0.1 value + bind + 0.01 bal` (weights are `ModelConfig.lambda_*`). VICReg-style variance/covariance term on y of every level and on x. Scans, losses, plastic update and memory similarity run in float32 inside fp16 autocast. |
| Reasoning loop | `reason.py` | Template "oracle" parse and learned parse (binding head + clean-up) reported apart. Memory entries: key `bundle(bind(R_s,s), bind(R_r,r))`, value = object code, evidence metadata as in S1.0. Hop by hop: read top-k by key, clean up the value against the entity codebook, chain relations. The checker accepts an entry only if key sim >= 0.8, value sim >= 0.8 and belief mean >= 0.6, and the chain is consistent; otherwise "unknown". The learned parse is part of the checker: every slot it uses must clean up above a threshold (default: the noise ceiling of random codes, `sqrt(2 ln n / K) + 4/sqrt(K)`; in the eval calibrated on training questions at a 1% false-accept rate of wrongly parsed slots) and beat the runner-up by `2/sqrt(K)`, else "unknown" (`below_tau_parse`); key similarity alone cannot catch a wrong subject, because the query is built from that subject. Parse similarities enter the confidence. Every answer has a JSON trace (entry ids, labels, sources, tiers, means, similarities, parse checks, which check decided). Edits and retractions act on the next answer without retraining. |
| Training | `train/` | Truncated BPTT with the detached state carried per stream, AdamW, warm-up then cosine, grad-norm clip, GradScaler under fp16. One mixed batch per step (text + physics + align). Split guard: heldout and adaptation facts never supervise the binding head or enter the bank; adaptation articles never enter the text stream; alignment sentences whose mentions are cut by `align_max_bytes` are dropped. Exact CPU resume (tested), also from a Ctrl-C checkpoint (taken at a step boundary) and from the emergency checkpoint of a crashed run (status `crashed`). Resuming from an older checkpoint needs `--branch` and goes to `branches/<NAME>`. |
| Evaluation | `eval/` | bpb with a byte-unigram baseline; QA {train, open_book memory} x {template, learned parse} x {1-hop, 2-hop, unknown}; physics rollouts vs constant-velocity and ballistic (simulator without contacts) baselines at horizons 1, 5, 10, 20, 25, 50; edit immediacy; adaptation (memory writes and a plastic session) and forgetting (reference QA scored against every true fact in the memory in use; val bpb after adaptation scored from the adaptation session's state); compute stats. Results go to `runs/<name>/eval/`. |

### QA metric definitions

* **Correct.** A gold-`unknown` item is correct when the reasoner abstains.
  Any other item is correct when the reasoner answers, the answer text
  matches a gold answer, and the answer came from the chain of the
  question's own subject. A matching answer reached from another subject
  (a learned parse that cleaned up to a different entity with the same
  object) is coincidental: it is reported as `n_coincidental` and never
  counted as correct.
* **Answerable / "should answer".** An item is answerable under an eval
  condition when it is answerable from the facts actually available to that
  condition: at least one complete support path is in that condition's
  memory (1-hop: a stored (s, p, o) for some gold o; 2-hop: a stored bridge
  x with (s, p1, x) and (x, p2, c) for some gold c). Items that are
  answerable "should answer"; gold-unknown and not answerable items "should
  abstain". The effective abstention precision and recall use this split.
  An answer supported by one complete chain therefore counts as a correct
  answer, not as a missed abstention, even when other bridges are heldout.

### Known limitations (S1.1)

* Only CPU smoke runs exist. Their numbers show that the pipeline runs end
  to end and are not results. The CUDA and fp16 paths are written to the
  contract but were not run in the development environment (no GPU).
* QA answers come from the associative memory. With the template parse they
  measure retrieval and the checker, not what the network learned; the
  network's part is the learned parse (binding head), which is weak after a
  smoke run. 2-hop learned parses depend on the `question2` align examples.
* The memory bank the core reads is a snapshot: it must be rebuilt after
  memory edits. Physics reads no memory.
* The plastic layer is a sequential loop over time (not scanned). By
  default F is a constant in backward (`plastic_grad_through_F` = False), so
  eta and lambda get no gradient even when learnable. `W_slow` starts at 0,
  so F stays 0 until `W_slow` moves.
* `moment_threshold` is a fixed 0.5. Early in training nearly every column
  is a moment; the rate only drops as predictions improve. In training,
  moments are logged only (`moment_gain` = 0); they change learning only in
  sessions with a positive gain.
* The ballistic baseline runs the real simulator without ball contacts, so
  it is exact until the first contact; it is an upper reference, not a
  learned model.
* The reasoner does not yet check answers with simulator rollouts or the
  core's predictions; that is S1.3.

## S1.2: the learning-rule study

S1.2 asks which learning rule should train the S1.1 network. The question,
the four arms, what is held equal, the metrics P1-P12, the statistics, the
gates, the hypotheses and the decision rule are pre-registered in
[experiments/s1/PREREG.md](experiments/s1/PREREG.md). This section says where
each part lives in the code and which points of the code read the
registered text in a particular way. How to run the study is in
[README.md](README.md#s12-learning-rule-study-prereg).

| Part | Where | How it is implemented |
|---|---|---|
| Arm A, backprop | `train/train_hybrid.py` `run_backprop("bp", ...)` | `train_bp.train` unchanged, wrapped only to record the running batch digest (gate G3), the rule fields and the dev label. Plastic layer off (`plastic_eta = 0`). |
| Arm B, predictive coding | `train/train_pc.py` | Value nodes per position: encoded input `x`, each level output `y^l`, readout `r`. The previous state (h, F, `TD_l(h_{t-1})`) is held at its forward value, so the energy needs no scan and no gradient crosses a time step. Energy = node errors (per sample, `1/n_s`) + the S1.1 head losses against clamped targets + the level-local S1.1 terms. Initial nodes are recomputed in float32 by the energy's own module functions. `n_inf` inference steps (per-position backtracking, every step `<= gamma_inf`) move the node tensors only (`torch.autograd.grad` with respect to the nodes); then each module's parameters get the gradient of their own terms, parents detached (checked with hooks in the tests). Float32 energies, no GradScaler. Test time: the plain forward. |
| Arm C, Forward-Forward | `train/train_ff.py` | Blocks: encoders + level 0, each further level (its router, `TD_l`, plastic `W_slow`, memory reader at `mem_level`), readout + heads. Goodness = mean of `z^2` over the units of the k active columns; `softplus(theta - G)` on positive steps, `softplus(G - theta)` on negative steps, plus the level-local S1.1 terms. Inputs of every block are detached and `h_{t-1}` comes from a no-grad scan. Negatives from the same batch (text: row derangement; physics: the same episode's obs at `t + delta`, delta in 2..5, past the window at `t - delta`, never a zero-padded ball; align: swapped fact code, scored against the clean fact steps only). The readout and heads train on detached level outputs. |
| Arm D, hybrid | `train/train_hybrid.py` `train` | Arm A's trainer with `plastic_eta` 0.05 / `plastic_lambda` 0.95 at init, `plastic_learnable` and `plastic_grad_through_F` on: eta and lambda (2 scalars per level) are learned by backprop through the F recurrence. F is carried, detached at the chunk boundary, and keeps learning online in every evaluation stream and session. |
| Shared rule loop | `train/local_rules.py` | `run_rule_training` is the `train_bp` loop (data, split guard, AdamW over `parameter_groups`, schedule, clip, checkpoints, exact resume, branches, Ctrl-C and crash handling) with the update computed by a rule step function. Also the HARD RULE guard, parameter owners and the batch digest. |
| Harness | `experiments_s1.py` | Refuses what the HARD RULE forbids before anything is written; plans the (arm, seed) runs in the registered order; checks that only the allowed fields differ (`check_budgets`); trains with resume, the divergence rule and the wall-clock cap; evaluates with `ucm.eval.run` (per-item capture) plus the adaptation protocol of PREREG section 3.4; writes `results.tsv`, `items.tsv`, `gates.tsv`, `compute.tsv`, and, once every gate is closed, `stats.tsv`, `secondary.tsv` and `decision.json`. |
| GPU scripts | `scripts/run_s1_gpu.sh`, `scripts/run_s1_gpu.ps1`, `scripts/runpod_s1.sh` | venv, CUDA torch, tests, data, then the harness; idempotent and resumable. `runpod_s1.sh` runs the Amendment 1 phases on RunPod. |

**HARD RULE in code.** Without `--study` the harness and every trainer
refuse the `s1` preset, a model config equal to it, the study seeds 101-103
and any seed below 900, and the harness refuses an output directory whose
name does not start with `dev-`. `--study` needs `--config s1`, seeds
exactly 101-103, all four arms, `--device cuda`, `experiments/s1/FREEZE.md`
committed and unmodified (with both hashes and valid arm parameters), the
study data matching it, an `--out` that is a new subdirectory of
`experiments/s1/results/`, and a clean git tree; a later invocation on the
same `--out` is refused when FREEZE.md has changed. Every dev output that
holds dev numbers carries the label "dev/smoke, not study"; study outputs
do not. The one exception is `--plan-only`, which accepts `--config s1`
without `--study` because it only prints the budget and config hashes for
FREEZE.md; it trains, evaluates and writes nothing. Amendment 1 adds the
timing probe (`--timing-probe`, `ucm/probe.py`) as the second exception: it
times the `s1` model on dev seed 900 into a `dev-probe-*` directory and
records only seconds per step and peak memory.

### Amendment 1: the 60 USD RunPod plan (registered before any study run)

PREREG.md's Amendment 1 (2026-12-14, before any study run, any `s1` timing
and any tuning run) fits the full study (four arms, three seeds, all twelve
metrics, unchanged statistics and decision rule) into an owner budget of
60 USD on one rented GPU type. In the code:

| Part | Where | What |
|---|---|---|
| Steps | `experiments_s1.check_frozen_budget`, `budget.check_steps` | FREEZE.md must give `"steps"` (multiple of 1,000, 10,000 to 50,000; 20,000 unless the budget rule lowered it), `"gpu"`, `"usd_per_hour"` and `"projection"`. The schedule follows the step count (`train_bp.lr_factor`: 1,000 warm-up steps, cosine over the rest). |
| Timing probe | `probe.py` | Its own loop around each arm's real step function (`experiments_s1.STEP_FNS`), so no trainer log, checkpoint or loss is ever written; B timed at `n_inf` 4, 8 and 16; `s1` exactly 150 steps (30 warm-up). Batches from the dev data only; the memory bank is padded with random bipolar entries to the study bank size (training-fact count from the study manifest, else 100,000), since the bank size sets part of the cost. |
| Budget plan and ledger | `budget.py` | `plan`: `spent + 1.15 x (tuning + price x (training + 12 x 1 h evaluation allowance))`, steps reduced equally to `floor(fit / 1000) * 1000` (at least 10,000), GPU type with the lowest projected total. `ledger`: start / heartbeat / stop records per phase on the volume. |
| Pause rule | `experiments_s1.budget_gate` | Before each study run: ledger spend + 1.15 x the remaining cost (measured speed and evaluation time where they exist); over the budget, exit code 3 at that run boundary until `--budget-usd` is raised or `--accept-overrun` is given. FREEZE.md's projection must carry the registered 60 USD and 15% reserve. The manifest's `budget_events` keeps the registered budget, every invocation's settings, every pause and the K1 check across resumes. |
| Contingency K1 | `experiments_s1.k1_watch`, `budget.k1_decision` | A watcher thread reads A101's train log (step and elapsed_s only); at step 1,500 it applies K1 time (72 h / 48 h) and K1 money (running projection, A1.4 step rule), both with the 10,000 floor; if either fires it stops the run like the wall-clock cap (SIGINT, checkpoint at the next step boundary), records `k1` in the manifest and the harness exits with code 4. |
| One GPU type | `experiments_s1.check_study_gpu` | The study refuses a GPU whose name differs from FREEZE.md's `"gpu"`, and a resumed study on another GPU than it started on. |
| Tuning | `tune.py`, harness `--train-only` | The registered grids and selection; the fixed reduced grid (level indices with an even sum: B and C 6 configurations, A and D unchanged) when the full grid projects over 8 USD. A finished tuning run keeps only `last.pt`. |
| RunPod | `scripts/runpod_s1.sh`, `experiments/s1/RUNPOD.md` | Phases setup, probe, push-probe, plan, tune, push-tune, study, push-results, status; one cu128 venv; Community pod volume disk or Secure network volume; probes and ledgers of separate pods meet through the `s1-probes-<tag>` branch; the study pushes its small results after every run (`--after-run-cmd`). Clones use no credential; pushes go through a separate temporary clone with a git credential helper that reads `GITHUB_TOKEN` from the environment, answers only https://github.com, and replaces inherited helpers; other remotes are refused. |

### Amendment 2: the local RTX 2060 Super and contingency K2 (registered before any study run)

PREREG.md's Amendment 2 (2026-12-16) allows the owner's RTX 2060 Super under
WSL2 as the one GPU type of the study (price = electricity; time, the cap and
K1 bind) and makes K2 concrete:

| Part | Where | What |
|---|---|---|
| Micro-batching (K2) | `train/micro.py`, `model/losses.py` (`_SPLIT` hook) | The batch is split by rows into 2, 4 or 8 equal micro-batches with their carried state. A gradient-free first pass collects whole-batch loss statistics (counts, column fractions, float64 sums of z and z z^T for vc); the second pass divides by whole-batch counts and evaluates vc on the whole-batch covariance with the other micro-batches as constants, so the summed gradients equal the full-batch gradient (A, C, D) up to rounding. FF negatives come from the full batch. PC runs inference in lock step (whole-batch vc/bal statistics each iteration, whole-batch `n_s` and head denominators); per-position backtracking decisions are unchanged. Log-step diagnostics (PREREG 3.5) come from one gradient-free forward pass of the whole batch (`full_batch_diagnostics`), so they equal those of one micro-batch. Trainers: `train_bp.train(micro_batches=)`, `local_rules.run_rule_training(micro_batches=)`; harness `RunPlan.micro_batches`, `step_fn_for`. |
| K2 in a study | `experiments_s1.check_frozen_micro_batches` | FREEZE.md `"micro_batches": {"A".."D": 1, 2, 4 or 8}` (missing: all 1), used for all seeds of an arm; `--micro-batches ARM=N` is development only. A CUDA out-of-memory stop is resumable (`OutOfMemoryStop`), not a crash under the divergence rule; a recurring one goes to the owner (no mid-study count change). The open training segment is written to `harness.json` every 60 s (`segment_heartbeat`) and closed as "killed" on resume (`close_open_segment`), so a reboot does not drop time from the cap, `W_A` or `train_wall_s`. |
| Probe and plan | `probe.fit_micro_batches`, `budget.micro_batches_of` | On out-of-memory, or peak reserved memory above 90% of the GPU, the probe retries at 2, 4, 8; the plan uses the s/step at the fitting count and puts the counts in the FREEZE fragment. A variant that ran but stayed above the headroom is `headroom_exceeded` (not out of memory, never K3; the plan warns, the owner decides); `out_of_memory` is only CUDA OOM at every count. The plan warns when A101 projects over 72 h (K1 time). |
| Local script | `scripts/local_s1.sh` (`runpod_s1.sh` with `UCM_LOCAL=1`), `experiments/s1/LOCAL_WSL.md` | Workspace `~/ucm-s1`; `/usr/lib/wsl/lib` on PATH; refuses `/mnt/<drive>`; setup builds the venv, then checks that torch sees the GPU, lists its `sm_XY` and runs an fp16 matmul (fix: `UCM_CUDA_TAG=cu126`) before tests and downloads; plan uses this machine's probe at its electricity price. The price and the PyTorch build that passed the GPU check are remembered in `state/`; probe, tune and study repeat the GPU check; under WSL the disk checks also look at the Windows drive (`/mnt/c` or `UCM_WSL_HOST_DRIVE`). |

Readings to disclose: the probe draws its batches from the dev data and
pads the memory bank to the study size (A1.2); the evaluation allowance of 1 h per run
is a fixed estimate until measured study evaluations replace it; the
"median" of a two-value list in the tuning fallback is the smaller value.

### Amendment 3: int8 memory bank (registered before any study run)

PREREG.md's Amendment 3 (2026-12-17) changes how the bank's numbers are
stored, never what they are:

| Part | Where | What |
|---|---|---|
| Compact bank | `model/core.py` (`MemoryBank`, `_UnitRows`, `MemoryReader.forward`) | A bank whose keys and values are all exactly +1/-1 stores them as int8 (`compact`); else float32 as before. The reader's per-device view keeps the int8 codes, float32 row norms (computed from the float32 rows as before) and ids, and rebuilds each 4096-row scoring chunk and the k gathered rows as `codes.float() / norms`: element for element the cached `k / k.norm().clamp_min(1e-8)` rows of before, so sims, top-k, ids, weights, reads and gradients are `torch.equal` (tested against a verbatim copy of the old code, and 3 training steps of every arm). `keys` / `values` give float32 copies for small uses. |
| Host RAM | `memory.py`, `hv.py`, `reason.py`, `eval/run.py`, `train_bp.build_training_bank`, `MemoryBank.from_memory` | Bipolar `AssociativeMemory`: packed bit rows only, decoded exactly (`hv.unpack_bits` / `unpack_row`); in-RAM memories keep entry metadata in the RAM dict only (their sqlite `entries` rows were never read); source-pointer strings interned. A +1/-1 query at K a power of 4 (the reasoner's key codes and value clean-ups at K = 1024) has exact scores, so `read` and the clean-up score it in blocks of 16,384 rows (`hv.exact_bipolar_scores`, `SCORE_BLOCK_ROWS`): bit-identical, no float32 copy of the pool or entity matrix. Any other query (learned-parse slot codes; `tiny`/`smoke` K) keeps the single float32 product, normalised in place (one copy instead of two; a product of pieces would differ in the last bits). Codebooks cache packed bits; reasoners share one `hv.PackedCodes` entity matrix. Eval fact files are streamed (`reason.iter_facts_jsonl`); the training bank drops its fact rows before `from_memory`, which fills one preallocated int8 tensor per table. Same entries, order, ids, filters, scores and answers (tests in `tests/test_compact_bank.py`). The align stream (`AlignmentLoader`, every arm) keeps no float32 cache of drawn codes: `Codebook.get_many` decodes each batch's codes from the packed bits, the same batches (`test_align_batches_equal_the_old_cached_batches_without_a_float_code_cache`). Measured host RAM (dev CPU, dev/smoke, not study; at 400,000 bank entries or fewer, extrapolated linearly to 944,173; CUDA runtime and model not included): training (bank build plus 24,000 align batches) 1.89 GiB at 398,706 entries, about 4.5 GiB at the study size, flat after the bank (the old align cache grew 0.70 GiB in the same run); evaluation maximum in the adaptation protocol (learned-parse slot check and calibration batch next to the train and adaptation memories) 3.30 GiB at 400,000 entries, about 7.8 GiB at the study size (open-book steps 3.05 GiB, about 7.2 GiB); the code before: 1.88 GiB against 0.49 GiB at 30,000 entries. |
| Probe | `probe.pad_bank`, `probe.json` | Padding drawn in int8 blocks (no int64/float temporaries; other random values than before, timings only); `bank_device_mb`, `bank_compact`, `host_peak_rss_mb` per variant. |
| Local RAM check | `scripts/runpod_s1.sh` (`check_ram`), LOCAL_WSL.md 1.6 | Local setup and probe warn when `MemTotal` is below 95% of the need (`UCM_RAM_NEED_GB`, default 10, in GiB: 7.8 GiB measured and extrapolated plus 1.5 GiB for the CUDA runtime and model, rounded up). |

### Amendment 4: no limits on the local path, fp16 pre-search (registered before any study run)

PREREG.md's Amendment 4 (2026-12-19), two owner decisions after the first
probe on the RTX 2060 Super (A 5.6 s/step, B 44 to 76 s/step):

| Part | Where | What |
|---|---|---|
| Local path without limits | `experiments_s1.check_frozen_local_limits`, `run_experiment`, `budget_gate(local=)` | FREEZE.md `"local_limits": "none"`, valid only when `"gpu"` is the RTX 2060 Super (`budget.is_local_gpu`); with it the study gets no wall-clock cap (`cap_s` None), no K1 watcher and no budget pause (the gate logs the electricity spend and the hours left and never returns a pause); the manifest records `"limits"` and the `budget_events` carry `"local_limits": "none"`. Without it everything is as in Amendments 1 and 2. |
| Local plan and status | `budget.plan(local=True)` (`plan --local`), `study_durations`, `format_local_plan`, `ledger report` | The registered 20,000 steps whatever the projection, the full tuning grid, projected hours per run, per arm and for the study, the fragment's `"local_limits": "none"`; `status` prints the hours and days left and the spend, no budget comparison and no exit code 5. `local_s1.sh` passes `--local` to every plan. |
| fp16 pre-search | `model/core.py` (`MemoryReader._presearch_select`, `presearch_scores`, `fp32_accumulation`, `_UnitRows.key_rows16`), `ModelConfig.memory_presearch[_m]` | On CUDA: fp16 unit keys (int8 code x fp16 1/norm, exactly +-1/32 at K = 1024) and queries, `torch.mm(..., out_dtype=torch.float32)` (else fp16 output) with reduced-precision reductions and fp16 accumulation switched off for the product, blocks of `256 MB / (4 n)` rows, a running top M = 64; then exact float32 rescoring of the candidates with the reader's element-wise formula in query chunks of 64 MB, a stable descending sort so ties go to the lower row (lower entry id), and the unchanged gradient path from the selected rows. The fp16 stage breaks ties the same way: each block keeps its top M of the order (score descending, row ascending) (`_top_m_lowest_rows`: `torch.topk`, then a stable sort only for the queries whose M-th score is shared by more entries than were kept) and the merge sorts the candidates by row and then stably by score (`_merge_lowest_rows`), so a group of equal keys larger than M or spread over blocks keeps its lowest rows (given bit-equal fp16 scores for equal keys; `bench-read` checks it on the GPU). The fp16 GEMM mode (`out_dtype` or `fp16_out`) is decided once by an 8 x 8 capability check (`presearch_gemm_mode`), so an out-of-memory error is raised and never switches the mode; `presearch_read_mode` records it in probe.json (`"memory_read"`) and in every run manifest (`env.memory_read`). `ModelConfig.validate` refuses a mismatched pair ("fp16" with M 0, "off" with M > 0). CPU and "off" run the exact loop of before (Amendment 3 tests unchanged; `presearch_cpu` forces the path on CPU for tests and measurements only). |
| Measurement and benchmark | `scripts/bench_memory_read.py`, `local_s1.sh bench-read`, `tests/test_presearch.py` | Mismatch per M (id set, beyond exact ties, pre-search miss, largest difference of r, float64 cosine gaps) and timings of forward + backward; synthetic int8 banks built on the device (optionally with copied keys, `--dup-frac`, and planted groups of equal keys larger than M, `--dup-group`) or the small dev data's bank (refuses data without `small: true`); the largest equal-key group of the bank against M and the tie rule (the pre-search reads the lowest ids of a group; `tie_rule`, `tie_rule_ok`). |
| Probe read mode | `probe.json` `"memory_read"`, `budget.probe_read_mode_issue` | The read mode each config timed; `plan --local` refuses a probe without it or with another mode than the `s1` preset's (one made before Amendment 4 timed the exact scoring), the RunPod plan prints a WARNING. |
| Probe progress | `probe.time_variant(progress=)` | A line every 10 steps (step, elapsed, s/step so far). |
| Driver check | `runpod_s1.sh check_driver` | Reads both `CUDA Version: X.Y` and the newer `CUDA UMD Version: X.Y` header. |

### Amendment 5: arm B reuses its memory candidates within a training step (registered before any study run)

PREREG.md's Amendment 5 (2026-12-21), an owner decision after the probe with Amendment 4 (A 4.3514 s/step, B
31.4488 and 53.7082 s/step at 4 and 8 inference iterations): B's energy read the whole memory at every
evaluation (at `n_inf` = 8, 19 full searches per memory stream and step).

| Part | Where | What |
|---|---|---|
| Candidates | `model/core.py` (`MemoryReader.candidates`, `candidate_m`, `CANDIDATES_FALLBACK_M`, `_presearch_top_m`, `_exact_top_m`, `_rescore_top_k`) | Bank rows `[..., Mc]` (ascending), `Mc = min(M, len(bank))`: the Amendment 4 fp16 top M where a read uses the pre-search (CUDA; `presearch_cpu` in tests), else the exact float32 top M by the exact path's scores (M = `memory_presearch_m`, or 64 when the pre-search is off); ties to the lower row in every chunk and merge. No gradient, autocast off, the same unit queries as `forward`. `_presearch_select` is now `_rescore_top_k(_presearch_top_m(...))`, the same code (Amendment 4 tests unchanged). |
| Read with candidates | `MemoryReader.forward(h, bank, candidates=None)` | Given candidates, the selection is `_rescore_top_k` of those rows (exact float32 element-wise scores, stable sort, ties to the lower entry id), then the unchanged path (`_read_selected`: similarities with gradient, softmax, values, r, ids, top_sim). None = the full search, bit for bit as before. |
| B's training step | `train/train_pc.py` (`PCStream.cand`/`cand_on`, `stream_read`, `level_mu(read=)`, `chained_nodes`, `pc_forward(memory_candidates=True)`, `pc_train_step`), `train/micro.py` (`pc_micro_step`) | `chained_nodes` computes the candidates from the float32 forward-value query at `mem_level` (its read is the first of the energy path) and reads with them; every `energy_terms` read of the step (inference, backtracking checks, weight energy; K2's whole-batch statistics passes) uses them. `core_forward_pc` (held state, carried state, moments; fp16 under `--amp`) keeps the full search. K2: each micro-batch computes the candidates of its own rows. `memory_candidates=False` = the full search at every read (tests, measurement). |
| Drift monitor | `CandidateDriftMonitor`, `monitor_streams`, `drift_record` (`train_pc`); `MemoryReader.candidate_drift`; `local_rules.memory_candidates_record` | On log steps (`with_diagnostics`), every candidate read of every memory stream also runs a full search with the same tie rule at the same query (no gradient, no RNG, nothing written): per read the positions, "outside" (the full top k not inside the cached candidates) and "ids_differ" (another selected set). `extra["memory_candidates"]` in `logs/train.jsonl` (per stream, per read, totals), and the manifest's `memory_candidates` (M, selection, counts per log step and totals; a resume keeps the log steps up to its checkpoint, rebuilt from `logs/train.jsonl` too, `local_rules.candidate_log_steps`, so a segment killed before its last manifest write loses none). Under K2 the "collect" passes are monitored too (`3 n_inf + 2` reads per stream and micro-batch, each micro-batch's list in its call order, joined one after the other). Monitoring only: tested bit-identical with and without it. |
| Probe marker | `probe.json` `"memory_candidates"` (`model/config.py` `candidate_read_mode`), `budget.probe_read_mode_issue` | `{"amendment": 5, "m": M}` per config; `plan --local` refuses a probe without it (made with Amendment 4's code: B timed with a full search at every read), the RunPod plan prints a WARNING. |
| Measurement | `scripts/pc_candidate_drift.py`, `tests/test_pc_candidates.py` | Dev runs (tiny/smoke, seeds >= 900, `runs/dev-*`, refuses s1 and `--study`): per step the full-search step, the candidate step (trained on) and the monitored step (checked equal to it); drift per read, largest |r| difference, loss and gradient differences (relative L2, cosine, after the clip), seconds of both; options `--presearch-cpu`, `--presearch-m`, `--init-ckpt`, `--extra-entries` (<= 200,000 synthetic entries). |

### Amendment 6: arm D recomputes its plastic loop during backward (registered before any study run)

PREREG.md's Amendment 6 (2026-12-24), an owner decision after the probe with Amendment 5 on the 8 GB RTX 2060
Super: D took 101.95 s/step with a peak of 14868 MB at 1 micro-batch, 41.21 s/step with 8750 MB at 2, and was
still being timed at 4 (23.60 s/step in warm-up). With `plastic_grad_through_F` the plastic loop over T ran
through autograd and stored every F_t `[B, M, C, C]` and the intermediates of every F update.

| Part | Where | What |
|---|---|---|
| Segmented recompute | `model/core.py` `PlasticLayer.forward`, `PlasticLayer._steps` | Only with `plastic_grad_through_F` and `torch.is_grad_enabled()`: the loop in segments of S steps under `torch.utils.checkpoint.checkpoint(use_reentrant=False, preserve_rng_state=False)`; backward keeps each segment's starting F, its inputs and outputs, and recomputes the segment with `_steps` (the same `step` calls in the same order as the full loop). No-grad passes, `step` / session mode and the `_PlasticFn` path of `plastic_grad_through_F = False` (arms A, B, C; K3) are untouched. CPU: forward values and every gradient bit-identical to the full loop. |
| The setting S | `model/config.py` `PLASTIC_CHECKPOINT_SEGMENT` (16), `plastic_checkpoint_mode`, `plastic_checkpoint_segment` (context manager) | A module setting read at call time, not a `ModelConfig` field: in no config, config hash (tested against the hashes recorded before) or checkpoint, like the K2 micro-batch count. 0 = the full-storage loop (tests). Kept in `config.py` (no torch) so `ucm.budget` can check probe.json with the system Python. Recorded as `"plastic_checkpoint"` in the trainer manifest (`train_bp.train`, with `"applies"`) and the results manifest. |
| D-only re-time | `probe.run_probe(arms=["D"])`, `probe.retime_base`, `probe._retime`; `experiments_s1 --timing-probe --arms D`; `runpod_s1.sh`/`local_s1.sh probe --arms D` | Times D's variant of every config again (same refusals: 150/30 for s1, dev data, seed >= 900, `dev-probe-*`, no `--study`) and merges it into the existing probe.json, keeping every other record; refuses without a probe.json, without Amendment 5's `"memory_candidates"`, with another GPU, seed, steps or warm-up, under other conditions (`probe.retime_conditions`: device, amp, dev data manifest hash, study fact count and source; recorded in the `"retimed"` note), or without the configs. Writes `"plastic_checkpoint"` (and a `"retimed"` note) only when every config is done. A full probe writes the marker too. |
| Probe marker | `probe.json` `"plastic_checkpoint"` = `{config: {"amendment": 6, "segment": S}}`, `budget.probe_read_mode_issue`, `budget.plan_read_mode_issue` | `plan --local` refuses a probe without it or with another S and names `bash $L probe --arms D`; the RunPod plan prints a WARNING. Before tuning the `smoke` record is checked too (the tuning projection reads smoke's timings), so a probe re-timed for `s1` alone is refused / flagged. |
| Tests | `tests/test_plastic_checkpoint.py` | Bit-identity (layer; whole D step with T = 37 and 20; carried F; 2 micro-batches; 4 trainer steps incl. optimizer state), a mutation of the recompute caught, saved-tensor bytes (`saved_tensors_hooks`) far below the full loop and the dev measurement at smoke and s1 shapes, spies (no checkpoint in no-grad, step mode, arms A/B/C), config hashes, resume of a pre-amendment run, probe merge and refusals, plan refusal/warning, script dry run. |

### Readings of the registered text (disclose in REPORT.md)

PREREG.md is not registered yet (its registering commit has not happened).
Where the text was wrong or ambiguous it was fixed in PREREG.md itself and
listed in its section "Changes made before registration": PC step control,
the PC energy scale, PC precision under fp16, the compute units of B and D,
the FF align positives, the FF negative recipe, the diverged-run rule, the
gate and guard checks, and the dev labels. What remains:

1. **Not automated** (done by hand and reported): contingencies K1 and K2,
   the equal-wall-clock analysis (section 3.5), the tie-breaks of the
   decision rule's step 4 (section 8.2), and `REPORT.md`.
2. **Registration state.** PREREG.md says it is registered by the commit
   that adds it. It is still untracked in git, and FREEZE.md does not exist
   yet. Commit PREREG.md first, then tune, then write and commit FREEZE.md.
3. **Physics PC credit (observation, dev/smoke, not study).** On the
   `tiny` preset with synthetic data, the PC weight gradient of the text
   and align streams points like the time-local backprop gradient of the
   same energy after 300 inference steps (cosine above 0.9 for the input,
   both levels and the readout; tested). The physics stream converges much
   more slowly: after 1,000 steps the cosine was about 0.36 for the input,
   0.42 for level 0 and 0.84 for level 1. At the registered `n_inf` of 4 to
   16 the physics updates of B below the readout are therefore far from
   that gradient. This is a property of the registered rule, not a code
   change; it is disclosed here for REPORT.md.

### Review fixes made before registration (dev/smoke, not study)

* Arm B builds its initial nodes from the energy's own float32 module
  functions (`train_pc.chained_nodes`), so under fp16 autocast the initial
  node errors are ~0 instead of fp16 rounding noise (tested with CPU
  fp16/bf16 autocast standing in for CUDA).
* A credit-assignment test for B: near the inference equilibrium the PC
  weight gradient of every owner points like the time-local backprop
  gradient, and the level and input gradients depend on the clamped
  targets. It catches a rule in which only the readout takes the inferred
  value.
* Arm C scores the align FF term on fact steps only (clean vs swapped), and
  its physics negatives never hold a zero-padded ball (fallback: the same
  episode's obs at `t - delta`, then a row with the same ball mask).
* Harness: the study `--out` must be a new subdirectory of
  `experiments/s1/results/` without tracked files; FREEZE.md must be
  tracked and unmodified (`git ls-files --error-unmatch`, `git diff
  --quiet HEAD`), at its registered path (`--freeze` is refused otherwise);
  FREEZE.md must hold both hashes, an explicit `lr` per arm and complete B
  and C rule configs on the section 9 grids; the data manifest
  (`small: false`, `leakage_ok: true`, sha256) and the planned shared
  config are checked before anything is written; G1 and G2 are open
  without the FREEZE.md value. The wall-clock cap takes `W_A` from A on
  the first seed whatever its status. A diverged run is evaluated at its
  newest checkpoint whose evaluation is finite. compute.tsv reports B's
  units as the code runs them and D's plastic-update share. Every dev
  output holding dev numbers carries the label.
* GPU scripts: the venv is pinned to one torch wheel index (a different
  one reinstalls torch with `--force-reinstall`), a venv without a working
  pip is recreated, and relative `UCM_VENV` / `UCM_DATA` (`-Venv` /
  `-Data`) are resolved against the caller's directory.

### Integration fixes made in an earlier pass (before the first dev/smoke run)

* The harness removed the model field `plastic` (whether the layer exists)
  from the shared config of gate G2 and from the budget check, although it
  is not an arm-specific field of PREREG section 2. It now stays in both.
  It is True in every arm, so no run changes; the shared config hash does.
* `peak_mem_mb` of arms B and C was the peak of the last resumed segment
  only. It is now the maximum over every segment of the run, as PREREG
  section 3.3 asks ("over the whole training run"). Arms A and D already
  did this.
* A study re-invocation on an existing `--out` is refused when the sha256
  of FREEZE.md differs from the one recorded when the study started.

### Known limitations (S1.2)

* Only CPU dev/smoke runs exist. Their numbers show that the four arms and
  the harness run end to end, and are not results. The CUDA and fp16 paths
  of the rules were written to the contract but not run in the development
  environment (no GPU).
* No `s1` timing exists (HARD RULE), so the study's wall-clock is only
  estimated (README). On the RunPod path the wall-clock cap and contingency
  K1 bound it; on the local path (Amendment 4) nothing bounds it: every run
  trains its full steps.
* With one dev seed the bootstrap draws only that seed; the dev
  `stats.tsv` checks the plumbing, not the statistics.
* In the integration dev/smoke run (`runs/dev-s1_smoke`, smoke preset,
  seed 901, 200 steps; dev/smoke, not study) every gate closed, but the
  learned parse abstained on every answerable question in all four arms,
  so P2, P10 and P12 were identical across arms. Whether the learned-parse
  metrics separate the arms at `s1` scale is open; the tuning runs (3,000
  smoke steps) are the first place to check it.
* After the review fixes the dev/smoke run was repeated (`runs/dev-s1_smoke2`,
  smoke preset, seed 901, 200 steps, CPU; dev/smoke, not study): every gate
  closed, every output that holds dev numbers carries the label, and
  `compute.tsv` gives B 37 units (`5 + 4 x 8`) and D 3.014. It took 38
  minutes, with other jobs sharing the 4 CPUs.
