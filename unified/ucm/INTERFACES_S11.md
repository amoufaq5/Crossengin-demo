# Stage 1.1 interfaces (contract for parallel implementation)

Stage 1.1 adds the model of Option 1 (not a transformer, trained from
scratch), the checked reasoning loop over the S1.0 memory, evaluation and
training. This file is the contract between three implementers. The stub
modules hold the full signatures and docstrings. Where this file and a
docstring disagree, **this file wins**. Tell the architect, and they fix the
docstring.

## 0. Ownership

| Owner  | Files (create and edit only these) | Tests (new files only) |
|--------|-----------------------------------|------------------------|
| MODEL  | `ucm/model/__init__.py`, `config.py`, `encoders.py`, `core.py`, `heads.py`, `losses.py`, `model.py` | `tests/test_model_*.py` |
| REASON | `ucm/reason.py`, `ucm/eval/__init__.py`, `ucm/eval/metrics.py`, `ucm/eval/run.py` | `tests/test_reason*.py`, `tests/test_eval.py`, `tests/test_eval_*.py` |
| TRAIN  | `ucm/train/__init__.py`, `ucm/train/data.py`, `ucm/train/train_bp.py` | `tests/test_train.py`, `tests/test_train_*.py` |

Rules for everyone:

* Do not edit S1.0 files (`ucm/hv.py`, `ucm/memory.py`, `ucm/sim/*`,
  `ucm/data/*`, existing tests, `pyproject.toml`, `README.md`,
  `DESIGN_S1.md`). The architect edits them at integration. If you need a
  change there, ask.
* Do not rename or remove a public name in a stub. You may add private
  helpers, extra keyword arguments with defaults, and extra dict keys.
* Do not commit, push or change git state.
* Tests make no network calls and do not read `/tmp/claude-0/ucm_data`.
  They build what they need in `tmp_path` from synthetic data or
  `tests/fixtures/`. Each test file runs in under 30 s on 4 CPUs.
* Determinism: every random choice comes from an explicit seed. Same
  seed + same inputs gives identical outputs on CPU.
* Docstrings give units and shapes.
* Printed and logged text, docstrings and this kind of document must not
  contain the word spelled f-a-i-l, in any form (except in test names and
  assertions). Use "error", "not passed", "rejected" or "skipped" instead.
* Device: every entry point takes `device` (`"cpu"` or `"cuda"`). fp16
  autocast is optional on CUDA (`torch.autocast("cuda", dtype=torch.float16)`
  with `torch.amp.GradScaler("cuda")`). Never use bf16: the target GPU, an
  RTX 2060 Super, does not support it. Scans, losses, the plastic update and
  memory similarity run in float32: wrap them in
  `torch.autocast(device_type, enabled=False)` and upcast the inputs.
* Python env: `/tmp/claude-0/venv/bin/python` (torch 2.15 CPU, numpy,
  pyarrow, pytest, pyyaml). Run the suite with
  `cd unified && /tmp/claude-0/venv/bin/python -m pytest -q tests`.

### Cross-owner dependencies (implement these first)

| Provider | Name | Used by |
|----------|------|---------|
| REASON | `reason.make_codebooks`, `entity_label`, `key_code`, `value_code`, `fact_code`, `NO_RELATION`, `LabelIndex`, `build_memory_from_facts`, `read_facts_jsonl` | TRAIN (binding targets, memory bank), eval |
| MODEL  | `encoders.bytes_to_patches`, `core.MemoryBank.from_memory`, `CoreState`, `model.UnifiedModel` (`forward`, `save_checkpoint`, `load_checkpoint`, `parse_codes`, `text_nll`, `rollout_physics`, `read_text`, `new_session`) | TRAIN, REASON |
| TRAIN  | `train.data.load_physics_split`, `PHYSICS_SPLIT_SEEDS`, `load_exclude_titles`, `ByteStreamLoader` (also reused by `eval_bpb`) | REASON (eval) |

While another owner's code is still a stub, use duck-typed fakes in your
tests. For example, REASON tests `parse_learned` with a fake model whose
`parse_codes` returns exact codebook vectors. A test that needs another
owner's real code must skip itself (for example `pytest.skip("UnifiedModel
not implemented yet")` when construction raises `NotImplementedError`), so
the skip goes away at integration.

## 1. Symbols and units

| Symbol | Meaning | Config field |
|--------|---------|--------------|
| B | batch rows | |
| T | time steps in a chunk (byte patches or physics steps) | |
| P | bytes per text patch | `patch_bytes` |
| D | shared encoder and readout width | `d_model` |
| L | levels of the core (>= 2) | `n_levels` |
| M | columns per level | `n_columns` |
| C | column width | `column_width` |
| H | level width, M*C | `hidden_size` |
| k | active columns per step | `top_k_columns` |
| K | hypervector length (codebooks, memory, binding head) | `hv_dim` (= memory `dim`) |
| N | padded ball count | `max_balls` (6 = `DEFAULT_RANGES` upper bound) |
| Dl | width of level l's prediction target: D for l = 0, H otherwise | `target_dim(l)` |

