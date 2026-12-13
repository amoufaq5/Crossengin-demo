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
  2-hop, unanswerable and edit-pair eval sets.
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
