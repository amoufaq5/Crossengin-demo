# Archive: source removed under audit F-10

## Why

Audit finding **F-10**: about 21k lines of CrossEngin source were reachable
only from tests. No shipped program imported them: not the binaries that
`make install` builds, not the experiment drivers, benchmarks or tools, and
not any script. The tests made them look supported. **Owner decision,
2026-12-14:** remove those source files and the tests that only exercise them,
and record them here so that any of them can be restored.

## Restoring

Every file listed below exists unchanged at commit

    9f523c295e041972509471c59677f80890a136de

Restore one or more files with:

```sh
git checkout 9f523c295e041972509471c59677f80890a136de -- <path> [<path> ...]
# e.g. the whole WebRTC/ICE/TURN stack and its tests:
git checkout 9f523c295e041972509471c59677f80890a136de -- src/federation/webrtc.nova src/federation/ice.nova \
    src/federation/ice_turn.nova src/federation/turn.nova src/federation/turn_server.nova \
    src/federation/stun_rfc8489.nova src/federation/srtp.nova src/safety/md5.nova src/safety/sha1.nova \
    tests/unit/test_webrtc.nova tests/unit/test_ice.nova tests/unit/test_ice_turn.nova \
    tests/unit/test_turn.nova tests/unit/test_turn_server.nova tests/unit/test_stun_rfc8489.nova \
    tests/unit/test_srtp.nova tests/unit/test_md5.nova tests/unit/test_sha1.nova
```

A restored module comes back test-only, as it was. To ship it, import it from
a program that `make install` builds and add an end-to-end test.

## How the list was made

A module was removed only if the transitive closure of `import "..."`, taken
from every real entry point, does not reach it. The entry points were:

- `examples/*.nova` (every binary `make install` / `make cross-windows`
  builds, plus the other examples);
- `experiments/**/*.nova` and the NOVA heredocs in `experiments/**/*.sh`
  (for example `experiments/e2/e2_driver.nova`, which needs
  `src/bench/calibration.nova`);
- `tests/tools/*.nova`, `tests/benchmark/*.nova` (`make benchmark`),
  `tests/ce_test.nova`, `tests/sa4_harness.nova`, the checked-in driver
  programs under `tests/integration/_*/`;
- NOVA programs embedded in `scripts/*.sh` (for example
  `scripts/bench_simd_production.sh`).

`std/` imports were ignored. The integration scenarios' inline drivers were
counted as tests, not as programs. A scenario whose drivers exercise only
removed modules was removed too: three of them are listed below. Scenario W's
`stream_audio` half was cut. No CI job ran any of these scenarios.

## Removed source: 52 files, 20,864 lines

| Area | Files | LOC |
|---|---:|---:|
| `src/federation/` | 13 | 11,214 |
| `src/parts/action/` | 5 | 1,886 |
| `src/safety/` | 3 | 1,770 |
| `src/persistence/` | 1 | 1,233 |
| `src/agent/` | 4 | 1,207 |
| `src/data/` | 2 | 610 |
| `src/io/transducers/` | 1 | 394 |
| `src/learning/` | 2 | 245 |
| `src/parts/goals/` | 2 | 274 |
| `src/ingest/` | 1 | 231 |
| `src/kg/` | 1 | 226 |
| `src/mind/` | 2 | 217 |
| `src/net/tls/` | 1 | 212 |
| `src/parts/imagination/` | 3 | 186 |
| `src/bench/` | 1 | 183 |
| `src/parts/meta/` | 2 | 182 |
| `src/editions/` | 1 | 155 |
| `src/parts/episodic/` | 1 | 137 |
| `src/io/effectors/` | 3 | 125 |
| `src/parts/soul/` | 2 | 106 |
| `src/audit/` | 1 | 71 |
| **Total** | **52** | **20,864** |

