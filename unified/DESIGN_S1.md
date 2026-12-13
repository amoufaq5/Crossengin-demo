# Stage 1 design (Option 1, "unified network")

Option 1 is one network that is not a transformer, trained from scratch. It
has four parts that share one code:

| Part | What it does | Stage |
|---|---|---|
| (a) Hypervector code (HDC/VSA) | Every symbol (entity, relation, role, predicate, simulator object) is a fixed-length vector. Structure is built with `bind`, `bundle` and `permute`, and read back with `unbind` and `cleanup`. | **S1.0** (`ucm/hv.py`) |
| (b) Editable associative memory | Key/value codes, each with CrossEngin's evidence metadata: Beta alpha/beta belief (integer milli, as in NOVA), source tier A/B/C, evidence grade, licence, promotion state, `derived_from` parents and a retraction cascade. Entries can be written, edited, deleted and retracted without retraining. | **S1.0** (`ucm/memory.py`) |
| (c) Predictive core (world model) | Learns to predict the next state from the current state and an action. Trained first on the 2-D simulator, then on text and facts. | Simulator and data in **S1.0** (`ucm/sim/physics2d.py`, `ucm/data/`). Model in **S1.1** |
| (d) Checked reasoning loop | Proposes an answer from memory and the core, checks it (memory beliefs, simulator rollouts, consistency), and abstains when the check does not pass. | **S1.3** |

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
