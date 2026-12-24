# S1 pre-registration: which learning rule should train the unified network?

**Status.** This file was written before any Stage 1.2 comparison code existed.
At that point there were no implementations of arms B, C or D, no comparison
harness and no statistics script. The backprop trainer of S1.1
(`ucm/train/train_bp.py`) was the only learning rule in the repository. No run
of any kind had used the `s1` preset or a study seed (§5). The file is
registered by the commit that adds it. That commit's git sha is quoted in
`FREEZE.md` (§9) and in every study run's manifest. Any later change is listed
under "Deviations" in the results' `REPORT.md` (§12). Edits made after the
first draft and before registration are listed at the end of this file
("Changes made before registration").

> **HARD RULE.** The study seeds are fixed in §5 of this file. No comparison
> is ever run on a study seed or with the study config (`s1`) before the
> study itself. Development and smoke runs use only the `smoke` or `tiny`
> presets and only dev seeds (>= 900). Every one of their outputs is labelled
> **"dev/smoke, not study"**.
>
> *Exception added by Amendment 1 (end of this file):* the timing probe runs
> the `s1` model on dev seed 900, before tuning, for exactly 150 steps, and
> records only seconds per step and peak memory (no loss, no evaluation). It
> draws its batches from the dev data only; of the study data it reads only
> the count of training facts in `manifest.json`. Its outputs are labelled
> **"timing probe, not study"**.
>
> *Amendment 2 (end of this file):* the same probe may run on the owner's RTX 2060 Super (WSL2), and an arm that runs out of memory is timed again with 2, 4 and 8 micro-batches (contingency K2); still timings and memory only.
>
> *Amendment 3 (end of this file):* the memory bank stores its +1/-1 codes as int8 and rebuilds them exactly, so reads, losses and gradients are bit-identical and the study bank fits the 8 GB GPU; nothing else changes.

## 1. Question

Stage 1 trains one network that is not a transformer (`ucm`, S1.1). It has
byte patches, a predictive core of gated linear recurrences with routed
columns, a plastic layer, a memory reader and heads. The question is:

1. Given the **same architecture, data and number of training examples**,
   does a local learning rule do better than backpropagation on the Stage 1
   metrics? The local rules are predictive coding and Forward-Forward.
2. Does online Hebbian plasticity during adaptation and evaluation help,
   on top of backprop-trained slow weights?
3. For each decision layer (§8), which rule carries into Stage 2?

## 2. Arms

There are four arms. They differ only in how the update of each parameter is
computed, plus the plastic-layer settings and tuned hyperparameters listed in
the last table of this section.

| Arm | Rule | Slow weights (encoders, core levels, router, memory reader `W_q`/`W_o`, readout, heads) | Plastic layer |
|---|---|---|---|
| A | backpropagation | Gradient of the S1.1 objective (`ucm/model/losses.py`), backpropagated through the whole network and through time inside each truncated-BPTT chunk. This is `ucm/train/train_bp.py` unchanged. | Off: `plastic_eta = 0`, so F stays 0 and the layer computes `tanh(W_slow pre)` |
| B | predictive coding (PC), local | Iterative inference of latent states, then weight updates from local prediction errors only (details below) | Off, as in A |
| C | Forward-Forward (FF), local | Per-block goodness on positive vs negative data, with local updates per block (details below) | Off, as in A |
| D | hybrid | Exactly as A | On during training, adaptation and evaluation: `plastic_eta` 0.05 and `plastic_lambda` 0.95 at init, `plastic_learnable = True`, `plastic_grad_through_F = True`, so eta and lambda are learned by backprop through the F recurrence |

**Locality.** "Local" means the following in B and C:
- The update of a module's parameters uses only quantities at that module:
  its inputs, its output node, and the prediction error at that node.
- Autograd may run *inside* one module's computation for one time step.
  Examples are the gate MLP of a level, or from a head's loss to that head's
  weights.
- No gradient crosses a node boundary between modules.
- No gradient crosses a time step. The previous state `h_{t-1}` enters
  step t as a constant.
- A and D keep full BPTT inside a chunk. That difference is part of the rule
  being compared, not something to correct for (§11).

**B: predictive coding.** B is discriminative PC on the same forward graph.
- **Value nodes.** For every position t of a chunk, these are:
  - the encoded input `x_t` (encoder output plus modality embedding);
  - the output `y^l_t` of each level l;
  - the readout `r_t`.

  Every other quantity is recomputed from the current node values inside the
  module that uses it. That includes the errors `err^l`, gates, router
  weights and the memory read.
- **Energy.** Per stream s (text, physics, align), with `n_s` the unit
  over which that stream's S1.1 head loss averages (positions `B x T` for
  text, valid steps for physics, rows `B` for align):
  - Each node contributes `1/n_s * sum_{valid t} 1/2 ||v_n,t - f_n(parents_n,t)||^2`.
    Here `f_n` is the module that produces the node in the forward pass,
    applied to its parents' current values. Dividing by `n_s` puts the node
    errors on the per-sample scale of the head losses, so the clamped
    targets keep their S1.1 weight (a plain sum over nodes would weight them
    by about `1/(B T)` against the node errors).
  - Each head adds its S1.1 output loss against the clamped target, with the
    S1.1 weights `lambda_*`. The output losses are byte CE, physics obs MSE,
    value MSE and binding cosine.
  - Each level adds its already-local S1.1 terms, again with the S1.1
    weights: next-latent MSE of its own `TD_l`, vc on its own y, and router
    balance (divided by the number of streams, as in S1.1).
  - At the forward values every node error is zero and E equals the S1.1
    objective.
- **Inference.**
  - Nodes start at the forward-pass values, computed in float32 by the same
    module functions `f_n` the energy uses (with the held previous-step
    state), so every node error starts at zero also when the forward pass
    runs under fp16 autocast.
  - Then `n_inf` steps run, jointly and in parallel over all positions of
    the chunk. Each step is `v <- v - gamma_p * n_s * dE/dv` for every node
    of position p (the factor `n_s` makes the step per sample: each node has
    unit curvature in its own error).
  - **Step control (registered: per-position backtracking).** Every
    position starts with `gamma_p = gamma_inf`. A step is checked per
    position: when it would raise that position's energy (its node and head
    terms), it is not applied there and `gamma_p` is halved for the rest of
    the window. So every step uses `gamma_p <= gamma_inf`. The energy is a
    sum of per-position energies because the previous state is held (only
    the batch statistics of vc and balance couple positions). Reason: the
    two LayerNorms of a level make the curvature of E large where the
    activity is small, and the plain fixed step `gamma_inf * n_s * dE/dv`
    raises the energy at the grid values 0.05 and 0.2. The fixed step stays
    available as `step_control = "fixed"`; the study uses
    `step_control = "backtrack"`, a fixed setting that is not tuned.
  - During inference the previous-step state of each position (`h_{t-1}`,
    the fast weights and `TD_l(h_{t-1})`) is held at its forward-pass value.
  - `dE/dv` may use the vector-Jacobian product of the modules that take v
    as a parent. This is the standard PC inference dynamics and is local in
    the network graph.
- **Weight update.** After inference, each module's parameters get the
  gradient of only their own energy term, with the parents detached. That
  gradient goes to the shared optimizer (below).
- **Test time.** No target is clamped, so the forward-pass values are the
  equilibrium. B therefore runs the same forward pass as A at evaluation.
- **Precision.** Inference, energies and weight gradients run in float32
  (autocast off). Under `amp` only the forward pass that gives the held
  previous-step state runs under fp16 autocast. B uses no GradScaler: it has
  no fp16 gradient to scale.

**C: Forward-Forward.** The network is cut into blocks, and gradient never
crosses a block boundary or a time step.
- **Blocks.**
  - Block 0: all encoders, the modality embedding and level 0.
  - Block l: level l, including its router, `TD_l`, its plastic `W_slow`
    and, at `mem_level`, the memory reader.
  - Readout block: the readout and all heads.
- **Goodness** of level l at step t:
  `G^l_t = mean over the units of the k active columns of (z^l_t)^2`.
  Here `z = h + plastic + read` is the pre-LayerNorm activity of the level.
  `y = LayerNorm(z)` is what the next level receives, so goodness does not
  pass upward.
- **Level loss.** Each level's loss is, per stream,
  `softplus(theta - G)` averaged over positive steps, plus
  `softplus(G - theta)` averaged over negative steps (the two averages have
  equal weight), plus that level's local S1.1 terms (next-latent of its
  `TD_l`, vc, balance) with the S1.1 weights; then averaged over the
  streams present.
- **Readout block.** The readout and heads are trained by their own S1.1
  supervised losses on detached level outputs. No error reaches the core.
- **Negatives.** They are built from the same batch by a dedicated RNG:
  `numpy.random.default_rng([seed + 44, step, stream])` for the run seed,
  the 0-based optimizer step and the stream (text 0, physics 1, align 2),
  so the negatives are a function of (seed, step, batch) and survive an
  exact resume. Only valid steps can be negative, step 0 never is, and a
  replaced step whose input equals the clean input is not counted as
  negative.
  - **Text.** Each patch at position t >= 1 is replaced, with probability
    `rho`, by the patch at the same position in another row of the batch,
    chosen by a random derangement of rows. The replaced steps are the
    negative steps.
  - **Physics** ("wrong next state"). Each obs at a valid step t >= 1 is
    replaced, with probability `rho`, by the same episode's obs at
    `t + delta`, with `delta` uniform in {2, ..., 5}. If `t + delta` is past
    the window, the same episode's obs at `t - delta` is used (when that is
    a valid step of the window); if `t - delta` is before the window too,
    the obs at t of another row with the same ball mask (the first such row
    in a random order of the rows); if there is none, the step is not
    negative. A step whose negative input would hold a ball that is present
    in the episode with padded (all-zero) obs is never negative and keeps
    its clean input. The replaced steps are negative.
  - **Align.** In rows with a fact step, the fact code is replaced by the
    fact code of another row, chosen by a random derangement. Only the fact
    step is negative.
- **Positive steps.** For text and physics, every valid step of the clean
  batch. For align, the clean fact steps (the fact step of every row that
  has one), so the align term contrasts a true fact step with a swapped
  one, the same modality on both sides; the align stream's text steps get
  only the level-local S1.1 terms. The reported align `ff_acc` is likewise
  taken over fact steps only.
- Negatives are derived from the batch. They are not extra training
  examples.
- Goodness and the losses run in float32.

**D: hybrid.** D uses A's trainer and objective. Its only changes are the
plastic-layer fields in the table above.
- F is carried across chunks, detached at the truncated-BPTT boundary, and
  reset with the row.
- F is updated online in every evaluation stream and session: val bpb,
  learned parse, physics rollouts, adaptation sessions and adaptation steps.
  The existing `SessionState`, `read_text` and `stream_bpb` paths already do
  this.
- `moment_gain` = 0, as in all arms.

**Held equal across arms.**

| What | Value |
|---|---|
| Architecture | `ModelConfig.preset("s1")` as registered (table below). The parameter set is the same in every arm, except that D's eta and lambda are 2 scalar parameters per level (6 in all) instead of buffers. B and C add no parameters. At test time every arm runs the plain forward pass (`forward`, `step`, `read_text`, `text_nll`, `rollout_physics`, `parse_codes`). No arm runs PC inference or FF at test time. |
| Tokenizer and patching | Raw UTF-8 bytes in patches of P = 4, pad byte 0 (`bytes_to_patches`), causal patch decoder. |
| Data | The study data directory (§4), the same splits, the split guard, `leakage_ok: true`, and the same training memory bank (`facts_train`) read by the text and align streams. |
| Training examples | `TrainConfig.preset("s1")` as registered: 50,000 optimizer steps, each with one mixed batch: text 32 rows x 256 patches (32,768 bytes), physics 32 windows x 64 steps (from 20,000 train episodes of 64 steps) and align 32 rows (max 256 bytes, question ratio 0.5). For a given seed, the batch sequence is identical across arms (checked by gate G3). |
| Optimizer | AdamW (beta 0.9/0.95, eps 1e-8, weight decay 0.1 on `parameter_groups`), 1,000 linear warm-up steps, then cosine to `lr * 0.1`, and a global norm clip of 1.0 on the update vector. In B and C, AdamW is applied to the local update each rule produces. Only `lr` and the rule's own hyperparameters may differ (§9). |
| Truncation and state | `carry_state = True`. The detached `CoreState` is carried per stream across chunks in every arm. |
| Precision | `amp = "fp16"` autocast on CUDA; never bf16. A, C and D use a GradScaler. The scans, losses, plastic update and memory similarity run in float32 as in S1.1. FF goodness also runs in float32. B's inference, energies and weight gradients run in float32 (only its forward pass for the held state runs under fp16 autocast), so B uses no GradScaler. |
| Loss weights | The S1.1 `lambda_*` values, wherever a term is used. |
| Seeds | The study seeds in §5; codebooks `hv_seed = 0`; physics data `base_seed = 0` (splits 1101, 1102, 1103); val text seed 11. |
| Evaluation | The identical protocol and commands of §3 and §7, on identical items. |

**Arm-specific fields (the only allowed differences).**

| Field | A | B | C | D |
|---|---|---|---|---|
| `rule` | `bp` | `pc` | `ff` | `bp` |
| `train.lr` | tuned (§9) | tuned | tuned | tuned |
| rule hyperparameters (tuned) | none | `n_inf`, `gamma_inf` | `theta`, `rho` | none |
| rule settings (fixed, not tuned) | none | `step_control = "backtrack"` | the negative recipe above | none |
| `model.plastic_eta` / `plastic_lambda` | 0 / 0.95 | 0 / 0.95 | 0 / 0.95 | 0.05 / 0.95 (init) |
| `model.plastic_learnable` / `plastic_grad_through_F` | False / False | False / False | False / False | True / True |

**The `s1` preset at registration.** Any later change to these values is a
deviation, except a planned contingency (§10).
- `ModelConfig`:
  - `d_model` 256, `hv_dim` 1024 (bipolar), `patch_bytes` 4, `byte_embed_dim` 64;
  - `n_levels` 3, `n_columns` 16, `column_width` 40 (H = 640), `top_k_columns` 4;
  - `td_hidden` 640, `phys_hidden` 128, `action_hidden` 128, `binding_hidden` 256;
  - `memory_top_k` 8;
  - all other fields at the dataclass defaults.
- `TrainConfig` as in the table above, plus `align_max_bytes` 256,
  `val_every` 1,000 and `val_bytes` 1,000,000.
- The analytic forward MACs per text patch
  (`metrics.analytic_macs_per_patch`, memory scoring left out) are
  9,145,856, or 2,286,464 per byte. Scoring the memory adds `1024 * N_mem`
  per patch.

## 3. Outcomes

Every metric is computed from the evaluation of the final checkpoint, or the
capped checkpoint (§6), with fixed arguments:

```
ucm.eval.run --data <study data> --device cuda --amp --seed 0
  --max-bytes 2000000 --episodes 512 --warmup 8 --horizons 1,5,10,20,25,50
  --parse template,learned --conditions train,open_book
```

No `--max-items` is given, so the QA, edit and adaptation sets are used in
full. To this the S1.2 harness adds the adaptation-steps protocol (§3.4) and
per-item outputs. "Item" below is the unit the bootstrap resamples (§7).

### 3.1 Primary metrics (P1-P12)

| Id | Metric | Exact definition | Item | Better |
|---|---|---|---|---|
| P1 | Validation bits per byte | `suites.bpb.bpb` of `eval_bpb` on the `val` split: the first 2,000,000 bytes after adaptation titles are skipped, 8 contiguous rows, chunks of 128 patches, carried state, train bank. bpb = `metrics.bits_per_byte(sum nll, bytes)`. | one 4,096-byte block of one row (8 chunks) | lower |
| P2 | QA accuracy, calibrated learned parse | `suites.qa.train.learned.all.accuracy` (`metrics.qa_scores`) over `qa_1hop` + `qa_2hop` + `qa_unknown`. Memory condition `train`. Thresholds come from `calibrate_learned_parse` (400 training questions, far 0.01) on this run's checkpoint. Correctness follows DESIGN_S1 §"QA metric definitions": an answer counts only from the record's own subject. | question | higher |
| P3 | Effective abstention precision, learned parse | `...learned.all.effective_abstain_precision`: abstentions on items that should be abstained on (gold-unknown, or not answerable from the `train` memory, per `run.is_answerable`), divided by all abstentions | question | higher |
| P4 | Effective abstention recall, learned parse | `...learned.all.effective_abstain_recall`: abstentions on should-abstain items, divided by all should-abstain items | question | higher |
| P5 | Physics rollout, h = 1 | `suites.physics.model_over_cv["1"]`: the model's position RMSE (m) divided by the constant-velocity baseline's (`metrics.compare_rollouts`), on 512 test-split episodes (`load_physics_split("test")`, seed 1103), after 8 teacher-forced steps | episode | lower |
| P6 | Physics rollout, h = 5 | as P5, at `"5"` | episode | lower |
| P7 | Physics rollout, h = 20 | as P5, at `"20"` | episode | lower |
| P8 | Adaptation bpb, immediate (N = 0) | `AdaptBPB(0)`, defined in §3.4 | adaptation article | lower |
| P9 | Adaptation bpb after N = 16 steps | `AdaptBPB(16)`, defined in §3.4 | adaptation article | lower |
| P10 | Adaptation QA, immediate memory writes, learned parse | accuracy (`qa_scores`) on `adaptation.jsonl`, right after `facts_adaptation` is written to a copy of the train memory, with no weight update and this run's calibrated thresholds | question | higher |
| P11 | Forgetting, val bpb | `bpb_after - bpb_before` on the first 500,000 val bytes (8 rows). "Before": the final checkpoint, a fresh state and the train bank. "After": the weights after `N = 16` adaptation steps, the adapted bank (train + adaptation facts), starting from the state of a session that has read every adaptation first half (h and F carried). | 4,096-byte block | lower |
| P12 | Forgetting, reference QA, learned parse | accuracy before minus accuracy after on the reference set. The set is the `_reference_questions` construction: 400 one-hop questions from `facts_train` plus 400 two-hop items answerable from the train memory, a seeded sample with eval seed 0, the same for every run. Gold is every true object in the memory in use (`_with_true_gold`). "Before": final checkpoint and train memory. "After": the weights after `N = 16` steps and the adapted memory. Thresholds are calibrated once, before adaptation, and kept. | question | lower |