Physical units follow `ucm.sim.physics2d`: m, s, kg, m/s, kg*m/s, m/s^2,
1/s. Losses are unweighted float32 scalars. `byte_ce` is in nats per byte,
and bits per byte = nats / ln 2.

## 2. Model architecture (MODEL)

The full per-step dataflow is in the `ucm/model/core.py` module docstring.
In short:

* **Encoders** (`encoders.py`) map into D:
  * `ByteEncoder`: patches `[B,T,P]` -> byte embedding -> 1-D conv over the
    P bytes -> linear -> `[B,T,D]`.
  * `PhysicsEncoder`: masked set encoder with per-ball MLP and masked
    mean+max pooling. It is permutation invariant, and padded balls never
    change the output.
  * `ActionEncoder`: MLP over the impulse and the target ball's features.
  * `FactEncoder`: linear map K -> D of a fact hypervector.
  * `ModalityEmbedding`: text = 0, phys = 1, fact = 2, added to the input.
* **Physics step input**: `x_t = PhysicsEncoder(obs_t) + ActionEncoder(action_t) + mod[1]`.
  The action at t is applied between obs t and obs t+1.
* **Core** (`core.py`): L `RecurrentLevel`s. Each is a gated diagonal linear
  recurrence `h_t = a_t*h_{t-1} + b_t*(W_x u_t)` with `a_t, b_t` computed
  from the input `u_t` only. It is trained with `linear_scan` (parallel)
  and run with `step` (sequential).
  * Router: softmax over M, keep the top-k, renormalise. Inactive columns
    keep h and F unchanged. Active column drive is scaled by `k*g_c`.
  * Top-down: `pred^l_t = TD_l(h^l_{t-1})` predicts level l-1's state y at
    t, and level 0 predicts the encoded input x. The error is
    `err^l = tgt^l - pred^l`.
  * Bottom-up: level l+1 input is `[y^l_t ; err^l_t]`.
  * Moment events: per-column normalised error > `moment_threshold`, shape
    `[B,T,L,M]`. Level 0 uses D/M groups of x, so D % M == 0 is required.
  * Plastic layer per column, `post = tanh((W_slow + F) pre)` with
    `F <- clip(lambda F + eta m_t post (x) pre)`. `m_t` is the detached
    normalised surprise, clipped to `surprise_max`, times
    `(1 + moment_gain*any(moment))`.
  * Memory reader at level `mem_level` (default L // 2): `q = W_q h`,
    top-k cosine over the bank keys, softmax(sim / temperature), weighted
    sum of values, `W_o` back to H. Gradient flows to `W_q` and `W_o`, never
    to the stored codes. Keys are scored in chunks of `memory_chunk` rows;
    `validate()` requires `memory_chunk >= memory_top_k`.
  * `y^l = LayerNorm(h + plastic + read)`.
  * `readout = LayerNorm(W_read concat_l y^l)`, shape `[.., D]`.
* **Heads** (`heads.py`):
  * `BytePatchHead`: P softmaxes over 256. The default "causal" mode also
    feeds byte j the target bytes before it.
  * `NextLatentHead`: TD_l, used inside the core.
  * `PhysicsDecoder`: per-ball residual, real units.
  * `ValueHead`: in m.
  * `BindingHead`: slots `s, r1..rR, o`, each `[B,K]`, with R =
    `binding_relation_slots` = 2.
* **Objective** (`losses.py`): `lambda_byte*byte_ce + lambda_lat*sum_l
  MSE(pred_l, sg(tgt_l)) + lambda_vc*vc(y^l of every level and x) +
  lambda_phys*obs MSE + lambda_val*value MSE + lambda_bind*(1 - cos) +
  lambda_bal*sum_l balance_l`. The loss keys are fixed in
  `losses.LOSS_KEYS`: `byte_ce, latent, vc, phys, value, bind, bal`.

**Equivalence requirements.** MODEL tests each of these, in fp32 and eval
mode:

1. `linear_scan(a, v, h0) == linear_scan_sequential(a, v, h0)`, atol 1e-5.
   Cover T in {1, 7, 64, 1000}, rows with a = 1 and v = 0, and gradients
   (`torch.autograd.gradcheck` in float64 on a small case).
2. `PredictiveCore.forward(x[:, :T])` equals T calls of `step`, atol 1e-4.
   Compare `y`, `readout`, `pred`, `err`, `moments`, `gates` and the final
   state, with plastic on and a non-empty memory bank, for both
   `moment_gain = 0` and `moment_gain > 0`.
3. `forward(x[:, :T])` equals `forward(x[:, :T/2])` followed by
   `forward(x[:, T/2:], state=...)`.
4. `UnifiedModel.text_nll` equals the `byte_ce` that `forward` computes on
   the same chunk.

**Presets** (`ModelConfig.preset`). MODEL may retune the numbers in
`PRESETS`, but not the field names.

| Preset | Budget (tested) | D | K | L | M x C (H) | k |
|--------|-----------------|---|---|---|-----------|---|
| tiny  | < 200k params | 64 | 128 | 2 | 4 x 16 (64) | 2 |
| smoke | 1.0M - 2.0M | 128 | 512 | 2 | 8 x 32 (256) | 4 |
| s1    | 8M - 12M | 256 | 1024 | 3 | 16 x 40 (640) | 4 |

## 3. Batch dict (TRAIN produces, MODEL consumes)

`batch` is a dict with any subset of the keys `"text"`, `"phys"` and
`"align"`. A stream that is absent is skipped, and its losses are left out
of `losses`. Tensors are on the model's device (`train.data.batch_to_device`).

```
batch["text"] = {
  "bytes": long [B, (T+1)*P]  values 0..255. Input patches are bytes[:, :T*P] -> [B,T,P];
                               targets are bytes[:, P:(T+1)*P] -> [B,T,P] (patch t+1).
                               The next chunk of a row starts with this chunk's last patch.
  "reset": bool [B]           True: zero this row's carried state before the chunk.
}
batch["phys"] = {
  "obs":     float32 [B, T+1, N, 4]  x m, y m, vx m/s, vy m/s; padded balls all 0
  "mask":    bool    [B, N]          True where the ball exists
  "actions": float32 [B, T, 3]       (ball_index, impulse_x kg*m/s, impulse_y kg*m/s); index -1 = none
  "params":  {"radius" [B,N] m, "mass" [B,N] kg, "box" [B,2] m (width, height),
              "gravity" [B] m/s^2, "restitution" [B], "friction" [B] 1/s, "dt" [B] s}
  "value_target": float32 [B, T]     V_t in m, see below
  "valid":   bool [B, T]             steps that count in the losses
  "reset":   bool [B]
}
batch["align"] = {
  "patches":   long [B, Ta, P]       bytes_to_patches(texts, P, max_bytes); pad byte 0
  "n_patches": long [B]              real patches per row (>= 1)
  "s_code", "r1_code", ..., "rR_code", "o_code": float32 [B, K]   codebook targets
  "o_mask":    float32 [B]           1 if the object slot is supervised
  "fact_code": float32 [B, K]        reason.fact_code(s, p, o) (zeros when fact_mask 0)
  "fact_mask": float32 [B]           1: append one FactEncoder step at position n_patches
  "kind":      list[str]             "sentence" | "question1" | "question2"
}
```

* **Text.** Patch t is the input at step t. `readout_t` predicts patch t+1.
* **Physics.** At step t the input is (obs t, action t). The decoder
  predicts obs t+1 and the value head predicts `V_t`. Reward is
  `r_t = -|| (x, y) of ball 0 at t - (width/2, height/2) ||` in m, and
  `V_t = (1-gamma) * sum_{k>=0} gamma^k r_{t+1+k}` up to the episode end
  (`gamma = ModelConfig.value_gamma`), so `V_t` stays in m.
  `train.data.physics_value_targets` computes it.
* **Align.** The core runs on `patches` from a zero state. The sentence
  representation is `readout[b, n_patches[b]-1]`, and `BindingHead` reads it.
  Where `fact_mask` is 1, the input at position `n_patches[b]` is replaced by
  `FactEncoder(fact_code) + mod[2]`, so the sequence is `Ta+1` long. The
  latent loss then covers that position (level 0 predicts the fact
  embedding from the sentence). Latent and vc losses use positions
  `t < n_patches (+1 with a fact step)` only. The byte loss is not applied
  to align rows.
* The latent loss leaves out step 0 of a row whose `reset` is True (its
  prediction comes from a zero state).

## 4. State, sessions, memory bank (MODEL)

* `CoreState(h: L x [B,H], F: L x [B,M,C,C] (empty if plastic off),
  steps: [B] long)` has `zeros`, `detach`, `clone`, `to`,
  `reset_rows(mask)`, `state_dict` and `from_state_dict`.
* The model-level carried state is `dict[str, CoreState]` with keys
  `"text"` and `"phys"` (`model.STATEFUL_STREAMS`). Align rows never carry
  state.
* `forward` returns the new state without detaching it. The trainer calls
  `.detach()` (the truncated BPTT boundary). When
  `TrainConfig.carry_state` is False, it passes `None` every step.
* `SessionState` (in `model.py`) is an explicit inference session. Its fast
  weights F persist across `step` and `read_text` calls until `reset()`.
  `moment_log` records every moment event. `moment_gain` (default
  `cfg.moment_gain` = 0) boosts plastic learning on moments. Forward and
  step apply the same rule, so a session with gain g matches `forward(...,
  moment_gain=g)`.
* `MemoryBank(keys [Nm,K], values [Nm,K], ids [Nm])` is a fixed snapshot of
  an `AssociativeMemory`. Build it with
  `MemoryBank.from_memory(memory, include_candidates=False,
  include_contested=False, min_mean=None)`, which uses only the public
  memory API (`ids`, `readable`, `get`), so the read gate of rule 2 holds
  for the model as well. Rebuild the bank after memory edits. During
  training the bank is built from `facts_train` (section 7). Text and align
  streams read it, and physics reads no memory.

## 5. `ModelOutput` and diagnostics (MODEL)

`ModelOutput(loss, losses, diagnostics, state, moments)`. `diagnostics` is
`dict[str, float]` with stream-prefixed names. Always present for the
streams in the batch, with `l` = level index:

| Key | Meaning |
|-----|---------|
| `text/bpb` | byte CE / ln 2 of this batch |
| `<stream>/router_entropy/l{l}` | mean entropy (nats) of the router softmax |
| `<stream>/column_usage_max/l{l}` | largest share of selections that went to one column (1/M = balanced) |
| `<stream>/moment_rate/l{l}` | fraction of (b, t, column) with a moment event |
| `<stream>/surprise/l{l}` | mean normalised surprise |
| `<stream>/latent_mse/l{l}` | next-latent MSE of the level |
| `<stream>/plastic_F_norm/l{l}` | mean Frobenius norm of F at the chunk end |
| `<stream>/y_std_min/l{l}` | smallest per-dimension std of y (collapse watch) |
| `text/mem_top_sim`, `text/mem_weight_entropy` | memory read statistics (0 without a bank) |
| `phys/pos_rmse_m`, `phys/vel_rmse_mps`, `phys/value_rmse_m` | one-step errors in real units |
| `align/bind_cos_s`, `align/bind_cos_r1`, `align/bind_cos_o` | mean cosine to the target (o: masked rows only) |

`moments[stream]` is a bool `[B,T,L,M]` tensor, detached. The trainer adds
the per-level, per-column counts to `logs/moments.jsonl`.

## 6. Checkpoints and run directory (MODEL writes, TRAIN fills, REASON reads)

`UnifiedModel.save_checkpoint(path, **extra)` writes one `torch.save` dict
atomically (temporary file, then `os.replace`):

```
{
  "format": "ucm.s11.checkpoint", "format_version": 1, "ucm_version": "0.1.0",
  "model_config": ModelConfig.to_dict(),
  "model_state": model.state_dict(),
  # added by TRAIN through **extra:
  "train_config": TrainConfig.to_dict(),
  "step": int,                                  # optimizer steps done
  "optimizer": optimizer.state_dict(), "scheduler": scheduler.state_dict(),
  "scaler": GradScaler.state_dict() | None,
  "rng": {"python": random.getstate(), "numpy": np.random.get_state(),
          "torch": torch.get_rng_state(), "cuda": [..] | None},
  "loaders": MixedBatcher.state_dict(),
  "carry_state": {"text": CoreState.state_dict(), "phys": ...} | None,
  "git": git_info(), "data": data_hashes(data_dir), "created_utc": ISO-8601 string,
}
```

`UnifiedModel.load_checkpoint(path, map_location)` returns
`(model, payload)`. It raises ValueError on a wrong `format` or a newer
`format_version`. Load only files from your own run directories
(`weights_only=False`).

Run directory written by `train_bp`:

```
runs/<name>/                       (unified/runs/ is git-ignored)
  manifest.json      {"run", "created_utc", "updated_utc", "status": running|completed|interrupted|crashed,
                      "command": argv, "git": {"sha", "dirty"}, "config": {"model", "train"},
                      "data": {"dir", "manifest_sha256", "files", "small"},
                      "seeds": {"torch", "numpy", "python", "text", "phys", "align"},
                      "env": {"python", "torch", "numpy", "device", "cuda_device_name", "amp"},
                      "resumed_from": str|null, "steps": int, "final": {"step", "loss", "wall_s"},
                      crashed only: "error": str, "emergency_ckpt": str|null}
  config.json        {"model": ..., "train": ...}
  ckpt/step-0000100.pt ...   newest keep_ckpts kept
  ckpt/last.pt               newest, written atomically
  logs/train.jsonl   {"step", "lr", "loss", "losses": {...}, "diagnostics": {...},
                      "grad_norm", "bytes_per_s", "steps_per_s", "elapsed_s", "amp_scale"}
                     plus, every val_every steps, {"step", "val_bpb", "val_bytes"}
  logs/moments.jsonl {"step", "stream", "counts": [[...M] per level], "steps": B*T}
  cache/physics_<split>_<sha12>.npz
  eval/eval.json, eval/metrics.json, eval/qa_predictions.jsonl, eval/cache/
                     (written by ucm.eval.run; `--out runs/<name>` and
                     `--out runs/<name>/eval` both write here)
  branches/<NAME>/   a run resumed from an older checkpoint with --branch NAME
                     (same layout)
```

The git sha is read only (`git rev-parse HEAD`, `git status --porcelain`).
If it is not available, the value is `"unknown"`.

## 7. Codes, memory and the reasoner (REASON)

**Codebooks** (`reason.make_codebooks(K, seed=cfg.hv_seed, kind=cfg.hv_kind)`):
`hv.Codebook` with names `"ucm.entity"`, `"ucm.relation"` and `"ucm.role"`,
version 0, all with the same K, seed and kind.

* Entity labels are QIDs (`"Q17"`). A literal object becomes
  `"lit:" + value` (`entity_label`).
* Relation labels are property ids (`"P17"`), plus `NO_RELATION = "NONE"`.
* Role labels are `hv.ROLE_SUBJECT`, `hv.ROLE_RELATION` and
  `hv.ROLE_OBJECT`.

**Memory entries** (`build_memory_from_facts`). There is one entry per fact
(s, p, o):

* `key = key_code(s, p) = hv.bundle([bind(R_subject, E[s]), bind(R_relation, Rel[p])])`
* `value = E[entity_label(o)]`
* label `"<subject_label> | <p> | <object_label>"`, kind `"fact"`, source
  `"wikidata"`, tier B, licence `"open"` (CC0), grade `"empirical_weak"`,
  state UNGOVERNED
* `alpha = beta = 1`, then one `observe(+1)` at tier B, so the mean is about
  0.714
* `source_pointer = {"fact": [s, p, o], "file", "line", "inverse_of"}`

For symmetric properties (`P47`) the inverse entry is written with
`derived_from=[original]`, so `retract` cascades to it (rule 4).

Key similarity is 1.0 for the same (s, p), about 0.5 when one role is
shared, and otherwise about 0 for "real" codes and about 0.25 for
"bipolar" codes (a two-member bipolar bundle takes the shared tie-break
vector on the coordinates where its members disagree, so two unrelated keys
agree on about a quarter of the coordinates). So `tau_key = 0.8` separates
them at K >= 128 (noise std is about 1/sqrt(K)).

**Which facts enter which memory:**

* Training bank (TRAIN) and the eval `"train"` condition use
  `eval/facts_train.jsonl` only. Heldout facts never enter it.
* The eval `"open_book"` condition adds `eval/facts_heldout.jsonl` at test
  time. It is reported separately, because it measures retrieval and
  parsing, not knowledge.
* The adaptation suite adds `eval/facts_adaptation.jsonl` to a copy of the
  memory.
* `facts_withheld.jsonl` is never loaded.

**How the reasoner uses S1.0:**

* `AssociativeMemory.read(key, k=top_k, include_candidates=...,
  include_contested=...)` gives the hits. Only readable entries come back:
  retracted, quarantined and rejected entries never do (rule 2).
* `Hit.score` is the key similarity and `Hit.mean` the belief mean.
  `memory.get(id)` supplies source, tier and `source_pointer` for the trace.
* `hv.cleanup(value, entity_matrix)` gives the object and its value
  similarity. The entity matrix is `entity.get_many(labels.entities())`.
* `AssociativeMemory.edit` is used for edits, and `retract` for
  retractions. Both take effect on the next `answer` without retraining.

**Parse.**

* `parse_template` ("oracle") uses anchored regexes from
  `evalsets.TEMPLATES` (1 relation) and `COMPOSITIONS` (2 relations), and
  resolves the subject with `LabelIndex.lookup`.
* `parse_learned` uses `model.parse_codes([q])`, then cleans up slot `s`
  over entities and slots `r1..rR` over relations, stopping at
  `NO_RELATION`.
* Both return `Parse(subjects, subject_text, relations, method, scores,
  template, checks, confident)`.
* **Parse gate (learned parse).** A slot is accepted only when its best
  clean-up cosine is >= its threshold (`tau_parse` for `s` over entities,
  `tau_parse_relation` for `r1..rR` over relations) AND beats the
  second-best item by `tau_parse_margin`. The chain ends at a slot that
  confidently cleans up to `NO_RELATION`. If the subject or any relation
  slot the parse uses is not accepted, `confident` is False and the answer
  is "unknown" with reason `below_tau_parse`, whatever the memory holds.
  `checks[slot]` = `{"label", "sim", "second", "second_sim", "margin",
  "threshold", "accepted", "rejected_by": ""|"tau_parse"|"margin"}`.
  Defaults: `tau_parse` / `tau_parse_relation` = `parse_noise_ceiling(n, K)`
  = `sqrt(2 ln n / K) + 4 / sqrt(K)` (n = codebook size; a random code
  practically never reaches it; 0.36 for K = 512, n = 5000) and
  `tau_parse_margin` = `2 / sqrt(K)`. The eval calibrates them with
  `calibrate_parse_thresholds` on training questions built from
  `facts_train` (never eval questions): per slot, the best cosine over
  every wrong item ("impostor") is measured, and `tau = max(noise
  ceiling, quantile(impostor, 1 - far))`, so a wrongly parsed slot is
  accepted at most at rate `far` (0.01) on those questions.

**Checker.** An entry is accepted when all of these hold:

* `key_sim >= tau_key` (0.8)
* `value_sim >= tau_value` (0.8)
* `mean >= belief_threshold` (0.6)

A chain is consistent when:

* every hop has an accepted entry
* every intermediate object is a QID
* no entity repeats: an intermediate object is never the subject or an
  earlier object (the final object may equal the subject of its own hop,
  because Wikidata has self facts such as "Japan, country, Japan")
* for 2 or more hops, the final answer is not the subject

`edit_fact` on a symmetric property (P47) also re-keys the inverse entries
written for the edited entry, so both directions answer the new object.

Otherwise the text is `"unknown"` with `confidence = 0`. Confidence is the
product over hops of the best accepted mean, times the minimum similarity
used (key and value similarities, and for a learned parse the clean-up
cosines of the slots it used).

**`Answer(text, confidence, trace, answers, answer_ids, abstained)`.**
`trace` is JSON-serialisable:

```
{"question": str,
 "parse": {"method", "subjects", "subject_text", "relations", "scores", "template",
           "checks": {slot: {...}}, "confident": bool},
 "thresholds": {"tau_key", "tau_value", "belief_threshold", "tau_parse", "tau_parse_relation",
                "tau_parse_margin"},
 "chains": [{"subject": "Q..", "consistent": bool, "note": str,
             "hops": [{"hop": int, "subject": "Q..", "subject_label": str, "relation": "P..",
                       "entries": [{"id": int, "label": str, "source": str, "tier": "A|B|C",
                                    "mean": float, "key_sim": float, "value": "Q..|lit:..",
                                    "value_label": str, "value_sim": float,
                                    "accepted": bool, "rejected_by": ""|"key_sim"|"value_sim"|"belief"}],
                       "accepted": ["Q.."]}]}],
 "decision": "answer" | "abstain",
 "answer_subject": "Q.." | "",          (subject whose chain gave the answer)
 "reason": "ok" | "no_parse" | "below_tau_parse" | "subject_unresolved" | "no_entry"
           | "below_tau_key" | "below_tau_value" | "below_belief" | "chain_inconsistent"}
```

Learned-parse 2-hop works only as far as the align stream trains
`question2` examples. Report it as it comes out, and do not tune it on eval
questions.

## 8. Evaluation (REASON)

All metric functions in `metrics.py` are pure and return JSON-ready dicts.
Use NaN, written as JSON null, for empty denominators.

* `bits_per_byte(nll_nats, n_bytes)`. `eval_bpb` streams the val split with
  carried state (`text_nll`), skipping adaptation titles.
* `qa_scores(records, predictions, marked, answerable)` returns:
  * accuracy, where an abstention on a gold-`unknown` item counts as correct
    and an answer counts only when its text matches gold AND it came from
    the record's own subject (`subject_ok`, from `trace["answer_subject"]`);
    a matching answer from a wrong subject is counted in `n_coincidental`
  * coverage and selective accuracy
  * `abstain_precision`: abstained on gold-unknown / all abstained
  * `abstain_recall`: abstained on gold-unknown / all gold-unknown
  * `abstain_f1`
  * `by_kind`
  * `by_marked`: `marked_heldout`, `marked_adaptation` and `unmarked`, from
    `eval/marked_articles.tsv`, whose subject articles are in the training
    shards
  * with `answerable`: the answerable-subset metrics and the effective
    abstention P/R, where items to abstain on ("should abstain") are
    gold-unknown or not answerable under the memory condition, and every
    other item is "should answer". **Answerable** means answerable from the
    facts actually available to that condition: at least one complete
    support path is in its memory (1-hop: some (s, p, o) with o a gold
    answer id; 2-hop: some bridge x with (s, p1, x) and (x, p2, c) for a
    gold c, following the checker's chain rules). `run.is_answerable`.
* QA runs `{condition in (train, open_book)} x {parse in (template,
  learned)} x {set in (1hop, 2hop, unknown)}`. Template and learned parses
  are always reported separately, so retrieval and parsing are measured
  apart. The learned block also holds `thresholds` and `calibration`
  (`calibrate_parse_thresholds` on up to 400 training questions).
* `rollout_error(pred, true, mask, horizons=(1,5,10,20,25,50))` gives position
  RMSE in m and velocity RMSE in m/s. `compare_rollouts` compares the model
  against `constant_velocity_rollout` and `ballistic_rollout` (gravity,
  drag and walls, no ball contacts; it runs `ucm.sim.World` with the
  contact step disabled and applies the episode's actions), and reports
  `model_over_cv`. `metrics.DEFAULT_HORIZONS` is `(1, 5, 10, 20, 25, 50)`:
  20 was added for the S1.1 report (horizons 1 / 5 / 20).
  * Test episodes come from `train.data.load_physics_split("test",
    n_episodes, steps=warmup + max(horizons), cache_dir=<out>/cache)`.
  * The model gets `warmup` teacher-forced steps, then an open-loop rollout
    through `UnifiedModel.rollout_physics`.
* `edit_immediacy`. For each edit pair: answer, `edit_fact` (tier A,
  licence owner), answer again, then revert. Reports `pre_old_rate` (old
  object among the pre answers), `post_new_rate`, `post_old_gone_rate` and
  `edit_success_rate`.
* `adaptation`:
  * QA accuracy on `adaptation.jsonl` before and after writing
    `facts_adaptation` to a copy of the memory.
  * Plastic-session bpb: for up to 16 adaptation articles (never trained
    on), score the second half after `read_text` of the first half in a
    session, against a fresh state.
* `forgetting`: accuracy on reference questions answerable from the train
  memory, and val bpb, before vs after the adaptation writes and session.
  Reference gold is every true object of the question in the memory in use
  (own gold plus any (s, p, o) the memory holds, e.g. a symmetric inverse
  written by the adaptation facts). "Before" val bpb: train bank, fresh
  state. "After": adapted bank, starting from the state of a session that
  has read every adaptation article with `read_text` (h and F carried);
  `bpb_after_no_fast` is the same with that session's F zeroed.
* `compute_stats`: params (total and per module), active column fraction
  (k/M), MACs per patch and per byte, throughput in bytes/s, peak memory
  and memory entries.
* `eval.json`: `{"ckpt", "step", "model_config", "data", "seed",
  "device", "suites": {name: result}, "wall_s": {name: s}}`. The same
  content is also written as `metrics.json`.
  `qa_predictions.jsonl` holds one line per (condition, parse, item):
  `{"id", "condition", "parse", "question", "gold", "text", "answers",
  "confidence", "abstained", "correct", "answerable", "subject_ok",
  "trace"}`.
* Output directory: `--out`, or `<out>/eval` when `--out` is a training
  run directory (holds `manifest.json` and `ckpt/`).

## 9. Training (TRAIN)

CLI:

```
python -m ucm.train.train_bp --config <preset|file> --data <dir> --out <run dir>
    [--steps N] [--device cpu|cuda] [--seed S] [--resume [PATH]] [--amp]
    [--log-every N] [--ckpt-every N]
```

* `--config` accepts `tiny|smoke|s1` or a JSON/YAML file
  `{"preset", "model": {...}, "train": {...}}`. `TrainConfig` and its
  presets live in `train_bp.py`.
* `--amp` sets `amp="fp16"` and applies on CUDA only. On CPU it prints a
  note and runs fp32.

The training loop is described in the `train_bp` module docstring:

* truncated BPTT, carrying the detached `CoreState` per stream
* AdamW over `model.parameter_groups(weight_decay)`
* linear warm-up, then cosine to `lr*min_lr_ratio`
* global grad-norm clip
* GradScaler under fp16
* checkpoints every `ckpt_every` steps and at the end
* manifest updated at start and end

**Loaders** (`train/data.py`):

* `ByteStreamLoader`: contiguous per-row streams with a one-patch overlap
  between chunks, and adaptation titles skipped.
* `PhysicsEpisodeLoader`: windows that never cross an episode end, with
  `reset` on a new episode.
* `AlignmentLoader`: alignment rows with `split == "train"` and
  `role == "train"` only. Question examples are built from `facts_train`
  with the eval templates, and any question text that appears in an eval
  file is dropped (`eval_question_texts`). A sentence whose subject or
  object mention ends past `align_max_bytes` bytes (or, without spans, a
  longer sentence) is dropped, so no target names an entity cut from the
  input (`stats["align_dropped_truncated"]`).
* `MixedBatcher`: one mixed batch per step.

Seeds are the run seed plus `LOADER_SEED_OFFSETS`. Physics splits use
`base_seed + PHYSICS_SPLIT_SEEDS` (train 1101, val 1102, test 1103).
Episodes are cached as npz.

**Leakage rules:**

* Heldout and adaptation facts never supervise the binding head and never
  enter the training bank.
* Adaptation articles never enter the text stream.
* Heldout articles stay in the text stream (S1.0 policy, measured by the
  `by_marked` breakdown).

**TRAIN additions (S1.1 implementation, all backward compatible):**

* Alignment sentences also need their triple (s, p, o) in
  `facts_train.jsonl`. `split == role == "train"` alone lets through
  symmetric facts listed in `facts_withheld.jsonl` (15 records in the small
  data, e.g. `Q31 P47 Q32`), whose object is a heldout subject.
* Split guard in `train.data`: `SplitGuardError` (an `AssertionError`),
  `guarded_subjects(data_dir)` (heldout and adaptation subject QIDs from
  `marked_articles.tsv` and the subject column of `facts_heldout` /
  `facts_adaptation`, used only for the check), `read_train_facts(data_dir)`
  (raises on a guarded subject; used by the align stream and the training
  bank) and `check_data_manifest(data_dir)` (raises on `leakage_ok: false`).
* `PhysicsEpisodeLoader(..., max_balls=None)` pads the ball axis to N. Its
  batch has one extra key, `"episode"` (long `[B]`, episode index), which
  the model ignores.
* `train(..., stop_after=None, verbose=True)`: `stop_after` ends the run
  with a checkpoint and status `"interrupted"` after that many steps while
  `tcfg.steps` stays the schedule length (used by the resume test). The
  summary also has `"status"`.
* Physics data always uses `base_seed = 0` (`PHYSICS_DATA_BASE_SEED`), so
  the run seed never moves the train split onto the val or test seed.
* The manifest has the extra keys `"streams"`, `"memory_bank_entries"` and
  `"params"`. On `--resume`, the configs come from the checkpoint, and
  `--steps`, `--log-every`, `--ckpt-every` and `--amp` still apply.

**Resume:** restores everything in the checkpoint (section 6). TRAIN's
tests check that a CPU tiny run of 4 steps equals 2 steps + resume + 2
steps, comparing loss values and parameters exactly.

* Resuming from a checkpoint older than a step checkpoint already in
  `--out` is refused unless `--branch NAME` is given; the run then
  continues in `<out>/branches/NAME`. Log records after the resume step
  with no later checkpoint are moved to `logs/<file>.stale-<step>`.
* Ctrl-C stops at the next step boundary (checkpoint, status
  `interrupted`); a second Ctrl-C or another `KeyboardInterrupt` stops at
  once and rolls back a step whose update has not started (loader and RNG
  states), so every interrupt checkpoint is an exact resume point (tested
  with a mid-step interrupt and a real SIGINT). Any other exception sets
  status `crashed` with `error`, writes an emergency checkpoint under the
  same rule (`emergency_ckpt`) and re-raises. A checkpoint is never
  written from inside the optimizer update.

## 10. Tests each owner writes (minimum)

* **MODEL**
  * the equivalences in section 2
  * inactive columns keep h and F bit-identical
  * exactly k active columns per step
  * `||F||_F <= plastic_bound`, and F decays to 0 without updates
  * the memory reader gives gradient to `W_q` and `W_o`, none to the
    codes, and zeros for an empty bank
  * the physics encoder is permutation invariant and ignores padded balls
  * preset parameter budgets
  * `forward` on a tiny mixed batch gives every loss key finite, and
    backward works
  * checkpoint round trip gives identical outputs
  * same seed gives identical init
  * `bytes_to_patches` padding and lengths
* **REASON**
  * key similarities as stated
  * `build_memory_from_facts` metadata and the inverse with `derived_from`
  * every template and composition parses, and the longest template wins
  * fabricated subjects come back unresolved
  * 1-hop and 2-hop answers on a synthetic fact set
  * abstention on absent, retracted, quarantined and low-belief entries,
    and on broken chains
  * an edit is visible immediately
  * every trace field is present and JSON-serialisable
  * the metric functions on hand-made inputs, including the NaN
    denominators and the CV baseline on free flight (exact with
    gravity 0 and no walls)
* **TRAIN**
  * byte continuity across batches and the one-patch overlap
  * excluded titles never appear
  * loader `state_dict` round trip gives identical next batches
  * physics windows, `reset` and value targets against a direct loop
  * align filtering, so no heldout or adaptation subject and no eval
    question text gets in
  * the trainer writes manifest, config, logs and checkpoints on a tiny
    synthetic data dir
  * resume equivalence

## 11. Smoke commands (after integration)

```
cd unified
/tmp/claude-0/venv/bin/python -m ucm.train.train_bp --config smoke --data /tmp/claude-0/ucm_data --out runs/smoke1 --steps 300 --device cpu --seed 0
/tmp/claude-0/venv/bin/python -m ucm.eval.run --ckpt runs/smoke1/ckpt/last.pt --data /tmp/claude-0/ucm_data --out runs/smoke1/eval --device cpu --max-items 200
```