### `src/federation/` (13 files, 11,214 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/federation/gossip_relay_secure.nova` | 965 | Noise-XK wrap of relay payloads (R26E.2/R27C); /relay_secure only printed a pointer |
| `src/federation/ice.nova` | 436 | ICE agent, RFC 8445 subset (R30C) |
| `src/federation/ice_turn.nova` | 717 | ICE-TURN integration layer (R35D) |
| `src/federation/nat_traversal.nova` | 1,475 | STUN-like NAT discovery (R23E/R31C); /nat only printed a pointer |
| `src/federation/raft_cluster.nova` | 181 | in-memory Raft cluster harness (ADR-0086 Phase 5) |
| `src/federation/raft_core.nova` | 216 | Raft consensus core; federation uses Bully leader_election |
| `src/federation/raft_membership.nova` | 106 | Raft joint-consensus membership change |
| `src/federation/raft_partition.nova` | 114 | Raft partition simulator |
| `src/federation/srtp.nova` | 998 | SRTP codec, RFC 3711 (R34C); WebRTC media path |
| `src/federation/stun_rfc8489.nova` | 1,300 | RFC 8489 STUN client (R30C) |
| `src/federation/turn.nova` | 2,768 | TURN client codec, RFC 5766/8656 (R34B..R38D) |
| `src/federation/turn_server.nova` | 1,289 | TURN server state machine (R38C) |
| `src/federation/webrtc.nova` | 649 | WebRTC data-channel signaling + DTLS stub (R28E); /webrtc only printed a pointer |

### `src/parts/action/` (5 files, 1,886 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/parts/action/action_atoms.nova` | 534 | Intent record (parts/action, ADR-0093) |
| `src/parts/action/action_module.nova` | 686 | action orchestrator (ADR-0093) |
| `src/parts/action/goal_templates.nova` | 237 | per-goal operand templates (ADR-0112) |
| `src/parts/action/motor_map.nova` | 255 | activation -> effector registry (ADR-0107) |
| `src/parts/action/operand_builder.nova` | 174 | operand synthesizer (ADR-0109) |

### `src/safety/` (3 files, 1,770 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/safety/bignum.nova` | 721 | 256-bit bignum (P3.9); shipped code uses bignum_256 / bignum_2048 (and src/mind/bignum.nova, which stays) |
| `src/safety/md5.nova` | 538 | MD5; only consumer was TURN |
| `src/safety/sha1.nova` | 511 | SHA-1 / HMAC-SHA1; only consumers were TURN and SRTP |

### `src/persistence/` (1 files, 1,233 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/persistence/chat_state.nova` | 1,233 | chat-state save/load API (R39C); never wired into the chat (it uses snapshot_disk) |

### `src/agent/` (4 files, 1,207 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/agent/autonomous_loop.nova` | 616 | always-on autonomous agent loop (ADR-0057); no binary runs it |
| `src/agent/loop_action.nova` | 152 | action-loop step for autonomous_loop |
| `src/agent/tool_goal_plan.nova` | 192 | goal -> tool-plan bridge (ADR-0054 follow-up) |
| `src/agent/tool_use.nova` | 247 | tool-use planning/execution (ADR-0054); chat uses effector_mcp directly |

### `src/data/` (2 files, 610 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/data/pdf_text.nova` | 292 | PDF text extraction (ADR-0053); no ingest path calls it |
| `src/data/table.nova` | 318 | CSV / Markdown table decoder (ADR-0053); no ingest path calls it |

### `src/io/transducers/` (1 files, 394 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/io/transducers/stream_audio.nova` | 394 | audio-capture streaming source (P2.5) |

### `src/learning/` (2 files, 245 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/learning/atom_birth_monitor.nova` | 125 | atom birth monitor; never wired |
| `src/learning/learning_policy.nova` | 120 | ML policy gate (ADR-0096); never wired |

### `src/parts/goals/` (2 files, 274 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/parts/goals/goal_persistence.nova` | 105 | goal persistence; never wired |
| `src/parts/goals/planner.nova` | 169 | keyword-heuristic planner (ADR-0113), only used by parts/action |

### `src/ingest/` (1 files, 231 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/ingest/web_scheduler.nova` | 231 | topic-scoped web-fetch scheduler |

### `src/kg/` (1 files, 226 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/kg/schemas.nova` | 226 | entity-type schema validation; never wired |

### `src/mind/` (2 files, 217 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/mind/search_uni.nova` | 84 | unification-driven backward proof search (ADR-0088); verify/search do not use it |
| `src/mind/unify.nova` | 133 | first-order unification, only used by search_uni |

### `src/net/tls/` (1 files, 212 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/net/tls/tls_state.nova` | 212 | TLS connection-state enum scaffold (R86); the TLS stack never imported it |