Ratio metrics (bpb, P3, P4, P5-P7) are recomputed from summed per-item
numerators and denominators in every bootstrap resample. They are ratios of
sums, never means of per-item ratios.

### 3.2 Oracle parse (a gate, not a contrast)

The template ("oracle") parse never calls the model. The reasoner answers it
from the memory and the checker (`reason.Reasoner.answer(parse="template")`).
Oracle-parse QA is therefore identical across arms by construction. It is
reported (accuracy, effective abstention P/R, per set and condition), and it
is gate G4 (§7.4). This also covers the template-parse adaptation QA and
edit immediacy.

### 3.3 Compute (measured and analytic; descriptive)

- **Seconds per step.** The median over steps 1,001 to the end of the
  differences in `elapsed_s` between consecutive `logs/train.jsonl` records,
  divided by the steps between them. Each arm is measured on its own study
  runs on the same GPU model (§6).
- **Peak memory.** `torch.cuda.max_memory_allocated()` over the whole
  training run, which the harness writes to the manifest. Peak memory of the
  evaluation forward is `suites.stats.peak_mem_mb`.
- **Analytic training FLOPs per text byte.**
  `2 * units * macs_per_byte`, where `macs_per_byte` comes from
  `metrics.analytic_macs_per_patch(cfg, N_mem) / P`. `units` counts one
  forward pass as 1 and one vector-Jacobian product as 2:
  - A: 3;
  - D: `3 + 2 * L * k * C^2 / macs_per_patch`: the plastic update's share,
    i.e. the vector-Jacobian product through the F recurrence that only D
    runs (`L` levels, `k` active columns of width `C`);
  - B: `5 + 4 * n_inf` with the registered backtracking step control
    (forward for the held state 1, float32 recompute of the initial nodes
    1; per inference step: energy 1, its VJP with respect to the nodes 2,
    energy at the trial values 1; then the energy at the final nodes 1 and
    the local weight gradients 2). With the fixed step it is
    `5 + 3 * n_inf`;
  - C: 6 (positive and negative passes, each with its local gradients).
- **Measured inference cost.** `suites.stats` (`s_per_step_forward`,
  `macs_per_patch_measured`), which is the same forward for A, B and C.
- **Wall-clock to finish the budget,** and the steps reached under the
  cap (§6).

### 3.4 Adaptation protocol (identical for every arm)

**Adaptation material.**
- Every article in `adaptation_exclude_titles.txt` with at least 8 patches,
  in index order.
- Its first 8,192 bytes, cut at a patch boundary in the middle into a first
  half and a second half.
- No adaptation article is ever in the training text stream (split guard).

**Adaptation steps.**
- Start from the final (or capped) checkpoint.
- Run `N` optimizer steps with **the arm's own rule**. AdamW gets a fresh
  state, a constant `lr` equal to the arm's end-of-schedule lr
  (`lr * min_lr_ratio`), weight decay 0.1 and clip 1.0.
- The text stream only (physics and align off), 8 rows x 64 patches:
  - a deterministic stream over the concatenated first halves;
  - carried state;
  - wrapping around at the end.
- For D, the plastic layer runs online as in training.
- N is 0, 16 or 128.

**`AdaptBPB(N)`.**
- After N steps, each article is read in a new session:
  `read_text(first half)`, then the second half is scored (h and F
  carried).
- `AdaptBPB(N)` = sum of nll / sum of bytes over the articles.
- `bpb_fresh(N)` scores the second half from a fresh state. It is
  secondary.

At N = 0, A, B and C carry h only, and D also carries F.

The memory writes (P10) use the S1.1 `eval_adaptation` write path. P11 and
P12 use the state after N = 16.

### 3.5 Secondary metrics (descriptive, not in the test family)

- QA per set (1-hop, 2-hop, unknown), the `open_book` condition, the plain
  abstention P/R, the `by_marked` breakdown and `n_coincidental`.
- Physics at h = 10, 25 and 50, velocity RMSE, the `ballistic_over_cv`
  reference, and the teacher-forced one-step errors.
- `AdaptBPB(128)`, `bpb_fresh(N)`, P10 after 16 steps, and
  `bpb_increase_no_fast` (D).
- Test-split bpb (first 2,000,000 bytes), as a robustness check of P1
  (§11).
- Learning curves of `val_bpb`.
- Per-level diagnostics: next-latent MSE, `y_std_min`, moment rate, router
  entropy and column usage.
- The learned eta and lambda per level (D).
- B vs C directly on P1-P12.
- **Equal wall-clock** (§6): each arm at its newest checkpoint whose
  training wall-clock is at most A's wall-clock on the same seed. P1 and P6
  are reported there with the same bootstrap, unadjusted. An arm that is
  faster than A is shown at its final checkpoint, marked "faster than A".

## 4. Data and splits

**Study data.**
- The full Stage 1 data set, built by `python -m ucm.data.prepare --out
  data_cache/s1` (not `--small`).
- `<data>/manifest.json` must show `leakage_ok: true` and `small: false`.
- Its sha256, with the sha256 map of every file it lists, is written into
  `FREEZE.md` before the first study run. Every study run must record the
  same `data.manifest_sha256` (gate G1).

**Splits.** Splits are defined by the S1.0 files that the manifest hashes:

| Use | Files |
|---|---|
| Training text | `wiki/shards/train-*.bin` without the titles in `eval/adaptation_exclude_titles.txt` |
| P1, P11 | `wiki/shards/val-*.bin` without adaptation titles |
| Secondary robustness | `wiki/shards/test-*.bin` (read once, at the end, for every run) |
| Align stream and training bank | `align/alignments.jsonl` rows with `split == role == "train"` whose triple is in `eval/facts_train.jsonl`, plus question examples from `facts_train` (eval question texts dropped) |
| QA | `eval/qa_1hop.jsonl`, `eval/qa_2hop.jsonl`, `eval/qa_unknown.jsonl`; memory `facts_train` (`train`) or `+ facts_heldout` (`open_book`); `facts_withheld.jsonl` never loaded |
| Adaptation | `eval/adaptation.jsonl`, `eval/facts_adaptation.jsonl`, the adaptation articles |
| Edits | `eval/edit_pairs.jsonl` |
| Physics | generated: train base seed 0 + 1101, val 1102, test 1103 (`train.data.PHYSICS_SPLIT_SEEDS`) |

**Dev data.** This is the small set at `/tmp/claude-0/ucm_data`, with
manifest sha256
`ec2983bda86268a72d6855a614c8a61602be80af5e01665815a01a11fc77b775`,
`small: true`, and val 373,728 bytes. It is used only for development and
tuning (§9).

## 5. Seeds

- **Study seeds: 101, 102, 103.** Every arm runs every study seed, which
  gives 12 study runs.
- A run seed s sets the torch, numpy and python seeds. It also sets the
  loader seeds s + 11 (text), s + 22 (phys) and s + 33 (align), and the FF
  negative seed s + 44.
- Arm X on seed s is paired with arm A on seed s. They have the same initial
  weights and the same batch sequence (gates G3 and G5).
- **Dev seeds:** 900 and above only. Tuning selects on seed 900 and reports
  seeds 901 and 902 (§9).
- **Disclosure at registration.** Every run so far is an S1.1 backprop run
  on the `tiny` or `smoke` preset with seed 0. Seed 0 is neither a study
  seed nor a dev seed. Those runs predate this file and are not comparisons.
  No run has used seeds 101-103, and no run has used the `s1` preset.
- **Eval seed:** 0 for every run. With full item sets it only fixes the
  reference-set sample and the stats input, so the evaluation items are the
  same across arms and seeds.

## 6. Budget

**Primary budget: equal training examples.** Every study run trains for the
registered 50,000 steps of identical batches (§2). PC inference iterations
and FF negatives use no extra data. The adaptation steps are equal across
arms (§3.4).

**Secondary: wall-clock.** It is reported per run (§3.3), together with the
equal-wall-clock analysis (§3.5).

**Hardware.** All 12 study runs and their evaluations use the same GPU
model: the RTX 2060 Super (8 GB, fp16, no bf16) or one rented GPU type. Runs
are never split across GPU types. If they ever are, wall-clock is compared
only within one GPU type, and the split is a deviation.

**Run order.** A101, B101, C101, D101, then the same for seed 102, then for
seed 103.

**Wall-clock cap per run.**
- `cap = min(72 h, 3 x W_A101)`, where `W_A101` is the training wall-clock
  of A on seed 101.
- On the RTX 2060 Super that is at most 72 h per run, 216 h per arm and
  864 h for the whole study.
- A run that reaches the cap stops with a checkpoint and is evaluated
  there. It is flagged `capped`, with its step and examples seen, and it
  stays in the analysis.
- A capped arm can still win a comparison. A loss is reported as a loss
  under the cap.
- No `s1` timing exists at registration (HARD RULE), so the cap is set
  relative to A.

**Contingency K1 (the budget does not fit).**
- If the median seconds per step of A101 over steps 500-1,500 projects more
  than 72 h for 50,000 steps, A101 is stopped at step 1,500.
- The step budget of all 12 runs is then set to
  `floor(48 h / s_per_step / 1000) * 1000`, and A101 restarts from scratch.
- This decision uses A's speed only, before any other arm has run.

**Checkpoints.** `ckpt_every` = 2,500, and every checkpoint is kept
(`keep_ckpts` >= 21) for the equal-wall-clock analysis.

## 7. Analysis

### 7.1 Comparisons and statistic

The primary family is 3 comparisons (B vs A, C vs A, D vs A) x 12 metrics
(P1-P12) = **36 tests**.

- **Orientation.** For each test, `Delta_s` = metric(X, seed s) -
  metric(A, seed s) on the full item set, signed so that **positive means X
  is better**. For "lower is better" metrics, that is A - X.
- **Statistic.** `Delta` = mean of `Delta_s` over the 3 seeds.

**Smallest effect of interest (SESOI).**

| Metrics | SESOI |
|---|---|
| P1, P8, P9, P11 (bits per byte) | 0.02 |
| P2, P10, P12 (accuracy) | 0.02 |
| P3, P4 (abstention P/R) | 0.03 |
| P5-P7 (ratio to constant velocity) | 0.05 |

### 7.2 Test

**Bootstrap.** A paired two-level bootstrap with 10,000 resamples. The RNG
is `numpy.random.default_rng(20261213)`. Each resample:
- draws 3 seeds with replacement from {101, 102, 103};
- independently draws items with replacement, using the same item draw for
  both arms and every seed (paired);
- recomputes `Delta`. Ratio metrics are recomputed from sums (§3.1).

**CI and p-value.**
- The CI is the 95% percentile interval.
- p = min(1, 2 * min(share <= 0, share >= 0)).
- The 36 p-values are Holm-adjusted at alpha = 0.05.

**Outcome of a test:**
- **Win:**
  - Holm-adjusted p < 0.05;
  - `Delta > SESOI`;
  - `Delta_s > 0` on all 3 seeds (seed consistency).
- **Loss:** the same three conditions with the opposite sign.
- **Non-inferior:** the lower bound of the 95% CI is greater than -SESOI.
- **Equivalent:** the 95% CI lies inside (-SESOI, +SESOI).
- Anything else is **inconclusive**.

Secondary analyses use the same bootstrap. They are unadjusted and labelled
descriptive.

### 7.3 Run-level rules

**Divergence.**
- A run whose loss becomes non-finite is marked `crashed` by the trainer. It
  is resumed once from its last regular checkpoint, with an identical
  config.
- If it crashes again within 2,000 steps of the same point, it ends as
  `diverged`.
- It is then evaluated at its newest checkpoint whose evaluation is finite,
  and that step is reported. The candidates are, newest first, the
  checkpoint at its last finite step and its earlier checkpoints, following
  a resumed branch back to the checkpoint it resumed from. An evaluation is
  finite when P1 and P5-P8 are finite; an evaluation stopped by a
  non-finite loss in the adaptation steps is not finite.
- A diverged run is never replaced, reseeded or dropped.

**Infrastructure faults.** Power loss, a driver reset or a foreign process
are handled by an exact resume from the last checkpoint. This is logged, and
it is not a deviation.

**No peeking.**
- Each run is evaluated as soon as it finishes. The operator may check that
  one run's `eval.json` is finite and complete.
- No between-arm difference is computed or inspected until all 12
  evaluations exist and the gates pass.
- `val_bpb` in the training logs is never used to stop early or to choose a
  checkpoint.

### 7.4 Gates

The statistics are not written while any gate is open. The stats script
refuses such a run, as E2 does.

- **G1 data:** every run has the `data.manifest_sha256` recorded in
  `FREEZE.md`.
- **G2 config:** for every run, the `shared_config_sha256` equals the value
  in `FREEZE.md`. This is the sha256 of the canonical JSON (sorted keys,
  separators `,` `:`) of `config.json`, with the arm-specific fields of §2,
  `train.name`, `train.seed` and any dev `label` removed. Each run's full
  `config_sha256` is recorded as well.
- G1 and G2 stay open when `FREEZE.md` lacks the value they compare with.
- **G3 batches:** for each seed, the running sha256 of every training batch
  (the text bytes, physics obs and actions, align patches and codes, in step
  order) is identical across the 4 arms.
- **G4 oracle parse:** the `parse == "template"` lines of
  `qa_predictions.jsonl`, the template adaptation QA and the edit-immediacy
  results are identical across all 12 runs, except for wall times.
- **G5 init:** for each seed, the step-0 values of every shared parameter
  are bitwise identical across arms.

Any gate that stays open is a deviation. The fix, and every analysis it
touches, are reported.

### 7.5 Hypothesis scoring

- A directional prediction is **confirmed** by the predicted Win or Loss,
  **refuted** by the opposite one, and otherwise **not confirmed**.
- A "no difference" prediction is **confirmed** by Equivalent, **refuted**
  by a Win or Loss, and otherwise **inconclusive**.

## 8. Hypotheses and the decision rule

### 8.1 Predictions

These come from the mechanisms and from the literature. No comparison had
been run at registration.

- **H1: backprop is best at prediction.** B vs A and C vs A are each a
  **Loss on P1**. Reason: B and C get no credit assignment through time,
  and text needs context over many patches.
- **H2: local errors are enough for short physics only.**
  - B vs A on P5 (h = 1): **Equivalent**.
  - B vs A on P7 (h = 20): **Loss**.
  - C vs A on P7: **Loss**. No prediction for C on P5 and P6.
- **H3: online plasticity speeds up adaptation.**
  - D vs A: **Win on P8**.
  - D is **non-inferior** on P1, P2 and P5-P7.
- **H4: no rule improves the learned parse.**
  - No Win on P2-P4 in any comparison.
  - B vs A and C vs A: **Loss on P2**.
- **H5: forgetting.**
  - D vs A on P11 and P12: **non-inferior**.
  - B and C vs A on P11: `Delta > 0` (less forgetting) is predicted.
    Significance is not predicted.
- **H6: few-step weight adaptation.** No Win for B or C on P9.
- **H7: compute** (descriptive; scored by the measured ratios to A).
  - Seconds per step: B >= 2.0x A, D >= 1.2x A, and C between 0.7x and
    1.5x A.
  - Peak training memory: D > A.
- **H8: the expected decision.** The slow weights stay on backprop. The
  plastic layer carries if H3 holds.

### 8.2 Decision rule for Stage 2

The rule is applied per **decision layer**. The arms were built so that each
layer has its own contrast.

**Layer S: slow weights** (encoders, core levels, router, memory reader,
readout, heads). The candidates are A, B and C.
1. A rule R in {B, C} **beats backprop** when both hold:
   - (a) it has at least one Win vs A on P1-P12;
   - (b) it is non-inferior to A on every one of P1-P12.
2. If no rule beats backprop, **backprop (A) stays**. Ties go to the
   incumbent: a rule that is only equivalent or inconclusive does not carry.
