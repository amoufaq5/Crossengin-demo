# S1 FREEZE (registered settings for the study runs)

Written 2026-12-26, before any study run, from the owner's tuning results on the local RTX 2060 Super
(PREREG.md section 9 and Amendments 1-6). The harness reads only the `freeze-json` block below; the text
around it is a record for readers.

## Source

- Tuning outputs, timing probe and plans: branch `s1-tune-study1` (commit
  `7a34af0a41d27491dd91f2842f8bbc1dd62962a7`), folder `unified/experiments/s1/tuning/study1/`
  (`tune/freeze_draft.json` is the block below, unchanged; `pod_facts.json` records the study data
  manifest sha256 and the repository head `afa6b7d` the tuning and probe ran on).
- Labels: everything on that branch is dev/smoke, not study (tuning on the `smoke` preset, dev data,
  seeds 900-902; the timing probe records seconds per step and memory only).

## Selected settings (tuning summary, full grid, 3,000 steps, seed 900)

| Arm | Selected on `smoke` | Reruns (val bpb, dev/smoke) | Study lr (x 0.6, section 9) |
|---|---|---|---|
| A backprop | configuration 4, lr 0.002 (lowest final val bpb) | s901 3.1176, s902 3.1017 | 0.0012 |
| B predictive coding | configuration 1, lr 0.0003, inference_iters 4, state_lr 0.05 (lowest final val bpb) | s901 3.6870, s902 3.6625 | 0.00018 |
| C Forward-Forward | configuration 7, lr 0.001, theta 2.0, rho 0.25 (3 configurations within 0.01 bpb of the lowest; lowest final physics loss) | s901 3.7406, s902 3.7577 | 0.0006 |
| D backprop + plastic layer | configuration 4, lr 0.002 (lowest final val bpb) | s901 3.1304, s902 3.1475 | 0.0012 |

## Run settings

- GPU: NVIDIA GeForce RTX 2060 SUPER (the local path of Amendment 2). `"local_limits": "none"`
  (Amendment 4): every run trains its 20,000 registered steps however long it takes; no wall-clock cap,
  no contingency K1 and no budget pause. Electricity (0.075 USD per hour) is recorded, never a limit.
- Contingency K2 (Amendment 2, A2.4), invoked and reported: micro-batches A 1, B 1, C 2, D 2 (the
  smallest counts whose peak memory stayed within 90% of 8,192 MB in the timing probe). D's count comes
  from its re-time with Amendment 6.
- Projection from the probe timings (estimates, not study numbers): A 4.373, B 8.282, C 16.045,
  D 15.130 s per step plus 0.401 s overhead; training about 757 h plus a 12 h evaluation allowance,
  about 32 days of running time; run order A101, B101, C101, D101, then seeds 102 and 103.
- Code: Amendment 4 (fp16 memory pre-search), Amendment 5 (B reuses its memory candidates within a
  step; drift monitored on log steps) and Amendment 6 (D recomputes its plastic loop in backward) are in
  force on the repository head above.

```freeze-json
{
  "arms": {
    "A": {
      "lr": 0.0012
    },
    "B": {
      "lr": 0.00018,
      "rule_config": {
        "inference_iters": 4,
        "state_lr": 0.05
      }
    },
    "C": {
      "lr": 0.0006,
      "rule_config": {
        "rho": 0.25,
        "theta": 2.0
      }
    },
    "D": {
      "lr": 0.0012
    }
  },
  "data_manifest_sha256": "ad40554d7727f93974d41779ea1dee8217074737b07a3cc6dc40276f810d7b33",
  "gpu": "NVIDIA GeForce RTX 2060 SUPER",
  "local_limits": "none",
  "micro_batches": {
    "A": 1,
    "B": 1,
    "C": 2,
    "D": 2
  },
  "projection": {
    "b_inference_iters": 4,
    "budget_usd": 60.0,
    "created_utc": "2026-12-25T22:48:37+00:00",
    "eval_hours": 12.0,
    "eval_hours_per_run": 1.0,
    "overhead_s_per_step": 0.400818136583329,
    "peak_mem_mb": {
      "A": 7080.70263671875,
      "B": 5747.1650390625,
      "C": 5761.75,
      "D": 4737.77294921875
    },
    "reserve": 0.15,
    "s_per_step": {
      "A": 4.372561489999953,
      "B": 8.281875122999963,
      "C": 16.0451537025001,
      "D": 15.129606809510733
    },
    "spent_usd": 7.2767,
    "total_usd": 73.62,
    "training_hours": 757.208,
    "tuning_grid": "done",
    "tuning_usd": 0.0
  },
  "shared_config_sha256": "7b955e40d504fe2315dc55372f6166c6e9c17c938c10a151c59de331f4553699",
  "steps": 20000,
  "usd_per_hour": 0.075
}
```