### `src/parts/imagination/` (3 files, 186 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/parts/imagination/counterfactual.nova` | 61 | counterfactual reasoning; never wired |
| `src/parts/imagination/dream_recombination.nova` | 46 | dream recombination; never wired |
| `src/parts/imagination/scenario_planner.nova` | 79 | scenario planner; never wired |

### `src/bench/` (1 files, 183 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/bench/bench_bank_ext.nova` | 183 | extended reasoning benchmark bank; no bench or experiment loads it |

### `src/parts/meta/` (2 files, 182 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/parts/meta/long_horizon_goals.nova` | 82 | long-horizon goals; never wired |
| `src/parts/meta/theory_of_mind.nova` | 100 | user-as-concept theory of mind; never wired |

### `src/editions/` (1 files, 155 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/editions/edition_gate.nova` | 155 | tiered-edition capability gate; never wired |

### `src/parts/episodic/` (1 files, 137 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/parts/episodic/consolidation.nova` | 137 | episodic consolidation; never wired |

### `src/io/effectors/` (3 files, 125 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/io/effectors/effector_code_exec.nova` | 20 | "compute" tool backend; only reached via tool_use / action_module |
| `src/io/effectors/effector_file_ops.nova` | 40 | sandboxed file read/write tool backend; only reached via tool_use / action_module |
| `src/io/effectors/effector_http_action.nova` | 65 | outbound HTTP tool backend; only reached via tool_use / action_module |

### `src/parts/soul/` (2 files, 106 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/parts/soul/goals_in_soul.nova` | 55 | soul goals tier; never wired |
| `src/parts/soul/values.nova` | 51 | soul values (ADR-0034); never wired |

### `src/audit/` (1 files, 71 LOC)

| File | LOC | What it was |
|---|---:|---|
| `src/audit/audit_reader.nova` | 71 | decision-log reader; the binaries only write the log |

`src/parts/action/README.md` (40 lines) was removed with its directory. The
`src/editions/` directory is gone too, because `edition_gate.nova` was its only
file.

## Removed tests

### Unit tests: 51 files, 14,594 lines

Each of these imports only removed modules, apart from `tests/ce_test.nova`
and small fixtures such as `str_safe`, `gossip` and `atom_store`.

| File | LOC |
|---|---:|
| `tests/unit/test_action_atoms.nova` | 194 |
| `tests/unit/test_action_module.nova` | 590 |
| `tests/unit/test_atom_birth_monitor.nova` | 84 |
| `tests/unit/test_audit_reader.nova` | 62 |
| `tests/unit/test_autocompact_trigger.nova` | 265 |
| `tests/unit/test_autonomous_loop.nova` | 102 |
| `tests/unit/test_bench_bank_ext.nova` | 40 |
| `tests/unit/test_bignum.nova` | 509 |
| `tests/unit/test_chat_state_persistence.nova` | 813 |
| `tests/unit/test_consolidation.nova` | 68 |
| `tests/unit/test_counterfactual.nova` | 51 |
| `tests/unit/test_dream_recombination.nova` | 42 |
| `tests/unit/test_edition_gate.nova` | 114 |
| `tests/unit/test_goal_persistence.nova` | 60 |
| `tests/unit/test_goal_templates.nova` | 134 |
| `tests/unit/test_goals_in_soul.nova` | 35 |
| `tests/unit/test_ice.nova` | 466 |
| `tests/unit/test_ice_turn.nova` | 895 |
| `tests/unit/test_ingest_web_scheduler.nova` | 103 |
| `tests/unit/test_learning_policy.nova` | 71 |
| `tests/unit/test_long_horizon_goals.nova` | 46 |
| `tests/unit/test_loop_action.nova` | 137 |
| `tests/unit/test_md5.nova` | 285 |
| `tests/unit/test_motor_map.nova` | 169 |
| `tests/unit/test_nat_traversal.nova` | 1,204 |
| `tests/unit/test_operand_builder.nova` | 206 |
| `tests/unit/test_pdf_text.nova` | 168 |
| `tests/unit/test_planner.nova` | 124 |
| `tests/unit/test_raft_cluster.nova` | 104 |
| `tests/unit/test_raft_core.nova` | 160 |
| `tests/unit/test_raft_membership.nova` | 94 |
| `tests/unit/test_raft_partition.nova` | 81 |
| `tests/unit/test_relay_secure.nova` | 376 |
| `tests/unit/test_relay_secure_binary.nova` | 432 |
| `tests/unit/test_scenario_planner.nova` | 43 |
| `tests/unit/test_schemas.nova` | 78 |
| `tests/unit/test_search_uni.nova` | 81 |
| `tests/unit/test_sha1.nova` | 352 |
| `tests/unit/test_srtp.nova` | 1,088 |
| `tests/unit/test_stream_audio.nova` | 29 |
| `tests/unit/test_stun_rfc8489.nova` | 632 |
| `tests/unit/test_table.nova` | 92 |
| `tests/unit/test_theory_of_mind.nova` | 47 |
| `tests/unit/test_tls_state.nova` | 174 |
| `tests/unit/test_tool_goal_plan.nova` | 122 |
| `tests/unit/test_tool_use.nova` | 152 |
| `tests/unit/test_turn.nova` | 2,197 |
| `tests/unit/test_turn_server.nova` | 792 |
| `tests/unit/test_unify.nova` | 82 |
| `tests/unit/test_values.nova` | 28 |
| `tests/unit/test_webrtc.nova` | 321 |