3. If exactly one rule beats backprop, it carries.
4. If both B and C beat backprop:
   - the one with more Wins carries;
   - on equal Wins, the one with the better P1 carries, if the B vs C
     bootstrap CI on P1 excludes 0;
   - otherwise, the one with fewer measured seconds per step, if the
     difference is more than 10%;
   - otherwise, the one with lower peak training memory;
   - otherwise, both go to Stage 2 as candidates, with the one with lower
     analytic FLOPs per byte as the default.

**Layer F: the fast plastic layer.** The candidates are off (A) and on (D).
- **D carries** (plasticity on in Stage 2) when D vs A has:
  - at least one Win on P8, P9 or P10;
  - non-inferiority on P1-P7, P11 and P12.
- **Otherwise the plastic layer stays off.** This is the backprop-only
  default.

**Combination.**
- If layer S picks R != A and layer F picks D, Stage 2 uses R for the slow
  weights with the plastic layer on.
- That combination was not tested here. Stage 2 must check it first,
  against both parents, before it builds on it.

**Out of scope.** This study cannot support mixing rules across the levels of
the core, for example FF at level 0 and backprop above, because every arm
applies its rule to the whole network. Such a mix is a new hypothesis that
needs its own pre-registration.

## 9. Development, tuning and the freeze

**Development** means implementing B, C, D and the harness, testing them, and
tuning. It runs only:
- on the `tiny` and `smoke` presets;
- on dev seeds (>= 900);
- on the dev data (§4) or on synthetic test data.

Each dev run directory is named `runs/dev-*`. The manifest carries
`"label": "dev/smoke, not study"`, and every printed summary starts with that
label. So does every other output file that holds dev numbers: a `label`
key in each run's `config.json`, `eval.json` and `metrics.json`, and a
first header record in `logs/train.jsonl`, `logs/moments.jsonl` and
`qa_predictions.jsonl`. Study outputs carry no such label.

**The S1.2 harness must enforce the HARD RULE in code.**
- It refuses the `s1` preset, any config whose resolved model equals the
  `s1` preset, and seeds 101-103, unless `--study` is given.
- `--study` requires a `FREEZE.md` whose sha256 matches the value written
  into the run manifest, and a clean git tree. `FREEZE.md` must be the file
  at `experiments/s1/FREEZE.md`, tracked by git and identical to the
  committed version (checked with git directly, so ignore rules cannot hide
  it). The output directory must be a new subdirectory of
  `experiments/s1/results/` that holds no tracked file (or a study the
  harness itself started there, to resume it).
- `--study` also requires, before anything is written: both hashes
  (`data_manifest_sha256`, `shared_config_sha256`) in `FREEZE.md`; a data
  manifest with that sha256, `small: false` and `leakage_ok: true`; the
  planned runs' `shared_config_sha256` equal to the frozen one; and, for
  every arm, an explicit `lr` equal to a grid value of this section times
  0.6, plus every tuned rule hyperparameter of B and C on its grid, with the
  fixed settings of §2 unchanged.
- Without `--study`, it refuses seeds below 900.

**Tuning budget (equal per arm).** The same budget applies to A as to the
others:
- at most 12 configurations per arm;
- each one a `smoke` run of 3,000 steps on dev seed 900 with the dev data.

The grids are fixed here:

| Arm | Grid |
|---|---|
| A | `lr` in {3e-4, 6e-4, 1e-3, 2e-3} |
| B | `lr` in {3e-4, 1e-3} x `n_inf` in {4, 8, 16} x `gamma_inf` in {0.05, 0.2} (`step_control = "backtrack"` in every configuration) |
| C | `lr` in {3e-4, 1e-3, 3e-3} x `theta` in {1, 2} x `rho` in {0.25, 0.5} |
| D | `lr` in {3e-4, 6e-4, 1e-3, 2e-3} (eta and lambda are learned from their init) |

**Selection.**
- The configuration with the lowest final smoke `val_bpb` is selected,
  among the runs whose loss terms are all finite at the end.
- If two configurations are within 0.01 bpb, the one with the lower final
  `phys` loss is selected.
- If no configuration of an arm stays finite, the smallest `lr` of its grid
  is selected, with the median value of every other hyperparameter.
- An arm is never dropped.
- The selected configuration is rerun on dev seeds 901 and 902, for the
  record only.

**Transfer to `s1`.**
- `lr_s1 = lr_smoke * 0.6`, which is the ratio of the registered `s1` and
  `smoke` backprop learning rates (6e-4 / 1e-3). It is the same factor for
  every arm.
- Rule hyperparameters transfer unchanged.

**FREEZE.md.** It is committed after tuning and before the first study run.
It holds:
- the selected `lr` and rule hyperparameters per arm;
- the full tuning table, labelled "dev/smoke, not study";
- the study data manifest sha256 and file map;
- `shared_config_sha256` and each arm's `config_sha256`;
- the git sha of the comparison code;
- the git sha of the commit that registered this file.

Every study run records `sha256(FREEZE.md)` in its manifest. After the first
study run starts, any change to `FREEZE.md`, or to code that affects
training or evaluation, is a deviation.

## 10. Planned contingencies

Each of these is fixed in advance. Invoking one is reported in the deviations
table as "planned contingency invoked". It does not change any hypothesis or
the decision rule.

- **K1:** the budget does not fit (§6).
- **K2: out of memory.** Any arm that runs out of GPU memory uses
  micro-batching with gradient accumulation (2, 4 or 8 micro-batches).
  - The examples per optimizer step stay the same.
  - FF negatives are drawn from the full batch before it is split.
  - Rows carry their state as before.
- **K3: D still out of memory at 8 micro-batches.** D falls back to
  `plastic_grad_through_F = False` with eta and lambda fixed at their init
  (0.05 / 0.95), called "D-fixed".
  - H3 and layer F are then scored for D-fixed.
  - The report says that learnable eta and lambda were not tested.

## 11. Known threats

- **Three seeds.** Seed variance is estimated coarsely: the bootstrap
  resamples only 3 seeds. The seed-consistency condition of a Win or Loss
  guards against one unusual seed, but it cannot replace more seeds.
- **No temporal credit for B and C.** B and C get no credit assignment
  through time, by the definition of locality used here. A loss for them on
  P1 may reflect this choice rather than PC or FF as such. Other locality
  definitions, such as a scan-local gradient within one level, are not
  tested.
- **Hyperparameter transfer.** The PC and FF hyperparameters are tuned only
  on the `smoke` preset and transferred to `s1` by a fixed rule (HARD RULE).
  A rule whose best settings change with scale is disadvantaged. Backprop is
  tuned the same way, which limits the bias but does not remove it.
- **Overlap of tuning and evaluation data.** The dev data's val articles may
  overlap the study val split, so tuning saw some P1 text at `smoke` scale.
  The test-split bpb is reported as a check. If it disagrees in sign with P1
  on a decision, the report says so.
- **The network's part in QA.** The oracle parse is identical across arms
  by construction. QA differences come only through the learned parse (the
  binding head), so the network's part in QA is narrow.
- **Equal examples are not equal compute.** B spends `n_inf` inference
  steps per batch. Wall-clock and FLOPs are reported, and the cap bounds
  them. The equal-wall-clock analysis is secondary.
- **D bundles two changes.** D changes two things at once: online F, and
  learned eta and lambda. The study cannot separate "plasticity with fixed
  rates" from "learned rates" (except under K3).
- **GPU nondeterminism.** CUDA runs are not bitwise repeatable, so a
  repeated run can differ slightly. Gates G3-G5 check only what should be
  exact: the batches, the oracle path and the initial weights.
- **Synthetic physics.** The physics data are synthetic 2-D balls. Results
  describe this simulator and these parameter ranges only.

## 12. Deviations and reporting

**What counts as a deviation.**
- Any change, after this file's registering commit, to: the question, arms,
  held-equal settings, the `s1` preset values, data or splits, seeds,
  metrics, evaluation arguments, budget or cap, statistics, gates,
  hypotheses or the decision rule.
- Any change after the first study run to `FREEZE.md`, or to code that
  affects training or evaluation.
- Any study run outside §7.3: an extra run, a rerun, a dropped run, a
  resume other than those allowed, or runs on mixed GPU types.
- A gate that stays open.
- Invoking a planned contingency (§10).

**How deviations are reported.** `REPORT.md` has a "Deviations" table, with
one row per deviation:
- id;
- what changed;
- when it happened, relative to which results had been seen (none, one
  run's `eval.json`, or cross-arm statistics);
- why;
- which tests and decisions it touches.

When an analysis is affected, it is reported both as registered and as
changed, where both can be computed. A run is never silently rerun. Every
study run that started is listed, with its status.

**Dev and smoke disclosure.**
- `REPORT.md` lists every dev run: count, preset, seeds, arm and purpose.
  The tuning table from `FREEZE.md` is included.
- Dev numbers are never shown as results. Every table or figure that holds
  them is captioned "dev/smoke, not study".
- Any S1.2 code written or changed after a dev result was seen is named in
  the disclosure.

## 13. Outputs

`experiments/s1/results/<tag>/` holds:
- `manifest.json`: the git sha, the `FREEZE.md` sha256, the data manifest
  sha256, the shared and per-run config hashes, the GPU model, and the run
  statuses;
- `runs/<arm>-s<seed>/`: `eval.json`, `metrics.json`, `adapt_steps.json`,
  the per-item score files, `manifest.json` and `logs/train.jsonl`
  (checkpoints are not committed);
- `items.tsv`: one row per run, metric and item, holding numerators and
  denominators;
- `gates.tsv`;
- `stats.tsv`: the 36 tests, with `Delta`, per-seed `Delta_s`, the CI, raw
  and Holm-adjusted p, and the outcome;
- `secondary.tsv` and `compute.tsv`;
- `REPORT.md`: results, hypothesis scoring, the decision per layer,
  deviations and the dev/smoke disclosure.

Downloaded and derived data are never committed (`DATA_LICENSES.md`).

## Changes made before registration

This file was edited after it was first written and before its registering
commit (the header still applies: the file is registered by the commit that
adds it). Every change below came from dev/smoke stability checks and code
review on dev seeds >= 900 with the `tiny` and `smoke` presets and the dev
data (or synthetic test data). None was motivated by any comparison between
arms: no study seed and no `s1` run exists, and no cross-arm difference on
study data has been computed. Dev numbers that motivated a change are
"dev/smoke, not study".

1. **B, step control (§2, arm-specific table, §9 grid).** The plain fixed
   step `v <- v - gamma_inf dE/dv` raises the energy at the registered grid
   values 0.05 and 0.2 (found in a unit test on the `tiny` preset). The
   per-position backtracking step (every step `<= gamma_inf`) is now the
   registered inference rule; the fixed step stays an option.
   `step_control = "backtrack"` is a fixed setting, not tuned.
2. **B, energy scale (§2).** The node errors are divided by the stream's
   `n_s` and the node step is scaled by `n_s`, so the clamped targets keep
   their S1.1 weight. The earlier text, read literally, weighted them by
   about `1/(B T)`. This states what the code does.
3. **B, precision (§2, held-equal table).** The initial nodes are computed
   in float32 by the energy's own module functions. A code review on dev
   seed 905 found that under fp16 autocast the initial node errors were the
   fp16 rounding error, larger than the errors inference produces, so B's
   updates below the readout were mostly noise. B uses no GradScaler (its
   gradients are float32); the held-equal table said "with a GradScaler"
   for every arm.
4. **Compute units (§3.3).** B's units are `5 + 4 n_inf` (backtracking),
   derived from the code, instead of `3 + 3 n_inf`; D's plastic-update
   share is given as a formula.
5. **C, align positives (§2).** The align FF term now takes the clean fact
   steps as positives (and the swapped fact steps as negatives). With every
   text step as a positive, goodness could separate positives from
   negatives by modality alone; a code review on a dev/smoke checkpoint
   showed that the logged align accuracy came from that split. The align
   `ff_acc` is reported on fact steps only.
6. **C, physics negatives (§2).** Past the window, the fallback uses the
   same episode's obs at `t - delta`, then a row with the same ball mask,
   else no negative; no negative may hold a present ball with padded obs.
   The earlier fallback (another row's obs) put zero-padded balls into
   about 3% of physics negatives in a dev/smoke check. The negative RNG,
   the exclusion of unchanged steps and the valid-steps rule are now
   written out (they were what the code did).
7. **Diverged runs (§7.3).** The candidates and "finite evaluation" are
   defined; the rule itself is unchanged.
8. **Gates and the guard (§7.4, §9).** G1 and G2 stay open without the
   `FREEZE.md` value they compare with. The harness checks, before the
   first study run, that `FREEZE.md` is committed and unmodified, that the
   output directory is a new subdirectory of `experiments/s1/results/`,
   both hashes, the data manifest (`small: false`, `leakage_ok: true`), the
   planned shared config and the frozen `lr` and rule hyperparameters
   against the grids. These came from a code review of the guard.
9. **Dev labels (§9).** The label "dev/smoke, not study" is now also
   written into each dev run's `config.json`, `eval.json`, `metrics.json`
   and the first record of its logs and `qa_predictions.jsonl`.

## Amendment 1 (registered before any study run, 2026-12-14)

**Status and reason.** This amendment is added, and committed, before any
study run, before any run of the `s1` model of any kind (no timing either),
and before any tuning run. No study seed has been used and no cross-arm
difference on study data has been computed. Reason: the owner fixed a total
budget of **60 USD** for the whole study on one rented GPU type (RunPod),
covering the timing probe, tuning, the 12 study runs and their evaluations,
and decided to run the full registered study inside it. The registered
50,000 steps per run do not fit that budget. The decision was made before
any study data existed. Earlier sections are not rewritten; where this
amendment changes them, it says so below. **Everything not listed here is
unchanged:** the question, the four arms and their rules, every held-equal
setting except the step count, the `s1` preset, the data and splits, the
seeds (101-103; dev seeds >= 900), all twelve primary metrics and the
secondary metrics, the evaluation arguments and protocol, the statistics,
the gates, the hypotheses, the decision rule and the contingencies K2 and
K3. No arm, seed, metric or test is ever dropped for budget. In `REPORT.md`
this amendment is listed in the deviations table as "Amendment 1,
registered before any study run".

### A1.1 Budget: 20,000 optimizer steps per run

- Every study run trains for **20,000 optimizer steps** (all 12 runs, every
  arm identical; replaces the 50,000 of §2 and §6). A1.4 may lower this for
  all runs equally, never per arm. The value is the `"steps"` key of the
  freeze-json block of `FREEZE.md`, which the harness requires in a study:
  an integer, a multiple of 1,000, between 10,000 and 50,000.
- Why: the owner's budget. The 50,000-step budget was about 6 passes over
  the training text, about twice what a model of about 10M parameters
  needs; 20,000 steps are about 2.5 passes.
- **Schedule.** The trainers derive the schedule from the step count
  (`train_bp.lr_factor`): the linear warm-up stays **1,000 steps** (an
  absolute count in the `s1` preset, not a fraction of the run), then the
  cosine decay runs from `lr` to `lr * 0.1` over the remaining steps
  (19,000 at 20,000 steps instead of 49,000). The final learning rate, and
  so the adaptation-step learning rate of §3.4 (`lr * min_lr_ratio`), are
  unchanged. Validation stays every 1,000 steps; checkpoints stay every
  2,500 steps and are all kept (8 per run at 20,000 steps).
- The primary budget is still equal training examples (§6): every run sees
  the same 20,000 batches per seed.

### A1.2 Timing probe (new; before tuning)

- **What.** `python -m ucm.experiments_s1 --timing-probe --config s1 --data
  data_cache/dev --probe-study-data data_cache/s1 --seeds 900 --out
  runs/dev-probe-<gpu> --device cuda --amp` (`ucm/probe.py`). On
  the GPU it runs on, for every arm, it runs N = 150 optimizer steps of the
  `s1` model on dev seed 900, discards the first 30 as warm-up, and records
  **only** the median seconds per step over the other 120 steps and the
  peak CUDA memory, plus the GPU name and the torch and CUDA versions. It
  times the `smoke` preset the same way, for the tuning projection (A1.6).
  Its outputs are labelled **"timing probe, not study"**.
- **The step is the real one.** The arm's configs are built by the harness
  (plastic layer off in A, B and C; the registered hybrid settings in D),
  and each timed step runs what the trainers run per optimizer step: the
  mixed batch, the batch digest, the arm's own step function (A and D the
  backprop step, D with its online plastic update and the gradient through
  F; B its `n_inf` inference steps with backtracking; C its negatives and
  block losses), the diagnostics pass on the trainers' log steps, the clip,
  AdamW, the scheduler and the carried state.
- **Rule settings timed** (dummy values on the §9 grids, chosen for the
  highest cost): B at every `n_inf` of its grid (4, 8 and 16) with
  `gamma_inf` 0.2 and backtracking, so the largest, 16, is an upper bound
  until tuning has selected B's `n_inf`; C with `theta` 2 and `rho` 0.5;
  `lr` is the preset's (it does not change the cost of a step).
- **Nothing that could inform a comparison.** The probe has its own loop: it
  calls no trainer, writes no training log, checkpoint or run manifest,
  evaluates nothing, and drops the loss, the loss terms and the
  diagnostics of every step unread (a non-finite loss only skips that
  step's update and is neither counted nor reported). Its only output file
  is `probe.json` with timings, memory, versions and the timed configs.
- **Data.** The probe draws its batches from the dev data only (§4 recipe,
  `--small`; the §9 rule for development runs). The cost of scoring the
  memory grows with the training bank (`1024 * N_mem` MACs per patch, §2),
  and the dev bank is much smaller than the study bank, so the probe pads
  the dev bank with synthetic random bipolar entries up to the study bank
  size: `ceil(F x e)`, where `e` is the dev bank's entries per training fact
  (symmetric inverses add entries) and `F` is the number of training facts
  of the study data. `F` is the count `steps.evalsets.facts_train` that the
  study data's `manifest.json` records (metadata only; no study data file
  is read); without that manifest, `F` is the constant **100,000** (a
  conservative upper bound, twenty times the `--small` target of 5,000
  facts). `probe.json` records `F` and its source.
- **Guard.** This is the only use of the `s1` config outside `--study`
  allowed by this file (besides `--plan-only`, which trains nothing). The
  probe refuses `--study`, the study seeds, seeds below 900, an output
  directory whose name does not start with `dev-probe-`, data whose
  manifest does not say `small: true`, and, for the `s1` model, any step
  count other than 150 steps with 30 warm-up steps. Every other path keeps
  the HARD RULE refusals of §9.

### A1.3 GPU choice

- Candidates: the **RTX 5090** (Blackwell, compute capability 12.0) and the
  **A40** (compute capability 8.6). Both use the same software environment,
  the PyTorch `cu128` build (it supports both). The probe runs on each
  candidate type; the operator enters the actual price per hour of each, as
  the RunPod deploy page shows it at that time. No price is assumed here.
- The type is chosen by the A1.4 projection: among the types whose
  projection fits at 20,000 steps, the one with the **lowest projected
  total cost** (not the lowest hourly price); when no type fits at 20,000
  steps, the type that allows the most steps (ties: the lower total). If a
  candidate cannot be rented at that time, the choice is among the types
  that were probed, and the report says so.
- `FREEZE.md` records the type (`"gpu"`, the device name the probe
  recorded), its price (`"usd_per_hour"`), the probe numbers and the
  projection (`"projection"`). Tuning, all 12 study runs and their
  evaluations run on that one type (§6). The harness refuses a study on a
  GPU whose name differs from `"gpu"`, and a resumed study on a GPU other
  than the one it started on.

### A1.4 Budget rule

For one GPU type at `r` USD per hour (`ucm/budget.py`, `python -m ucm.budget
plan`):

```
s_eff(arm) = s(arm) + o
training   = sum over the 4 arms of 3 seeds x steps x s_eff(arm)        (hours, / 3600)
evaluation = 12 runs x E                                               (hours)
projected  = spent + 1.15 x (tuning + r x (training + evaluation))
```

- `s(arm)`: the probe's median seconds per step of the `s1` model on that
  GPU. Before tuning, B at `n_inf` 16 (upper bound); for `FREEZE.md`, B at
  its selected `n_inf`.
- `o`: periodic validation, logging and checkpoints, which the probe does
  not run: `(chunks / (3 x val_every) + 0.01) x s(A)`, where `chunks =
  ceil(val_bytes / (4 rows x text_seq_patches x 4 bytes))` is the number of
  forward chunks of one validation pass (245 for `s1`, every 1,000 steps;
  so `o` is about 0.092 `s(A)`). One chunk forward is costed at a third of
  A's forward-and-backward step (an upper bound: it has 4 rows instead of
  32), plus 1% for logs and checkpoints.
- `E`, the **evaluation allowance**: a fixed, conservative **1.0 GPU-hour
  per run** (12 h in all) on either type. Reason: the registered evaluation
  is forward passes of the same model at small batch (2 MB of val and 2 MB
  of test text, 1 MB for forgetting, the adaptation articles read six
  times, the full QA sets, 512 physics episodes) plus 144 adaptation steps;
  the earlier estimate for the slower RTX 2060 Super was 0.5 to 2 h per run.
  The probe evaluates nothing (A1.2), so no measured `s1` evaluation time
  can exist before the study; during the study the running projection
  (A1.5) replaces `E` by the mean measured evaluation time of the runs
  evaluated so far.
- `tuning`: the projected tuning cost (A1.6) before tuning; zero after
  tuning, whose actual cost is then part of `spent`.
- `spent`: what the spend ledger (A1.5) has recorded so far (setup, probes,
  tuning).
- `1.15`: a **15% reserve** on everything not yet spent.
- **Registered values.** The budget (60 USD) and the reserve (15%) are
  fixed by this amendment. The `"projection"` in `FREEZE.md` must carry
  exactly these values (and an evaluation allowance above zero); the
  harness refuses a `FREEZE.md` with other values. A higher budget is
  possible only as an owner decision given to the harness at a pause
  (A1.5), which the manifest records.
- **Rule.** If the projection at 20,000 steps is at most 60 USD, the
  budget is 20,000 steps. Otherwise the steps of **all** arms are reduced
  equally to `floor(fit / 1000) * 1000`, where `fit` is the largest step
  count whose projection is at most 60 USD, and never below **10,000**. If
  10,000 steps do not fit, the study is not started and the owner is told,
  with the plan table. The evaluation protocol is never shortened.
- **When.** The rule is applied twice, with the same formula: after the
  probes (GPU choice, tuning grid, a first estimate) and after tuning, on
  the chosen GPU with B's selected `n_inf` and the tuning spend in `spent`.
  The second result is written into `FREEZE.md` (`"steps"`); it does not
  change during the study except under K1 (A1.7).

### A1.5 Spend ledger and the pause rule

- **Ledger.** Actual spend is tracked as wall-clock x price: every phase on
  the pod (setup, probe, tuning, study) appends a start record with the
  price per hour, a heartbeat every 5 minutes and a stop record to a JSONL
  file on the pod's persistent disk. A phase without a stop record (a
  stopped or crashed pod) ends at its last heartbeat. Idle pod time can be
  added by hand. When the GPU types are probed on separate pods, each pod's
  ledger is pushed with its probe and imported once into the ledger of the
  pod that plans, tunes and runs the study. The ledger is pushed with the
  probes, with the tuning summary and with the results.
- **Pause rule.** In a study the harness checks, before every run that is
  not yet evaluated (a run boundary): `spent + 1.15 x remaining`, where
  `remaining` is the cost of the steps still to train (per arm, the median
  measured seconds per step of that arm's study runs so far, a run in
  progress included; else the `FREEZE.md` projection multiplied by A's
  measured-to-projected ratio once A has a measurement; plus `o`) and of
  the evaluations still to run
  (the mean measured evaluation time so far, else `E`). When this exceeds
  the budget (60 USD), the harness logs a warning and **stops at that run
  boundary** (exit code 3, `budget_pause` in the manifest) for an owner
  decision. It continues only when rerun with a raised `--budget-usd` or
  with `--accept-overrun`, both owner decisions that the report lists.
  The results manifest keeps their history across every invocation
  (`budget_events`): the registered budget and reserve, each invocation's
  budget and `--accept-overrun`, every pause with its projection, and the
  K1 check (A1.7). Earlier entries are never removed.
  Nothing is dropped, shortened or rerun for budget; a pause is an
  interruption between runs, like an infrastructure fault (§7.3).
- The same projection is shown to the operator at any time (`status`, with
  the raised budget when there is one), with the live speed of a run in
  progress. K1 "money" (A1.7) uses the same projection.

### A1.6 Tuning

- The grids, the `smoke` preset, 3,000 steps, dev seed 900, the selection
  rule and the reruns on 901 and 902 are those of §9. Tuning runs train
  only (selection reads the final `val_bpb` from the training log; no
  evaluation is run). For "the median value" of a two-value list in the
  no-finite-configuration fallback, the smaller value is used (`gamma_inf`
  0.05, `theta` 1, `rho` 0.25).
- **Projected tuning cost.** The full grids are 32 smoke runs plus 8
  reruns, projected from the probe's `smoke` seconds per step on the chosen
  GPU (each B configuration at its own `n_inf`; each rerun at its arm's most
  expensive configuration) with the same `o` (the smoke validation pass
  runs every 100 steps) and price.
- **Reduction rule (fixed now).** If the full-grid projection exceeds an
  **8 USD** share, every arm whose grid has more than 6 configurations keeps
  only the configurations whose level indices (the 0-based position of each
  value in its §9 list) sum to an even number. This half fraction keeps
  every value of every hyperparameter, and for B every `lr` with every
  `n_inf` once. B and C go from 12 to 6 configurations; A and D (4 each)
  are unchanged. The kept configurations (1-based positions in the
  lexicographic order of the §9 table, `lr` first):
  - B: 1 (3e-4, 4, 0.05), 4 (3e-4, 8, 0.2), 5 (3e-4, 16, 0.05),
    8 (1e-3, 4, 0.2), 9 (1e-3, 8, 0.05), 12 (1e-3, 16, 0.2);
  - C (`lr`, `theta`, `rho`): 1 (3e-4, 1, 0.25), 4 (3e-4, 2, 0.5),
    6 (1e-3, 1, 0.5), 7 (1e-3, 2, 0.25), 9 (3e-3, 1, 0.25),
    12 (3e-3, 2, 0.5).
- Disk: once a tuning run has finished, only its last checkpoint is kept
  (selection reads the training logs only; a resume needs only the last
  checkpoint). Tuning runs are development runs; the study keeps every
  checkpoint (A1.1).
- The dev data for tuning are prepared on the pod with the §4 recipe
  (`--small`). Their manifest sha256 is recorded in `FREEZE.md`; if it
  differs from the §4 value (the downloads can change), the report says so.

### A1.7 Contingency K1 at the 20,000-step budget (replaces the K1 text of §6)

- **K1 (time).** If the median seconds per step of A101 over steps 500 to
  1,500 project more than 72 h for the `FREEZE.md` steps, A101 is stopped at
  step 1,500 and the steps of all 12 runs are set to
  `min(FREEZE steps, floor(48 h / s_per_step / 1000) * 1000)` (at least
  10,000; if fewer would be needed, the study stops there and the owner
  decides).
- **K1 (money).** If at step 1,500 of A101 the A1.4 projection, with A's
  measured seconds per step and the other arms' probe seconds per step
  multiplied by A's measured-to-probed ratio, exceeds the budget, A101 is
  stopped at step 1,500 and the steps of all 12 runs are set by the A1.4
  rule with those numbers (at least 10,000; if 10,000 do not fit, the study
  stops there and the owner decides).
- If both fire, the smaller step count applies. In every case `FREEZE.md`
  gets the new `"steps"` and is committed, A101 restarts from scratch in a
  new results directory, and the report lists "planned contingency
  invoked". The decision uses A's speed only, before any other arm has run.
- **Applied automatically.** The harness applies both checks itself during
  A101: once A101's training log reaches step 1,500 it computes them from
  the logged step times (step and wall-clock only, never a loss) and, if
  either fires, stops A101 at the next step boundary with a checkpoint,
  records the decision and the step count it gives in the results manifest
  and exits with code 4 for the owner. If neither fires, A101 continues and
  the check is recorded. The decision rule above is unchanged; only who
  applies it is.

### A1.8 Compute numbers (replaces the numbers of §6 where they differ)

- Hardware: one rented GPU type (A1.3), allowed by §6; the RTX 2060 Super
  is no longer used for the study.
- The wall-clock cap stays `min(72 h, 3 x W_A101)` per run.
- No `s1` timing exists at this amendment (HARD RULE), so the time of the
  study is known only after the probe: `training + evaluation` hours of
  A1.4. The 60 USD budget bounds it. At a price of `r` USD per pod-hour (the
  price the operator enters from the deploy page; no price is assumed here)
  it buys `60 / r` pod-hours in all, of which `60 / (1.15 r)` remain after
  the 15% reserve, for all phases together (setup, probes, tuning, study,
  evaluation). For example, at a hypothetical 0.50 USD/h that is 120
  pod-hours in all and about 104 after the reserve. `python -m ucm.budget
  plan` prints both numbers for the entered price.
- Checkpoints: 8 per run at 20,000 steps (every 2,500, all kept), about
  130 MB each, plus the last checkpoint: about 1.2 GB per run and 14 GB for
  the study.

### A1.9 Threats added

- **Shorter training.** All conclusions are about a 20,000-step budget (or
  the A1.4 value). A rule that converges more slowly is more disadvantaged
  than it would be at 50,000 steps. Every arm has the same budget.
- **Projection error.** The probe times 120 steps per arm; the evaluation
  allowance is not measured before the study. Both are covered by the
  reserve, the running projection and the pause rule, never by dropping
  anything.

## Amendment 2 (registered before any study run, 2026-12-16)

**Status and reason.** This amendment is added, and committed, before any
study run and before `FREEZE.md` exists (so before tuning is frozen). No
study seed has been used and no cross-arm difference on study data has been
computed. Reason: an **owner decision** to allow running the whole study on
the owner's own GPU, which has no rental cost, as an alternative to the
RunPod path of Amendment 1. Earlier sections and Amendment 1 are not
rewritten; where this amendment changes them, it says so. **Everything not
listed here is unchanged** (the list is in A2.8). In `REPORT.md` this
amendment is listed in the deviations table as "Amendment 2, registered
before any study run".

### A2.1 GPU type: the local RTX 2060 Super is allowed

- The owner's **NVIDIA GeForce RTX 2060 Super** (Turing, compute capability
  7.5, 8 GB, fp16 only, no bf16), in a Windows 11 PC running the study in
  **WSL2 Ubuntu 24.04**, is an allowed GPU type for the whole study: the
  timing probe, tuning, all 12 study runs and their evaluations. It is an
  alternative to the rented types of A1.3, chosen by the owner.
- This reverses, by owner decision, the sentence of A1.8 that the RTX 2060
  Super is no longer used for the study. Section 6 had allowed it from the
  start.
- **One GPU type for the whole study, never mixed** (section 6). Either the
  local GPU or one rented type chosen by A1.3. `FREEZE.md` records the type
  as before (`"gpu"`, the device name the probe recorded), and the harness
  refuses a study on another GPU and a resumed study on a GPU other than the
  one it started on (A1.3, unchanged). The one exception is the switch in
  A2.3, which happens before any study run result exists and restarts A101.
- Step-by-step guide: `experiments/s1/LOCAL_WSL.md`; script
  `scripts/local_s1.sh` (the RunPod script in local mode).

### A2.2 Price and budget

- The price `r` of A1.4 is the **electricity cost per hour** of the machine,
  entered by the operator: the machine's power draw under load in kW times
  the tariff per kWh (for example, 0.30 kW x the tariff). No price is
  assumed here.
- The A1.4 budget rule (60 USD, 15% reserve, the formula, the 10,000-step
  floor), the spend ledger and the pause rule of A1.5 apply unchanged, with
  that price. A1.3's choice between types does not apply: there is one
  candidate. The plan prints the per-arm seconds per step, the step budget
  and A101's projected training time.

### A2.3 Time is the binding limit

- At electricity prices the money rule is unlikely to bind. The binding
  limits are time: the wall-clock cap of section 6 (`min(72 h, 3 x
  W_A101)` per run, unchanged; a capped run is evaluated there and stays in
  the analysis) and contingency K1 (time) of A1.7.
- K1 is applied automatically by the harness at step 1,500 of A101, with the
  10,000-step floor, exactly as in A1.7 (exit code 4 when it fires).
- **If K1 would reduce the steps** (or would need fewer than 10,000), the
  owner decides between:
  (a) the K1 step count on the local GPU: `FREEZE.md` gets the new
  `"steps"` and is committed, and A101 restarts from scratch in a new
  results directory (A1.7); or
  (b) the RunPod path of Amendment 1 instead, in full: the rented type is
  probed and chosen by A1.3 and A1.4, the tuning of A1.6 runs again on that
  type (A1.3, unchanged: tuning, all 12 study runs and their evaluations
  run on that one type), and a new `FREEZE.md` gets that type's tuning
  selection, `"gpu"`, `"usd_per_hour"`, `"projection"`, `"steps"` and
  `"micro_batches"` (committed). The spend recorded so far in the local
  ledger counts as spent. The tuning done on the local GPU is development
  only and is not used by the study.
- Path (b) is allowed only at this point: after a K1 stop, which happens at
  step 1,500 of A101, before any other run has started and before any
  evaluation exists. **A K1 stop restarts A101 from scratch in either case**
  (A1.7), in a new results directory, so no trained step and no output of
  the stopped A101 enters the study; the K1 decision uses A's step times
  only, never a loss. The owner may also take path (b) before tuning, when
  the plan already shows that A101 would project more than 72 h (the plan
  then prints a warning with the step count K1 would give).

### A2.4 Contingency K2 made concrete (section 10)

K2 is unchanged in substance ("micro-batching with gradient accumulation (2,
4 or 8 micro-batches); the examples per optimizer step stay the same; FF
negatives are drawn from the full batch before it is split; rows carry their
state as before"). This section fixes how it is detected, recorded and
computed.