### Integration scenarios: 3 files, 1,830 lines

| File | LOC | Exercised |
|---|---:|---|
| `tests/integration/scenario_oooo_nat_traversal.sh` | 801 | `nat_traversal` + `stun_rfc8489` |
| `tests/integration/scenario_xxxx_relay_secure.sh` | 526 | `gossip_relay_secure` |
| `tests/integration/scenario_zzzz_relay_binary.sh` | 503 | `gossip_relay_secure` binary path |

### Tests trimmed, not removed

| File | Change |
|---|---|
| `tests/unit/test_effectors.nova` | The `code_exec` / `file_ops` / `http_action` cases are gone; the `effector_mcp` case is kept. |
| `tests/unit/test_snapshot_disk_full.nova` | The unused `import` of `src/parts/soul/values.nova` is gone. The test never called it. |
| `tests/integration/scenario_w_audio_capture.sh` | PART 2, the `stream_audio` driver, is gone. PART 1, the `scripts/audio_capture.sh` WAV checks, is kept. |

## Other changes made with the removal

- `examples/crossengin_chat.nova`: the `/help` lines and info replies for
  `/nat`, `/relay_secure` and `/webrtc` are gone. They only printed
  "ships in src/federation/..." for modules that no binary used. Those
  commands now get the generic `(unknown command: ... -- try /help)`.
  `/relay` stays, because `gossip_relay.nova` is still used. Nothing else in
  the chat changed.
- These docs no longer present the removed modules as available: `README.md`
  (status table, module inventory), `ARCHITECTURE.md` (module tables and
  catalog), `ANALYSIS.md`, `docs/CHAT_USAGE.md`,
  `docs/USER_GUIDE_DEPLOY_DATA_COMPARE.md` (PDF row), `docs/SHIP_AS_APP.md`,
  `STT_AUDIT.md` and `src/parts/perception/README.md`. ADRs, audit write-ups,
  session logs and round notes still mention these modules. They are left
  unchanged as historical records.

## Kept on purpose

These modules are test-heavy but still reachable from a real entry point, so
they stay:

| Module | Reached from |
|---|---|
| `src/bench/calibration.nova` | `experiments/e2/e2_driver.nova` (CI: E2 harness scenario) |
| `src/learning/bayesian_updates.nova` | `tests/benchmark/kg_synthetic_loader.nova` (`make benchmark`) |
| `src/parts/meta/self_improve.nova`, `src/sim/world_model.nova` | `tests/benchmark/bench_self_improve.nova` (`make benchmark`) |
| `src/learning/confidence_thresholds.nova` (and its unit test) | `unified/tests/test_memory.py::test_constants_match_nova`, which checks the Python port's constants against it |
| `src/mind/bignum.nova` | `src/mind/verify.nova`; only `src/safety/bignum.nova`, an unrelated module, was removed |

`src/federation/gossip.nova` still has the `RELAY_BIN` / `gossip_set_srl_state`
hooks that `gossip_relay_secure` used. They are in a shipped module and are
inert without a relay-secure state, so they were left alone.