**Detection (timing probe, A1.2).** Each probed variant first runs with one
micro-batch. When it runs out of CUDA memory, or when its peak *reserved*
CUDA memory is above **90% of the GPU's total memory** (the headroom rule:
room for allocator fragmentation, the Windows display and the evaluation
passes), it is timed again with 2, then 4, then 8 micro-batches. The
**smallest count that fits** is recorded per variant in `probe.json` with its
seconds per step and peak memory, and every attempt is recorded too.

Two outcomes are kept apart when no count up to 8 fits. (1) A variant that
**ran** at some count (no CUDA out-of-memory error) but whose peak stayed
above 90% at every count did not run out of memory: `probe.json` records
`"out_of_memory": false`, `"headroom_exceeded": true` and the timing of the
**smallest count that ran**; the plan uses that count and time, prints a
warning, and the owner decides before tuning (for example to accept that
count). This is never K3. (2) Only a variant that raised CUDA out-of-memory
at **every** count up to 8 is recorded as `"out_of_memory": true`, with the
wording "K2 exhausted"; for D that is K3 below, for A, B or C an owner
decision. Each
timing is still exactly 150 steps with 30 warm-up steps of the `s1` model on
dev seed 900 with the dev data, and still records timings and memory only.

**Recording.** `python -m ucm.budget plan` uses each arm's seconds per step
at its fitting count (B at the `n_inf` it plans with: 16 before tuning, the
selected one after) and prints the counts. The `FREEZE.md` freeze-json block
carries them as `"micro_batches": {"A": n, "B": n, "C": n, "D": n}`, every
arm given, each n in {1, 2, 4, 8}; a block without the key means 1 for every
arm. The harness validates it in a study and uses each arm's count **for all
three seeds of that arm**. In a study only `FREEZE.md` sets the counts; the
development option `--micro-batches ARM=N` is refused with `--study`. Every
run records its count in `harness.json` and in the trainer's
`manifest.json`, and the results manifest records the counts of all arms.

**Tuning.** Tuning runs the `smoke` preset with one micro-batch. The `smoke`
batch is about a sixteenth of the `s1` batch in positions (8 x 64 text
patches against 32 x 256) on a model of half the width, and the probe times
it as well: if a `smoke` variant needs more than one micro-batch on the
chosen GPU, the plan prints a warning and the owner decides before tuning.

**What micro-batching computes.** Each stream of the batch is split by rows
into n equal micro-batches (the `s1` batches of 32 rows split into 2, 4 or
8), each with its rows' carried state; the new states are put back together
by rows. There is still one optimizer step per batch: one clip, one AdamW
step, one scheduler step, one GradScaler scale per step. Every forward pass
of the model is row-wise (the recurrences run along time within a row; the
memory read, the router, the gates and the plastic fast weights F are per
row and position; dropout is 0). Rows interact only through the reductions
of the loss terms: the means over valid positions (byte CE, latent MSE,
value MSE, the FF terms), the physics obs MSE and the binding cosine divide
by counts over the whole batch; `router_balance` uses the batch's column
fractions (a count) and the batch mean of the router probabilities; `vc` is
a non-linear function of the batch mean and covariance. The implementation
(`ucm/train/micro.py`) keeps all of them whole-batch: a gradient-free first
pass over every micro-batch collects the whole-batch counts and, for vc,
the float64 sums of z and z z^T; in the second pass each micro-batch's
reductions divide by the whole-batch counts, the balance term uses the
whole-batch fractions, and vc is evaluated on the whole-batch covariance in
which the other micro-batches enter as constants, so its gradient with
respect to the micro-batch's own activations is the full-batch gradient (its
value is counted once). Per rule:

- **A (backprop): mathematically identical.** The summed micro-batch
  gradients equal the full-batch gradient.
- **D (backprop + plastic layer): mathematically identical.** The online
  plastic update runs inside the forward pass, per row and in time order,
  so its order and semantics are unchanged, and the gradient through F
  (learned eta and lambda) is that of the full batch.
- **C (Forward-Forward): mathematically identical.** The negatives are made
  by `make_negatives` from the full batch with the step's own RNG (the same
  draws as with one micro-batch) and then split with their rows; the block
  losses use the same whole-batch reductions.
- **B (predictive coding): the registered update, computed in lock step.**
  The inference of all micro-batches advances together: each inference
  iteration first collects the whole-batch vc and balance statistics at the
  current node values of every micro-batch, then takes each micro-batch's
  node gradient against them, with the stream normaliser `n_s` and the head
  denominators of the whole batch. The batch coupling of vc and bal in
  inference is therefore that of the full batch. The backtracking step
  control decides per position on that position's own energy (its node and
  head terms; vc and bal, being batch statistics, were never part of that
  check), and no other row enters it, so each accept or reject is the same
  decision as with one micro-batch. The weight gradient is taken the same
  way at the final nodes.
- **What is not identical, for every rule:** float rounding (the order of
  the additions and the matrix shapes of the micro-batches differ), of the
  same kind as the non-deterministic summation order of the GPU. For B a
  backtracking decision whose energy change lies within rounding of its
  threshold can come out the other way; that halves one position's step, as
  a different summation order of the full batch could. The unit tests bound
  the differences on the `tiny` preset (`tests/test_amendment2.py`).
- **How large rounding is for B at the registered settings.** At the
  registered PC settings (8 inference iterations, backtracking, state step
  0.1) the weight gradient of B is sensitive to *any* rounding change at
  the level of 1e-3 to 1e-2 of its largest element, whether the change
  comes from micro-batching or from the GPU's summation order. On the
  `tiny` preset, 2 or 4 micro-batches move it by about 1.5e-3 with the same
  number of rejected backtracking steps, while noise of one rounding unit
  in the initial nodes with one micro-batch moves it by 3e-2 to 6e-2 and
  flips a few of about 100 backtracking decisions. The unit test at these
  settings bounds the micro-batched difference by that measured
  one-micro-batch rounding spread and requires the same number of rejected
  steps; "rounding level" for B means this level.
- **Cost.** The first pass is an extra gradient-free forward per micro-batch
  (for B one extra energy evaluation per inference iteration), so an arm with
  more than one micro-batch is slower per step. The probe measures it at
  that count and the plan uses that time. The logged loss is the full-batch
  loss. The per-level diagnostics that section 3.5 lists as secondary
  metrics (next-latent MSE, `y_std_min`, moment rate, router entropy,
  column usage; for C also the FF terms) are non-linear in the batch, so a
  mean over micro-batches would not equal them. On every log step they are
  therefore computed by **one gradient-free forward pass of the whole
  batch** with the step's carried state and the parameters before the
  update: the same values as with one micro-batch, comparable across arms
  whatever their counts (the probe's timed steps include this pass). Only
  if that pass itself runs out of CUDA memory does the step log the mean
  over its micro-batches instead, marked `k2/diagnostics_micro_mean`; the
  report lists such steps as not comparable. The adaptation steps of
  section 3.4 and the evaluation use one micro-batch (their batches are a
  few rows).

**During the study.** A CUDA out-of-memory stop during a study run is an
interruption, like an infrastructure fault (section 7.3), not a crash under
the divergence rule: the trainer rolls the step in progress back and writes
a checkpoint, and rerunning the same command resumes the run exactly. If it
recurs with the frozen count, the operator stops and tells the owner: that
is an unplanned deviation (section 12), outside K2. No change of an arm's
count during the study is registered here, and different seeds of one arm
never run at different counts. The harness refuses to resume a study whose
`FREEZE.md` changed after the first study run (section 9), so changing a
count means a new `FREEZE.md` and a new results directory: the study then
restarts from A101 with all 12 runs, and the report lists it as a
deviation.

**K3 unchanged:** D still raising CUDA out-of-memory at every count up to
8 micro-batches falls back to "D-fixed" (section 10). A headroom miss alone
(outcome 1 under Detection) is not out of memory and never invokes K3. Invoking K2 for any arm is listed as "planned
contingency invoked", with the counts.

### A2.5 Software environment on the local GPU

- The same code, fp16 autocast and never bf16 (Turing has none). The setup
  script builds the venv with the PyTorch `cu128` build and checks, before
  any download, that PyTorch sees the GPU, that the GPU's `sm_75` is in
  `torch.cuda.get_arch_list()` and that an fp16 matrix product runs on it;
  if not, it uses the `cu126` build (`UCM_CUDA_TAG=cu126`). The NVIDIA
  driver is the Windows driver (WSL2 passes it through); no Linux driver is
  installed inside WSL.
- One PyTorch build for the probe, tuning and the whole study; the probe
  and every manifest record the torch and CUDA versions.

### A2.6 Running on a personal computer

- The machine must not sleep during runs, and the GPU is not used for
  anything else while the study runs (timings feed K1, the cap and the
  wall-clock metrics).
- Interruptions (a reboot, a Windows update, a closed terminal) are
  interruptions in the sense of section 7.3: rerunning the same command
  resumes from the last checkpoint. The wall-clock cap counts the training
  segments only, not the time the machine was off; the ledger counts
  electricity only while a phase runs.
- **How a cut-off segment is counted.** While a run trains, the harness
  writes the training time of the segment in progress into that run's
  `harness.json` every 60 seconds. A reboot, a power loss or a killed
  process leaves that segment open; the next run of the same command
  closes it with its last recorded time (status "killed", at most 60 s
  short) before it resumes, so the wall-clock cap, `W_A101` and the
  `train_wall_s` metric include it. The steps after the last checkpoint
  are trained again and their time counts again, as for a crashed segment.
- Disk: about 40 GB in the WSL virtual disk (the estimate of RUNPOD.md
  section 2). That virtual disk grows on the Windows drive (normally C:),
  so the free space that matters is the Windows drive's, which Linux's own
  free-space figure does not show: setup checks the Windows drive as well
  and refuses when it cannot hold what is still to come; study and status
  warn when it runs low.

### A2.7 Threats added

- **Time.** On this GPU the study may take weeks. The absolute 72 h part of
  the cap may bind for arms slower than A; a capped run stays in the
  analysis (section 6). K1 may reduce the steps of every arm equally
  (A2.3).
- **A shared consumer machine.** Other GPU use, thermal throttling and
  power settings change step times; they affect the wall-clock metrics, K1
  and the cap, never the training examples or the update.
- **Micro-batching.** Rounding-level differences only (A2.4; for B at the
  registered settings that level is about 1e-3 of the gradient); an arm
  that uses K2 is slower per step, which the wall-clock analysis reports.

### A2.8 Unchanged

The question, the four arms and their rules, every held-equal setting, the
`s1` preset, the data and splits, the seeds, all metrics, the evaluation
protocol, the statistics, the gates, the hypotheses, the decision rule, the
step budget rule and floor of A1.1 and A1.4, K1 (A1.7) and K3, the tuning
grids and selection (section 9, A1.6), A1.3's rule that tuning and the
whole study run on one GPU type (also on path (b) of A2.3, which tunes
again on the rented type), the HARD RULE and its exceptions. No
arm, seed, metric or test is ever dropped.

### A2.9 Measurement note on rounding across machines (added 2026-12-16, before any study run)

The rounding figures for micro-batching in A2.4 and A2.7 ("about 1.5e-3",
"about 1e-3") were measured on the development CPU. The same unit tests on
the owner's PC (another CPU and PyTorch build, so another summation order)
gave, on the `tiny` preset:

- B at the registered PC settings with 4 micro-batches: a weight-gradient
  difference of 8.6e-3 of the largest element, inside that machine's
  one-micro-batch rounding spread of 6.0e-2. The A2.4 criterion (inside the
  measured spread, the same number of rejected backtracking steps) is the
  one that applies; 8.6e-3 is within the 1e-3 to 1e-2 level A2.4 names.
- B at 1 or 2 inference iterations: up to 2.1e-4 (1.4e-5 on the
  development CPU).

The unit-test limits are set between these honest differences and those of
deliberately wrong splits (per-micro-batch normaliser, vc or router balance:
at least 1.3e-3 at 1 or 2 iterations, at least 5.9e-2 or a changed number of
rejected steps at the registered settings); see `tests/test_amendment2.py`.
Nothing about the study changes: the rules of A2.4 stand as written.


## Amendment 3 (registered before any study run, 2026-12-17)

**Status and reason.** This amendment is added, and committed, before any
study run, before tuning and before `FREEZE.md` exists. No study seed has
been used and no cross-arm difference on study data has been computed. No
timing of the `s1` model exists from the owner's GPU: the owner's timing
probe (A1.2, A2.1) was stopped by the Linux out-of-memory killer while it
padded the memory bank to the study size, before its first timed step.
Reason: the memory bank as the code stored it cannot fit the 8 GB RTX 2060
Super of A2.1, and building it, and the evaluation's fact memories, at the
study size needs more host RAM than the owner's PC gives WSL2 (11 GiB).
Measured sizes (development machine, CPU; dev/smoke, not study): the study
data's manifest counts 818,884 training facts; the small dev data has 1.153
bank entries per training fact (5,178 entries for 4,490 facts, symmetric
inverses included), so the study bank has about 944,000 entries of
K = 1024. Stored as float32, its keys and values take 7.7 GB on the GPU and
the reader's cached unit-norm copies another 7.7 GB; contingency K2 (A2.4)
shrinks only the activations, not the bank. Earlier sections and
Amendments 1 and 2 are not rewritten; this amendment changes how numbers
are stored and copied, never what they are. **Everything not listed here is
unchanged** (A3.6). In `REPORT.md` this amendment is listed in the
deviations table as "Amendment 3, registered before any study run".

### A3.1 Bipolar codes stored as int8 in the memory bank

- Every key and value of the study's memory bank is exactly +1 or -1
  (`hv_kind` "bipolar", section 2; checked on the real small-data training
  bank). When every key and value of a bank is exactly +1 or -1,
  `MemoryBank` stores them as **int8** (1 byte per element instead of 4);
  otherwise (an `hv_kind` "real" bank, or anything else) as float32 exactly
  as before. Each row's norm is kept in float32, computed exactly as before
  (the norm of the float32 row, clamped at 1e-8).
- The reader never holds a full float copy of an int8 bank. It rebuilds each
  scoring chunk of 4,096 rows, and the k rows it selects, as the float32 row
  divided by its float32 norm: the same values, the same division and the
  same clamp as the cached unit-norm rows of before.
- At the study size the bank then takes about 1.9 GB on the GPU (int8 keys
  and values, float32 norms and the ids: 2,064 bytes per entry, measured)
  instead of about 15.5 GB.

### A3.2 Reads, losses and gradients are bit-identical

- An int8 +1 or -1 converts to exactly the float32 +1 or -1. The sum of
  squares of a +1/-1 row is the integer K in any order of addition, so its
  norm is the same number as before (for K = 1024 exactly 32, and every
  unit element exactly +1/32 or -1/32); the division is element-wise. So
  every rebuilt unit row equals the cached one bit for bit, the similarity
  products receive equal operands of the same shapes, and the similarities,
  the top-k selection (ties included), the entry ids, the weights, the read,
  every loss and every gradient are the same numbers as with the float32
  bank. Nothing is approximated.
- Proven by `tests/test_compact_bank.py`, which keeps a verbatim copy of the
  float32 `MemoryBank` and `MemoryReader.forward` of before as the
  reference and requires `torch.equal`:
  `test_compact_reads_equal_the_float32_reads_small_chunks` and
  `test_compact_reads_equal_the_float32_reads_study_shapes` (random banks of
  1, k-1, chunk-1, chunk, chunk+1 and 3 x chunk + 7 entries: reads, ids,
  weights, top similarity, gradients of W_q, W_o and the input),
  `test_compact_reads_with_exact_similarity_ties` (duplicate keys inside a
  chunk and across chunk boundaries, also with a norm that is not a power
  of two), `test_real_small_data_training_bank_is_compact_and_reads_identically`
  (the real small-data training bank: same entries, order, ids and codes;
  equal reads), `test_training_steps_are_identical_with_the_old_float_bank_and_the_compact_bank`
  (three training steps of each arm A, B, C and D on the `tiny` preset,
  dev seed 905: equal losses, loss terms, gradients, parameters and carried
  state), `test_real_valued_bank_keeps_the_float32_path`, and
  `test_compact_reads_equal_the_float32_reads_on_cuda` (the same equality
  on the GPU, also inside fp16 autocast; it runs where a CUDA GPU is
  present, so in the test suite of `setup` on the owner's PC).

### A3.3 Host RAM: fact memories, codebooks, clean-up and reads

Every place that builds or reads a study-size fact memory keeps one compact
copy of the +1/-1 codes and makes no float32 copy that the code of before
did not make; every value it returns is the same:

- `AssociativeMemory` (bipolar) keeps its codes only as the packed bits it
  always stored (1 bit per element) and decodes rows exactly to the
  float32 +1/-1 codes when asked (`get`, `read`, `history`, edits); the
  float32 RAM copy of every code is gone. An in-RAM memory (all of the
  study's) keeps its entries' metadata in its RAM dict only: the copy in
  its in-RAM sqlite `entries` table was never read back. History, evidence
  and retraction logs are unchanged; the strings of the entries' source
  pointers are shared (`sys.intern`, equal values). Real-valued memories
  keep their float32 cache.
- Exact block scoring. When the query is itself +1/-1 and K is a power of
  4 (the study's K = 1024; the reasoner's key codes and the clean-up of
  retrieved values are such queries), every score is an exact float32
  number: both norms are exactly 32, every normalised element exactly
  +1/32 or -1/32, every product exactly +1/1024 or -1/1024, and every
  partial sum a multiple of 1/1024 of magnitude at most 1, which float32
  holds exactly. Any order of the additions (BLAS blocking, threads, FMA)
  then gives the same number, so `read` and the clean-up score such queries
  in blocks of 16,384 rows with scores bit-identical to the one product
  over the whole pool or matrix, and no float32 copy of the whole pool or
  matrix exists.
- Any other query (a learned-parse slot code, or a K that is not a power of
  4, such as the `tiny` and `smoke` presets) is scored as before with one
  float32 matrix, normalised in place instead of into a second copy: the
  same values go into the same matrix product. (Scoring such a query in
  pieces would change the last bits of its scores: the BLAS matrix product
  depends on the shape it is given and on the number of threads, measured
  on the development CPU.)
- The codebooks cache bipolar vectors as packed bits. Reasoners over the
  same labels share one packed entity clean-up matrix (before: every
  reasoner held its own float32 matrix and every clean-up made a second
  normalised copy). Same values, same matrix products, same answers.
- The align stream of the training batches (every arm) keeps no cache of
  codes of its own: it takes each batch's codes from the codebook's packed
  bits (`Codebook.get_many`), the same float32 +1/-1 values as the float32
  copy of every code it had drawn that it kept before (about 5,000 bytes per
  code, measured below). Same batches.
- `MemoryBank.from_memory` fills one preallocated int8 tensor per table in
  blocks; the training bank drops its fact rows before the bank is built;
  the evaluation reads each fact file line by line into the memory instead
  of as a list. Same entries, same order, same ids, same readable filter.
  This covers the training bank of every arm, the evaluation's train memory
  and bank, the open-book memory, and the adaptation memory and bank of
  section 3.4 (in `ucm.eval.run` and in the harness).
- Proven equal by `test_bipolar_memory_keeps_packed_rows_only_and_decodes_exactly`
  (`read` ids, scores bit for bit and order against the old read, with
  ties and every filter), `test_exact_bipolar_scores_condition`,
  `test_blockwise_scores_of_bipolar_queries_equal_the_float32_scores`
  (block sizes 1, 7, 4,096 and 16,384, ties across blocks, K = 1024, 256,
  64 and the fallback K = 128), `test_reads_of_the_real_small_data_memory_equal_the_old_reads`
  (the real small-data fact memory at K = 1024),
  `test_in_ram_memory_keeps_entry_metadata_in_its_dict_only`,
  `test_packed_bits_unpack_exactly`, `test_codebook_packed_cache_and_compact_matrix_are_exact`,
  `test_similarity_of_compact_matrices_equals_the_float32_similarity`,
  `test_reasoner_with_the_compact_entity_matrix_answers_as_with_the_float32_one`
  (QA traces of the small dev data and learned-parse checks against a
  reasoner holding the float32 matrix of before) and
  `test_align_batches_equal_the_old_cached_batches_without_a_float_code_cache`
  (300 align batches of the small dev data with the `s1` align settings,
  and a real-valued codebook: every tensor equal to the batches of the
  code before). On the development machine (dev/smoke, not study) a `tiny`
  harness run of every arm on the small dev data (dev seed 905, 6 steps,
  training, the whole evaluation and the adaptation protocol), once with
  the code before this amendment and once with it, both written to the
  same output path, gave the same results: every loss, metric, prediction
  and checkpoint tensor is equal. Of its 71 files, 33 are byte-identical;
  in the other 38 only time stamps, timing columns, the measured peak
  memory (lower with this amendment), the git commit and dirty fields and
  the recorded path of the code checkout differ.
- Measured on the development machine (CPU, one process as in a study
  run; dev/smoke, not study). Every figure is peak or resident host RAM in
  GiB (2^30 bytes), from measurements in MiB, at 400,000 bank entries or
  fewer and extrapolated linearly to the study bank's 944,173 entries
  (no bank of the study size was simulated for these figures):
  - Training: data made of 77 renamed copies of the small dev data's
    facts and alignment sentences (398,706 bank entries). Building the
    training bank peaks at 1.89 GiB; with the align stream (`s1`
    settings) then drawing 24,000 batches the process stays at 1.67 GiB
    from the 300th batch to the last. Extrapolated (x 2.37): 4.5 GiB peak,
    4.0 GiB steady. The align stream of the code before grew by 0.70 GiB
    over the same 24,000 batches (151,967 cached codes) and was still
    growing. The text and physics streams, whose size does not depend on
    the facts, are not included.
  - Evaluation: synthetic facts (400,000 training entries; the dev data's
    ratios of heldout and adaptation facts and of entities). The train
    memory and its bank, the template and learned reasoners with their
    reads, clean-ups, learned-parse slot checks and a calibration batch of
    64 queries, the open-book memory with the same, then the host steps of
    the adaptation protocol (section 3.4: the adaptation memory and its
    bank next to the train memory, the reference questions, their gold
    answers from both sets of triples, the adaptation reasoners' reads and
    learned-parse slot check). The open-book steps peak at 3.05 GiB. The
    adaptation protocol peaks higher: the reference questions stay
    resident (+0.29 GiB), its learned-parse slot check reaches 3.23 GiB
    and a calibration batch there 3.30 GiB, the measured maximum of the
    evaluation. Extrapolated (x 2.36): 7.2 GiB for the open-book steps and
    7.8 GiB for the adaptation protocol, the figure used in A3.5.
  - The code before this amendment, in the same evaluation measurement at
    30,000 entries: 1.88 GiB against 0.49 GiB with this amendment, with
    equal read hops, clean-ups, learned-parse checks and calibration
    similarities (equal hashes).
  - These figures leave out the CUDA runtime and the model.
- The probe's padding (A1.2) is drawn in int8 blocks, without int64 or
  float intermediates; its random values differ from those drawn before
  (another generator call), which does not matter: the probe records
  timings and memory only. `probe.json` now also records the peak host RAM
  of the probe (`host_peak_rss_mb`) and the bank's bytes on the GPU
  (`bank_device_mb`) of every variant.

### A3.4 Scope

This applies to every arm (A, B, C, D), to training, evaluation and the
adaptation protocol, to the timing probe, tuning and the study, and to both
paths: the local RTX 2060 Super of Amendment 2 and the RunPod path of
Amendment 1. The same code runs on both.

### A3.5 RAM check in local mode

WSL2 gives Linux half of the PC's RAM unless `.wslconfig` sets more. In
local mode, `setup` and `probe` warn (they do not stop) when Linux has less
RAM than the study needs (`MemTotal` in `/proc/meminfo` below 95% of
10 GiB, that is 9.5 GiB, as the kernel keeps a little of the configured
size), and point to `LOCAL_WSL.md` section 1.6
(`C:\Users\<you>\.wslconfig`, `[wsl2]`, `memory=...`). The 10 GiB is the
evaluation peak of A3.3 extrapolated to the study size (7.8 GiB) plus an
allowance of 1.5 GiB for the CUDA runtime and the model on the host,
which could not be measured on the development machine (no GPU),
rounded up. The probe's `host_peak_rss_mb` measured on the owner's PC
(with the `s1` model and the CUDA runtime) is reported in `REPORT.md` in
place of this allowance. The check only warns, so this changes no run.
The owner's 11 GiB (plus swap) passes it. The RunPod path is unchanged.

### A3.6 Unchanged

Everything else, including all of A2.8: the question, the four arms and
their rules, every held-equal setting, the `s1` preset (`hv_dim` 1024,
`memory_top_k` 8, `memory_chunk` 4096, `memory_temperature` 0.1,
`hv_kind` "bipolar"), the data and splits, the bank's entries and ids, the
seeds, all metrics, the evaluation protocol, the statistics, the gates, the
hypotheses, the decision rule, the step budget rule and floor, K1, K2 (it
stays available for the activations) and K3, the tuning grids and
selection, A1.3's one-GPU-type rule, the HARD RULE and its exceptions. No
arm, seed, metric or test is ever dropped.


## Amendment 4 (registered before any study run, 2026-12-19)

**Status and reason.** This amendment is added, and committed, before any
study run, before tuning and before `FREEZE.md` exists. No study seed has
been used and no cross-arm difference on study data has been computed.
Reason: two **owner decisions** for the local RTX 2060 Super of Amendment 2,
taken after the owner's timing probe (A1.2, A2.1, with the int8 bank of
Amendment 3) had measured the first arms. The probe output on the owner's PC,
quoted here as the owner reported it (timing probe, not study: dev data,
seconds per step and memory only; measured with the exact float32 memory
scoring, before this amendment):

- `s1 A: 5.6458 s/step, peak 6703 MB, bank 1859 MB on cuda, peak host RAM 2066 MB`
- `s1 B@inference_iters=4: 44.1902 s/step, peak 5610 MB, bank 1859 MB on cuda, peak host RAM 2344 MB`
- `s1 B@inference_iters=8: 76.4083 s/step, peak 5614 MB, bank 1859 MB on cuda, peak host RAM 2406 MB`
- B at 16 inference iterations, C, D and the `smoke` preset were not yet
  measured when this amendment was written.

From these numbers alone (no overhead, no evaluation): A101 needs about
20,000 x 5.6458 s = 31.4 h, so K1 (time) would not fire and the cap of
section 6 would be `min(72 h, 3 x 31.4 h)` = 72 h. B needs 44.19 to 76.41 s
per step, 245 to 424 h per run, so the cap would stop every B run after about
5,870 (4 iterations) or 3,390 (8 iterations) of its 20,000 steps. At the
owner's electricity price of 0.075 USD per hour the 60 USD budget buys 800
machine-hours, and the three B runs alone at 8 iterations need about 1,270 h
(about 96 USD), so the pause rule of A1.5 would stop the study. About 99% of
a step is the memory scoring (section 2: `1024 x N_mem` multiply-adds per
patch against 9.1 million for the network; with N_mem about 944,000).

The owner decided: (1) on the local path there is no time limit and no
budget limit, so every run trains its full registered steps however long it
takes; (2) the memory scoring on CUDA uses an fp16 pre-search on the GPU's
tensor cores followed by an exact float32 rescoring. Earlier sections and
Amendments 1 to 3 are not rewritten; where this amendment changes them, it
says so. **Everything not listed here is unchanged** (A4.3). In `REPORT.md`
this amendment is listed in the deviations table as "Amendment 4, registered
before any study run".

### A4.1 The local path has no time and no budget limit

- **What changes.** On the local path of Amendment 2 only, a study whose
  `FREEZE.md` freeze-json block carries `"local_limits": "none"` runs with
  **no wall-clock cap** (section 6 and A1.8; no run is ever flagged
  `capped`), **no contingency K1** (A1.7 and A2.3: neither K1 time nor K1
  money is checked at step 1,500 of A101) and **no budget pause** (A1.4 and
  A1.5: no pause at any run boundary, so `--budget-usd` and
  `--accept-overrun` are never needed and have no effect). Every run of every
  arm trains its `FREEZE.md` `"steps"` (20,000), however long it takes.
- **Where it is valid.** The harness accepts `"local_limits"` only with the
  value `"none"` and only when `FREEZE.md`'s `"gpu"` is the RTX 2060 Super of
  A2.1; any other value, or the field with another GPU, is refused before
  anything is written. Without the field the harness behaves exactly as
  before (the RunPod path of Amendment 1, unchanged: cap, K1, budget rule
  and pause rule).
- **Plan.** On the local path the plan (`local_s1.sh plan`, `python -m
  ucm.budget plan --local`) keeps the registered 20,000 steps whatever the
  projection (the step reduction of A1.4 is a budget rule), plans the full
  tuning grid of section 9 (the 8 USD tuning share and the reduction rule of
  A1.6 are budget rules), prints the projected hours of every run, of every
  arm and of the whole study instead of the 72 h and K1 lines, and its
  freeze-json fragment carries `"local_limits": "none"`. The projected
  electricity cost is printed as information.
- **Why.** The owner decision above: on the owner's own machine time and
  electricity cost are not limits; what matters is that every arm gets the
  same registered training.
- **What stays.** The primary budget of section 6 is still equal training
  examples: every run of every arm trains the same 20,000 batches per seed
  (A1.1). The spend ledger of A1.5 still records the electricity of every
  phase, and `status` shows the spend, the hours still to run (at the
  measured speeds) and every run's step. Resume after any interruption
  (section 7.3), the accounting of cut-off segments (A2.6; their time still
  counts in `train_wall_s`), the push of the small results after every run,
  the run order, K2 and K3, the divergence rule and the evaluation are
  unchanged. The wall-clock metrics of section 3.3 and the equal-wall-clock
  analysis of section 3.5 are still reported, descriptively, as before;
  `W_A101` is no longer used on the local path.
- **Threats added.** The study takes weeks to months of running time on one
  consumer PC (the plan prints the projection), so more interruptions are
  likely; each is an exact resume (section 7.3). Arms slower than A are no
  longer cut by the cap, so no arm is evaluated at fewer steps than another.

### A4.2 fp16 pre-search with exact float32 rescoring of the memory read

- **Definition.** Whenever the memory reader runs on CUDA, the selection of
  the k = 8 entries of a read (section 2; `MemoryReader`) takes two stages:
  1. **Pre-search.** Every key is scored by an fp16 matrix product on the
     tensor cores with **fp32 accumulation**: the unit keys in fp16 (an int8
     +1/-1 code times the fp16 reciprocal of its row norm; for K = 1024 that
     is exactly +1/32 or -1/32, which fp16 holds exactly; a float bank's unit
     rows rounded to fp16) against the unit queries rounded to fp16. The
     product is `torch.mm(q, k.T, out_dtype=torch.float32)` (fp16 operands,
     fp32 accumulation, fp32 output, the most accurate option) where the
     installed PyTorch provides it, else `torch.mm` on fp16 with fp32
     accumulation and fp16 output; both run with the cuBLAS reduced-precision
     reductions and fp16 accumulation switched off for the duration of the
     product (`allow_fp16_reduced_precision_reduction` and, where present,
     `allow_fp16_accumulation` set to False and restored afterwards). Which
     of the two runs is decided once per process by a capability check (an
     8 x 8 fp16 product with `out_dtype`), never by an error of a real score
     block: an out-of-memory error is raised as before (K2) and never
     switches the product to fp16 output. Keys
     are scored in blocks of `256 MB / (4 n)` rows for n queries (8,192 rows
     for the 8,192 text queries of an `s1` step, 32,768 for 2,048; at least
     the 4,096 rows of `memory_chunk`); each block's top M are merged into a
     running top **M = 64** per query. In every block and in every merge the
     top M are those of the order (score descending, row ascending): the
     block's `torch.topk`, and, for the queries whose M-th kept score is
     shared by more entries of the block than were kept (a group of equal
     scores cut at the M-th place), a stable descending sort of that query's
     block scores; the merge puts the candidates in row order and then sorts
     them stably by score. So a group of exactly equal pre-search scores is
     never cut at an unspecified member, however large it is (also larger
     than M) and however many blocks it spans.
  2. **Exact rescoring.** The M candidates of each query are scored in
     float32 with the element-wise formula the reader already uses for the k
     selected similarities (`(q[:, None, :] * keys).sum(-1)`), in query chunks
     whose float32 candidate keys take at most 64 MB (256 queries at M = 64,
     K = 1024), and the k best are kept. Exactly equal scores are ordered by
     row here too. Since the bank's entry ids ascend with its rows, a tie
     goes to the **lower entry id** in both stages: among entries with equal
     keys a read always prefers the lower entry ids, whatever the size of the
     group and across blocks, provided equal keys get bit-equal pre-search
     scores. That held in every test and measurement with the CPU
     emulation; on CUDA it holds when the GEMM gives equal rows equal
     outputs, which `bench-read` checks on the GPU with planted groups larger
     than M (below).
  Everything after the selection (the similarities with gradient, the
  softmax weights, the values, the read r, the entry ids, the top similarity
  and every gradient) is computed exactly as before from the selected rows.
- **Scope.** Every arm (A, B, C, D) and every read: training (including B's
  inference reads and C's positive and negative passes), evaluation and the
  adaptation protocol, the timing probe and tuning, on both paths (local and
  RunPod), whenever the reader runs on CUDA. On CPU the reader keeps the
  exact float32 scoring of Amendment 3 bit for bit (its tests are
  unchanged). Settings: `ModelConfig` fields `memory_presearch` ("fp16" or
  "off") and `memory_presearch_m` (M; 0 is off, else at least
  `memory_top_k`). The two fields are one pair: "off" with M = 0, or "fp16"
  with M > 0; `ModelConfig.validate` refuses any other pair (it would
  otherwise run the exact scoring on CUDA without saying so). The `s1` preset has "fp16" and 64: a registered change of
  the `s1` preset of section 2, recorded in every run's config and so in
  `FREEZE.md`'s `"shared_config_sha256"` (gate G2). The `smoke` preset has
  the same settings, so tuning on the GPU reads the memory as the study does;
  the `tiny` preset (unit tests) keeps "off".
- **What can differ from the exact read, and how often.** When the fp16 top
  M of a query contain its exact top k, the pre-search read equals the exact
  read bit for bit: ids, weights, top similarity, r and the gradients of
  `W_q`, `W_o` and the input (`tests/test_presearch.py`:
  `test_presearch_equals_the_exact_read_when_its_candidates_hold_the_top_k`,
  `test_presearch_equals_the_exact_read_at_the_study_shapes`,
  `test_presearch_on_a_real_valued_bank_equals_the_exact_read`,
  `test_presearch_gradients_flow_to_w_q_w_o_and_the_input`,
  `test_rescoring_query_chunks_stay_within_the_byte_bound`). It can differ in
  three ways: (a) a true top-k entry outside the fp16 top M (a near-tie at
  the level of the fp16 rounding); (b) two scores within float32 rounding
  of each other, ordered differently by the exact path's matrix product and
  by the element-wise rescoring; (c) exact ties: entries with equal keys
  (one subject and relation with several objects) have exactly equal
  similarities, and when such a group straddles the k-th place the exact
  path keeps the members that `torch.topk` happens to return first (an
  unspecified order that differs between CPU and GPU), while the pre-search
  path keeps the lower entry ids, also for a group larger than M spread over
  several blocks (`test_presearch_breaks_exact_ties_toward_the_lower_entry_id`,
  `test_presearch_keeps_the_lowest_ids_of_a_tie_group_larger_than_m_across_blocks`,
  `test_presearch_tie_group_of_94_at_the_study_read_settings`).
  In case (c) the weights and similarities are the same numbers, but the
  value of another entry can be read.
- **Measured** on the development machine (CPU, with the fp16 product
  emulated by the same fp16 operands multiplied and summed in float32;
  development measurements, dev/smoke, not study; `scripts/bench_memory_read.py`).
  The exact read is the reader with the pre-search off; `W_o` is random
  (std 0.05) so that r is not zero. "Beyond ties" counts queries whose
  selected entries differ in their float64 cosines, not only among exactly
  equal ones.
  - The real training bank of the small dev data (5,178 entries; 2,810 of
    them, 54%, share their key with at least one other entry; the largest
    such group has 94), 2,048 queries per kind: `text` (memory-level queries
    of a randomly initialised core of the `tiny` width with K = 1024 on real
    dev text, through its own `W_q`; the `s1` model was not run), `model` (a
    randomly initialised `W_q` of the `s1` shape on Gaussian states),
    `random` and `near` (a stored key plus noise of equal norm). Beyond
    ties: 0 queries at M = 16, 32, 64 and 128 for every kind; at M = 8: 6, 5,
    1 and 3 queries (0.29%, 0.24%, 0.05%, 0.15%). Exact ties (c) at M = 64:
    the id set differs in 573, 507, 529 and 501 queries (28.0%, 24.8%, 25.8%,
    24.5%), with the largest |r| difference 0.056, 0.067, 0.065 and 0.040.
    Queries with the same selected set: largest |r| difference 5.2e-8
    (another order of the k additions).
  - Synthetic banks without equal keys: 50,000 entries, 2,048 queries each
    of `random`, `model` and `near`, and 200,000 entries, 1,024 queries each
    of `random` and `near`: no differing id set at M = 16, 32, 64 or 128; at
    M = 8: 5, 5 and 4 queries (0.24%, 0.24%, 0.20%) at 50,000 and 8 and 5
    (0.78%, 0.49%) at 200,000. One `random` query at 50,000 had the same set
    in another order (case b) at every M.
  - A synthetic bank of 50,000 entries in which 35% of the rows copy another
    row's key (2,048 `random` and 2,048 `near` queries): beyond ties 0 at
    M = 16 to 128; exact ties (c) in 29.2% and 28.1% of the queries.
  - **Every differing pick beyond ties is a near-tie of the float32 scores:**
    in all of them the float64 cosine of the entry the pre-search did not
    keep exceeded that of the entry it kept by at most 1.8e-5, against a
    median gap of 2.5e-4 to 8.2e-4 between the 8th and the 9th best entries
    of the same queries.
  - **Tie handling corrected before commit, counts measured again.** A
    first version of the pre-search kept each block's and each merge's top
    M with plain `torch.topk`; for a group of equal keys larger than about
    M - k, which members became candidates then followed `torch.topk`'s
    unspecified order, and a review reproduced reads that missed the lowest
    entry ids of such groups (on CPU, with groups of 20 to 300). Step 1
    above (top M in the order score, then row) corrects this before this
    amendment is committed. Measured again with the corrected code (CPU,
    same commands and seeds; development measurements, dev/smoke, not
    study): the small dev bank gave the same counts as above (exact ties at
    M = 64 in 573, 507, 529 and 501 queries; beyond ties 0 at M = 16 to 128
    and 6, 5, 1 and 3 queries at M = 8), and the 50,000-entry bank with
    copied keys the same 597 and 575 queries (29.2%, 28.1%) at M = 16 and
    64. The tie rule itself: the dev bank's largest group (94 entries) at
    M = 8, 16, 32, 64 and 128, and a synthetic bank of 200,000 entries (35%
    copied keys plus planted groups of 100 and 300; largest group 302
    entries) with 8,192 queries per read (pre-search blocks of 8,192 rows,
    as in the study) at M = 64: the pre-search read the 8 lowest entry ids
    of every group in every check (the exact path did so for the dev bank's
    group, but not for the synthetic groups: `torch.topk`'s tie order).
  - **Why M = 64.** No difference beyond ties was seen at M = 16 or more in
    any of these measurements; 64 leaves a fourfold margin for the study
    bank, which has 4.7 times the entries of the largest measured bank, at
    a small cost (the rescoring is M x K multiply-adds per query, against
    `N_mem x K` for the scoring).
- **On the GPU.** `local_s1.sh bench-read` (dev benchmark, not study) runs
  the same comparison on the owner's GPU with a synthetic int8 bank of the
  study size (944,173 x 1024, 35% of the rows with a copied key, never the
  study data) and the `s1` query counts (8,192 and 2,048), and times the
  exact and the pre-search reads (forward and backward). It also plants two
  groups of 100 and 300 equal keys spread over the bank, reports the
  largest group of equal keys in its bank against M, and checks the tie
  rule on the GPU: for a query equal to each group's key, placed among the
  queries of a read, the pre-search must read the 8 lowest entry ids of the
  group (`tie rule ...`; a line `VIOLATED` is reported to the owner before
  tuning). Its output, with the mismatch rates on the GPU, the GPU's own
  tie order and the tie-rule checks, is reported in `REPORT.md`. The study
  bank's own largest group of equal keys is not counted before the freeze
  (`bench-read` never reads the study data); the tie rule does not depend
  on it. The timing probe runs again with this amendment's code before the
  plan; its timings (not the ones quoted above) go into `FREEZE.md`.
  `probe.json` records the memory read mode each config timed
  (`"memory_read"`: the pre-search setting, M, whether the pre-search ran on
  the GPU and the fp16 GEMM mode); `plan --local` (and so the local `tune`
  phase's final plan and the `FREEZE.md` draft) refuses a probe without it
  or with another mode than the `s1` preset's, such as a probe made before
  this amendment with the exact scoring, and the RunPod plan prints a
  warning for such a probe. Every run manifest records the same read mode
  (`env.memory_read`).
- **GPU memory.** The pre-search holds a score block of at most 256 MB
  (plus, for the tie check of step 1, a one-byte-per-score comparison mask
  of at most 64 MB) and the rescoring at most twice 64 MB at a time, against the exact path's
  128 MB score chunk at 8,192 queries. The probe measures the peak with
  these sizes; K2's headroom rule (A2.4) applies as before.

### A4.3 Unchanged

Everything else, including all of A2.8 and A3.6: the question, the four
arms and their rules, every held-equal setting, the `s1` preset apart from
the two pre-search fields (`hv_dim` 1024, `memory_top_k` 8, `memory_chunk`
4096, `memory_temperature` 0.1, `hv_kind` "bipolar"), the data and splits,
the bank's entries and ids, the seeds, the 20,000 steps per run of A1.1, all
metrics, the evaluation protocol, the statistics, the gates, the
hypotheses, the decision rule, K2 and K3, the tuning grids and selection of
section 9, A1.3's one-GPU-type rule, the RunPod path of Amendment 1 with its
cap, K1, budget rule and pause rule, the spend ledger, the HARD RULE and its
exceptions. No arm, seed, metric or test is ever dropped.

## Amendment 5 (registered before any study run, 2026-12-21)

**Status and reason.** This amendment is added before any study run, before
tuning and before `FREEZE.md` exists. No study seed has been used and no
cross-arm difference on study data has been computed. Reason: an **owner
decision** after the owner's timing probe with the code of Amendment 4 (the
local RTX 2060 Super of Amendment 2, the study-size bank, dev data, timing
only), quoted here as the owner reported it:

- `s1 A: 4.3514 s/step, peak 7081 MB, bank 1859 MB on cuda, peak host RAM 2143 MB`
- `s1 B@inference_iters=4: 31.4488 s/step, peak 6141 MB`
- `s1 B@inference_iters=8: 53.7082 s/step, peak 6142 MB`

So arm B takes most of the study's running time (the owner's estimate: about
5 to 12 weeks in total). The cause is in B's energy, not in the network: every
evaluation of the energy recomputes the memory read from the current node
values (section 2, B: "Every other quantity is recomputed ... That includes
... the memory read"), and every read was a full Amendment 4 pre-search over
the about 944,000 keys of the bank. With the registered backtracking step
control a B step reads the memory `3 + 2 n_inf` times per memory stream (the
forward pass that gives the held state 1, the float32 recompute of the
initial nodes 1, per inference step the energy 1 and the energy at the trial
values 1, then the energy at the final nodes 1): 11, 19 and 35 full searches
at `n_inf` = 4, 8 and 16, against A's one read per stream in its forward
pass.

The owner decided: during B's training-time inference the memory read
**reuses candidates** within a training step (A5.1). Earlier sections and
Amendments 1 to 4 are not rewritten; where this amendment changes them, it
says so. **Everything not listed here is unchanged** (A5.7). In `REPORT.md`
this amendment is listed in the deviations table as "Amendment 5, registered
before any study run".

### A5.1 Definition

- **Candidates.** Per training step and per stream that reads the memory
  (text and align; physics reads none), the first read of B's energy path
  computes the candidate rows: for every query position the top
  **M = 64** bank rows of that read's query. The first read is the read in
  the float32 recompute of the initial nodes (section 2, B, Inference: "Nodes
  start at the forward-pass values, computed in float32 by the same module
  functions"; `train_pc.chained_nodes`): its query is the float32 hidden
  state at the memory level computed from the held previous-step state and
  the forward values, with autocast off, so under `amp` the candidates come
  from this float32 query, not from the fp16 forward pass. On CUDA the
  candidates are stage 1 of Amendment 4 (the fp16 pre-search top M = 64,
  merged over blocks, ties to the lower row, A4.2); on CPU, or with the
  pre-search off, they are the exact float32 top 64 of the exact path's
  scores, with the same tie rule in every chunk and merge. The candidates
  are computed without gradient. That first read then reads with them (on
  CUDA its top k among its own top M are the Amendment 4 read's top k).
- **Every later read of the same step** (every inference iteration, every
  backtracking check at the trial values, the energy at the final nodes that
  gives the weight gradients; under K2 also the passes that collect the
  whole-batch statistics) scores only the 64 candidates of its query
  position, exactly in float32 with the element-wise formula of Amendment
  4's rescoring (`(q[:, None, :] * keys).sum(-1)`), and keeps the top k = 8,
  exactly equal scores ordered by row, so a tie goes to the **lowest entry
  id**. Everything after the selection is computed exactly as before from
  the selected rows: the similarities with gradient, the softmax weights,
  the values, r, the entry ids, the top similarity and every gradient. No
  gradient flows through the candidates or the selection.
- **New candidates every step.** The candidates are computed again at the
  start of every training step from that step's forward values and are
  never carried to another step, another stream or another micro-batch.
  Under K2 each micro-batch computes the candidates of its own rows (a query
  position's candidates depend on that position only).
- **Where it is implemented.** `MemoryReader.candidates` and
  `MemoryReader.forward(h, bank, candidates=...)` (`ucm/model/core.py`);
  `train_pc.chained_nodes`, `stream_read`, `level_mu`, `energy_terms`,
  `pc_forward(memory_candidates=True)` and `micro.pc_micro_step`. Without
  candidates the reader is unchanged bit for bit.

### A5.2 Scope

- **Only arm B, and only its training-time inference** (the energy reads of
  a training step, as listed in A5.1). Unchanged: B's evaluation and the
  adaptation protocol (no target is clamped, so B runs the plain forward
  pass, which is A's path and searches the whole bank), the forward pass of
  a B training step that gives the held previous-step state, the carried
  state and the moments (a full Amendment 4 read), the S1.1 diagnostics of
  the log steps, the validation pass, and arms A, C and D in every phase
  (tested: `tests/test_pc_candidates.py`,
  `test_evaluation_and_the_other_arms_never_read_with_candidates`).
- Both paths (local and RunPod), the timing probe, tuning and the study.

### A5.3 What can differ from a full search (drift)

A later read differs from the full Amendment 4 read at the same query only
when that read's true top 8 (the top 8 a full search would select) contain
an entry outside the 64 candidates cached at the forward values: the node
values move during inference, so the query moves, and an entry that was not
among the 64 best at the forward values can enter the top 8 (**drift**).
When the true top 8 are inside the candidates, the read is the full read:
on the exact path the same entries; with the pre-search the same entries
whenever the cached 64 hold no entry that beats the fresh fp16 top 64's
best 8 in exact float32 (the read with candidates is then bit-identical to
the full read; tested). Two counts are defined per read and query position:
**outside** (the full search's top 8 are not all inside the cached
candidates) and **ids differ** (the read with candidates selects another set
of entries than the full search). The full search used for both counts has
the same tie rule (lowest entry id); on CUDA it is the Amendment 4 read.

### A5.4 Measured drift (development measurements, dev/smoke, not study)

All numbers here are development measurements in the CPU container of the
implementation (dev/smoke, not study; dev data of the small scale, never
the study data; dev seeds 900 to 905; output under `runs/dev-a5-*`), made
with `scripts/pc_candidate_drift.py`. That script trains B and computes
every step three times from the same state, batch and random state: with
the full search at every read (as before this amendment), with candidate
reuse (the step it trains on), and with candidate reuse plus the drift
monitor of A5.5 on every candidate read of every memory stream; it checks
at every step that the monitored step is bit-identical to the unmonitored
one (it was, at all 880 steps). Unless said otherwise the Amendment 4
pre-search is emulated on CPU (`--presearch-cpu`: fp16 operands summed in
float32, as in A4.2), with M = 64, so the full read, the monitor's fresh
search and the read with candidates share the tie rule, as on the GPU. The
training bank of the small dev data has 5,178 entries (A4.2), against about
944,000 in the study; "position-reads" counts query positions times reads.

- **From initialisation** (the read settings of the study: M = 64; the
  `smoke` preset has K = 512 and k = 8, the `tiny` preset K = 128 and k = 4):
  - `tiny` with the pre-search at M = 64, seeds 900, 901, 902 x `n_inf` 4,
    8, 16 x `gamma_inf` 0.05, 0.2 (the section 9 grid values; backtracking),
    20 steps each (18 runs): 733,252 position-reads, outside 0, ids differ
    0; all 360 steps bit-identical to the full-search step (loss, every
    gradient).
  - `smoke`, seeds 900, 901, 902 at `n_inf` 8 and seed 900 at `n_inf` 4 and
    16, each with `gamma_inf` 0.05 and 0.2, 10 steps each (10 runs):
    1,486,336 position-reads, outside 0, ids differ 0; all 100 steps
    bit-identical.
  - `smoke` with 200,000 synthetic random +1/-1 entries added to the bank
    (205,178 entries; `--extra-entries`), seed 900, `n_inf` 8 and 16,
    `gamma_inf` 0.2, 5 steps each: 202,500 position-reads, outside 0; all 10
    steps bit-identical.
  - `tiny` with the pre-search off (the exact float32 candidates; the same
    18 settings): outside 0 and ids differ 0 in 733,252 position-reads. Its
    steps are not bit-identical to the full-search steps (largest relative
    L2 difference of the gradient 0.0424, smallest cosine 0.99910): with the
    pre-search off the full read keeps `torch.topk`'s unspecified order
    among equal keys (A4.2, case c) while the read with candidates keeps the
    lowest entry ids, so another entry's value can be read. This is the tie
    rule, not drift, and does not occur on the study's CUDA path, where
    both reads use the lowest entry id.
- **Trained weights** (`--init-ckpt`: a development checkpoint's weights,
  a fresh optimizer), `smoke`, `gamma_inf` 0.2, `n_inf` 8 and 16:
  - after 300 B steps with candidate reuse (seed 903, `n_inf` 8,
    `gamma_inf` 0.2, exact candidates on CPU; that run's own monitor
    checked 30 log steps: 1,020 reads, 408,867 position-reads, outside 0),
    seed 904, 10 steps each: 402,300 position-reads, outside 2, ids differ 2;
  - after 3,000 A steps (the development run `runs/smoke`, backpropagation,
    so a trained memory reader), seed 904, 10 steps each: 402,300
    position-reads, outside 13, ids differ 13, in 5 of the 20 steps;
  - the same A weights with the 205,178-entry bank, seed 905, 5 steps each:
    201,400 position-reads, outside 28, ids differ 28, in 9 of the 10 steps.
- **Registered drift rates** (outside, which equalled ids differ in every
  measurement): **0 in 2,422,088** position-reads from initialisation and
  **43 in 1,006,000 (0.0043%)** from trained weights (per run between 0.0004%
  and 0.016%), all with the emulated pre-search. Where they occurred: every
  one of the 43 was at a **backtracking check read** (the energy at the
  trial values, which section 2's step control then accepts or rejects),
  in the text stream; none at a read whose node gradient moves the nodes,
  none at the weight-gradient read (0 in 202,844 position-reads over all
  measurements) and none in the align stream. The largest |r| difference
  between the read with candidates and the full read at a drifted position
  was 0.313. No backtracking decision changed: all 520 steps with the
  emulated pre-search, including the 16 with drift, were bit-identical to
  the full-search step. The final-node read alone would have shown 0 drift,
  which is why the monitor checks every read (A5.5).
- **Limits of these numbers.** The banks have 5,178 and 205,178 entries,
  not about 944,000; a denser bank puts more entries near the 64th place,
  and the drift rose with the bank (13 in 402,300 against 28 in 201,400
  from the same weights). The models are the `tiny` and `smoke` presets,
  not `s1`, and the trained weights come from short development runs. The
  study's rate can therefore be higher; it is measured in every B run by
  the monitor (A5.5) and reported (A5.5), never estimated from these
  numbers.
- **Tests** (`tests/test_pc_candidates.py`): the read with the candidates of
  its own queries equals the Amendment 4 read bit for bit (ids, weights,
  top similarity, r, gradients of `W_q`, `W_o` and the input); on the exact
  path it selects the exact top k (same sets, values within 1e-6); the
  candidates of a group of 150 equal keys spread over several chunks are its
  64 lowest rows and the read takes its 8 lowest entry ids (both paths); the
  drift counts equal a brute-force count; no gradient flows through the
  candidates; a B step with no drift is bit-identical to the full-search
  step; the candidates are computed once per step and stream and every
  later read uses them; the monitor runs on log steps only and never
  changes the step; logs and manifest carry the counts, also across a
  resume; K2 micro-batches compute the candidates of their own rows; the
  candidate path reads the int8 bank of Amendment 3 exactly as its float32
  copy; the evaluation forward, A, C, D and `memory_candidates=False` never
  read with candidates. Amendment 3's comparison with the reader before
  Amendment 3 (`tests/test_compact_bank.py`) runs B on its full-search path,
  since that old reader has no candidate reads. Also tested: the
  candidates are the exact float32 top 64 of the float32 query where an
  fp16 rounding of the hidden state would change them, also in
  `pc_forward`; a probe made before this amendment is refused by `plan
  --local`; the log steps of a killed segment survive its resume.

### A5.5 Monitored in the study

- On every log step (`log_every`, 50 steps in the `s1` preset) of every B
  run, the drift monitor checks **every candidate read of that step** (A5.1:
  per inference iteration the gradient read and the backtracking check read,
  then the weight-gradient read, and under K2 the statistics passes), for
  every memory stream and every micro-batch: at the same query it runs the
  full search, without gradient, without any random number, and without
  writing anything to the model, the bank, the optimizer or the step's
  values, and counts the query positions (valid positions only), outside
  and ids differ per read. So the study monitors the same per-read quantity
  that A5.4 registers (not only the read at the final nodes). Under K2
  each statistics pass repeats the query of the gradient, check or
  weight-gradient read that follows it, so a micro-batch has `3 n_inf + 2`
  candidate reads per memory stream instead of `2 n_inf + 1`, and the
  monitor counts them all; a run with more than one B micro-batch
  therefore counts these repeated reads in its fractions, which are then
  not directly comparable to A5.4's single-batch numbers, and `REPORT.md`
  says so next to such a run's fractions. It is
  monitoring only and never changes training: the step with and without the monitor is bit-identical
  (tested: `test_drift_monitor_runs_on_log_steps_only_and_never_changes_the_step`;
  `scripts/pc_candidate_drift.py` checks it at every step of every
  measurement).
- Where it goes: `logs/train.jsonl`, under `pc.memory_candidates` of each
  log record (per stream the totals and the per-read counts in call order,
  under K2 each micro-batch's reads in its call order, one micro-batch
  after the other, with `"monitoring_only": true`), and the run manifest's
  `memory_candidates` (M, how the candidates were selected, the counts of
  every log step, their totals and fractions, and the largest log step
  fraction; a resumed run keeps the log steps up to its checkpoint and
  replaces the later ones; it takes them from `logs/train.jsonl` as well
  as from the earlier manifest, so the log steps of a segment that was
  killed before its last manifest write are kept too).
- Its cost: on a log step each candidate read adds one full search of its
  query positions, so the monitor adds `1 + 2 n_inf` full searches per
  memory stream to a log step (as many as those reads cost before this
  amendment); under K2 it adds `3 n_inf + 2` per memory stream and
  micro-batch, each over that micro-batch's positions (about 1.5 times
  the position-reads of a single batch at `n_inf` 4 to 16); it runs on one step in 50. The probe's timed steps include log steps,
  as before (Amendment 1); its seconds per step are the median.
- **Reported, not acted on.** `REPORT.md` reports for every B run the
  monitor's fractions (outside and ids differ, over all monitored
  position-reads, and the largest log step fraction) next to A5.4's
  development numbers. No threshold is registered: the monitor never stops,
  changes or reruns a run, and no hypothesis, metric or decision rule uses
  it.

### A5.6 Speed

- Per training step and memory stream, B now runs 2 full searches (the
  forward pass for the held state, and the candidates) instead of
  `3 + 2 n_inf`; each other read scores 64 candidates per query position
  (64 x 1,024 multiply-adds) instead of the about 944,000 x 1,024 of a full
  search. Everything else in B's step is unchanged.
- **Measured on CPU** (this container; development measurements, dev/smoke,
  not study; mean seconds per step of the full-search and the
  candidate-reuse computation of the same steps; on CPU these say nothing
  about the GPU): `smoke` with the dev bank of 5,178 entries, where the
  network dominates: 1.23 to 1.39 times faster (for example 5.15 against
  3.82 s at `n_inf` 8); `smoke` with the 205,178-entry bank, where the
  memory search dominates as in the study: 37.90 against 6.65 s (5.7 times)
  at `n_inf` 8 and 72.82 against 10.21 s (7.1 times) at `n_inf` 16 from
  initialisation; 47.51 against 8.89 s (5.3 times) and 78.71 against 10.70 s
  (7.4 times) from the trained A weights.
- The timing probe runs again with this amendment's code before the plan
  and before tuning; its timings (not the ones quoted above) go into the
  plan and `FREEZE.md`, as in A4.2. B's projected study time is whatever
  that probe measures.
- The code enforces this rerun: `probe.json` records this amendment's
  candidate reuse (`"memory_candidates"`, per config `{"amendment": 5,
  "m": M}`, M = 64 for `s1`). `plan --local` refuses a probe without it
  (a probe made with the code of Amendment 4 timed B with a full search at
  every read) and the RunPod plan prints a WARNING for such a probe, as for
  Amendment 4's `"memory_read"` (`budget.probe_read_mode_issue`; tested:
  `test_plan_refuses_a_probe_made_before_amendment_5`).

### A5.7 Unchanged

Everything else, including all of A2.8, A3.6 and A4.3: the question, the
four arms and their rules (B's energy, inference, step control, weight
update and precision of section 2 apart from how the memory read of the
energy selects its entries), every held-equal setting, the `s1` preset (M is
Amendment 4's `memory_presearch_m` = 64, and no new config field exists),
the data and splits, the bank's entries and ids, the seeds, the 20,000 steps
per run, all metrics, the evaluation protocol (B evaluates with the full
read), the statistics, the gates, the hypotheses, the decision rule, K2 and
K3, the tuning grids and selection of section 9 (tuning runs B with
candidate reuse, as the study does), A4.1 and A4.2, the RunPod path, the
spend ledger, the HARD RULE and its exceptions. The analytic compute units
of section 3.3 (B: `5 + 4 n_inf`) are unchanged and stay descriptive; since
`macs_per_patch` counts a full memory search in every unit, they now
overstate the memory share of B's reads after the first, and `REPORT.md`
says so next to them. No arm, seed, metric or test is ever dropped.

## Amendment 6 (registered before any study run, 2026-12-24)

**Status and reason.** This amendment is added before any study run, before
tuning and before `FREEZE.md` exists. No study seed has been used and no
cross-arm difference on study data has been computed. Reason: an **owner
decision** after the owner's timing probe with the code of Amendment 5 (the
local RTX 2060 Super of Amendment 2, 8 GB, the study-size bank, dev data,
timing only). Arm D was the slow, memory-heavy arm; the owner's D lines,
quoted as reported:

- `s1 D: step 150/150, 15293 s elapsed, 101.95 s/step so far`
- `s1 D: ran, but peak 14868 MB is above 90% of 8192 MB with 1 micro-batch`
- `s1 D (2 micro-batches): step 150/150, 6182 s elapsed, 41.21 s/step so far`
- `s1 D: ran, but peak 8750 MB is above 90% of 8192 MB with 2 micro-batches`
- `s1 D (4 micro-batches): step 30/150, 708 s elapsed, 23.60 s/step so far (warm-up)`

For comparison, from the same probe: `s1 B@inference_iters=16: 13.1177
s/step, peak 5743 MB, bank 1859 MB on cuda, peak host RAM 2473 MB` and
`s1 C: 16.0452 s/step, peak 5762 MB, bank 1859 MB on cuda, peak host RAM
2476 MB, 2 micro-batches (K2)`.

The cause is in D's training-time backward, not in its rule: with
`plastic_grad_through_F = True` (section 2) the plastic layer ran its loop
over the T steps of every level through autograd and kept every fast-weight
matrix F_t (`[B, M, C, C]` per step) and the intermediates of every F update
for backward, so the memory of D's step grew with T x B x M x C x C and D
needed more micro-batches (K2) than the other arms, which made it slow. The
owner decided: D's backward **recomputes** the plastic loop instead of
storing it (A6.1). Earlier sections and Amendments 1 to 5 are not
rewritten. **Nothing else changes** (A6.5). In `REPORT.md` this amendment is
listed in the deviations table as "Amendment 6, registered before any study
run".

### A6.1 What changes: memory and speed of arm D's training-time backward only

- With the gradient flowing through F (arm D) and the gradient enabled (a
  training step), `PlasticLayer.forward` runs the loop over T in segments of
  16 steps (`torch.utils.checkpoint`, non-reentrant). For backward it keeps
  only each segment's starting F and the segment's inputs and outputs; when
  backward reaches a segment, that segment's steps are computed again from
  its starting F, with the same ops in the same order, and its gradient is
  taken from them. The update rule, eta and lambda (still parameters,
  learned by backprop through the F recurrence inside each truncated-BPTT
  chunk), the bound, the modulator and F carried across chunks are those of
  section 2.
- The segment length (16) is an implementation setting like the micro-batch
  count of K2: it is in no config, no config hash and no checkpoint. The
  trainer manifest and the results manifest record it
  (`"plastic_checkpoint": {"amendment": 6, "segment": 16}`, the trainer's
  with `"applies"`, true for D). Segment 0 is the full-storage loop of
  before this amendment; it is kept only for the equality tests.
- Not affected: arms A, B and C (`plastic_grad_through_F = False`: their
  plastic layer, with eta = 0, takes the `_PlasticFn` path and never reaches
  this code; that is also the path K3 would give D), and every pass without
  gradient (evaluation reads, the step and session mode). D's adaptation steps of section 3.4 take a gradient, so they
  use the recomputed loop too, with the same values (A6.2).
- Cost: the recompute runs D's plastic loop forward a second time inside
  backward. What D gains is that its step needs far less memory, so it fits
  the 8 GB card with fewer micro-batches; the D-only re-time (A6.4) measures
  the net seconds per step on the owner's GPU. No speed number is claimed
  here.

### A6.2 Exactness

- On CPU the forward values and every gradient are **bit-identical** to the
  full-storage loop (`torch.equal`), tested in
  `tests/test_plastic_checkpoint.py`: the plastic layer alone (post, F_T,
  the norms and the gradients of its input, F0, W_slow, eta and lambda) with
  T divisible by 16, not divisible (37), shorter than 16 and 1, and segments
  of 16 and 5; the whole arm-D training step (loss and every parameter
  gradient, eta and lambda of every level included) on batches with T = 37
  and 20, also from a carried nonzero F; the same with 2 micro-batches (K2);
  four arm-D training steps through the real trainer (the logged loss trace,
  the final parameters, the optimizer state and the carried F). A
  deliberately broken recompute (a segment started from a wrong F) leaves
  the loss equal and makes these equality tests stop passing; this check is
  part of the test file, and was also done by hand on the source and
  restored exactly.
- On CUDA the recompute runs the same ops on the same inputs in the same
  order (the plastic layer runs in float32 with autocast off, as before), so
  the same values are expected; this container has no GPU, so that is not
  tested here.
- The config hashes of every arm and preset (config.json and shared config,
  gate G2) are those recorded before this amendment (tested); checkpoints
  and manifests written before it load and resume unchanged (tested).

### A6.3 Memory saved (development measurement, dev/smoke, not study)

Measured on CPU in this container (`tests/test_plastic_checkpoint.py`,
`test_dev_measurement_of_saved_bytes_at_smoke_and_s1_like_shapes`, run with
`pytest -s`): the bytes of the distinct tensors kept for backward (saved
tensors outside the recomputed segments plus every segment's kept inputs),
full-storage loop against segments of 16, batch 2:

- plastic layer alone, one level, smoke shape (T = 64, M = 8, C = 32):
  8.6 MB against 0.4 MB (23 times less);
- plastic layer alone, one level, s1 shape (T = 256, M = 16, C = 40; the s1
  model has 3 such levels): 105.5 MB against 4.4 MB (24 times less);
- the whole smoke arm-D forward on the synthetic test data (text 2 x 64
  patches, physics 2 x 32 steps, align 2), where the rest of the network
  dominates: 58.0 MB against 29.6 MB (2.0 times less).

These are dev numbers on CPU and say nothing exact about the GPU's peak
(during backward one segment's intermediates exist again for a moment); the
owner's re-time measures the GPU (A6.4).

### A6.4 D-only re-time and the plan check

- Only arm D's step changed, so only D is timed again: `bash $L probe --arms
  D` (`--timing-probe --arms D`) times D's variant in both configs (`s1` and
  `smoke`) with the registered probe settings and merges it into the
  existing `probe.json`; every other arm's record stays as the probe of
  Amendment 5 wrote it. It refuses without an existing `probe.json`, when
  that probe lacks Amendment 5's record (`"memory_candidates"`; such a probe
  needs the full probe), when it was made on another GPU or with other
  steps, warm-up or seed, and when it was timed under other conditions than
  the re-time's: another device, another amp setting, other dev data (the
  hash of its `manifest.json`) or another study fact count or source (the
  bank size). The `"retimed"` note records those conditions. Every refusal of Amendment 1 applies unchanged
  (150 steps with 30 warm-up steps for `s1`, dev data, seed 900, no
  `--study`, a `dev-probe-*` directory). D's micro-batch count is again the
  smallest that fits by the K2 rule of A2.4.
- `probe.json` records `"plastic_checkpoint": {config: {"amendment": 6,
  "segment": 16}}` (written at the end of the re-time, and by a full
  probe). `plan --local` refuses a probe without it or with another segment
  and tells the owner to run `bash $L probe --arms D`; the RunPod plan
  prints a WARNING, as for Amendments 4 and 5 (`budget.probe_read_mode_issue`;
  tested). Before tuning the plan checks the `smoke` record too, since the
  tuning projection and the tuning micro-batch counts read the `smoke`
  timings (`budget.plan_read_mode_issue`; tested): a probe re-timed for
  `s1` alone is refused by `plan --local` and flagged on RunPod. The plan and `FREEZE.md` use the re-timed D, not the timings
  quoted above.

### A6.5 Unchanged

Everything else, including all of A2.8, A3.6, A4.3 and A5.7: the question,
the four arms and their rules (D's rule, eta and lambda at init, their
learning by backprop through F, the bound, the modulator and every other
setting of section 2), every held-equal setting, the presets and every
config field, the data and splits, the bank, the seeds, the 20,000 steps per
run, the tuning grids and selection of section 9, the K2 rule and K3, all
metrics, the evaluation protocol, the statistics, the gates, the
hypotheses, the decision rule, the RunPod path, the spend ledger, the HARD
RULE and its exceptions. No arm, seed, metric or test is ever dropped.
