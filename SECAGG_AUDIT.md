# Secure Aggregation (SecAgg) Audit

**Status (A2.5).** SecAgg v4 is the **default** secure-aggregation
protocol. It is double masking after Bonawitz et al. (CCS 2017, the
actively secure variant) with wire protocol **v4-sa3**: a pinned Ed25519
roster, verifiable Shamir shares and a complaint round with verifiable
blame. `CE_SECAGG_ENABLED=1` runs it on the chat soul (`/fed_join`) and on
the fed coordinator unless `CE_SECAGG_MODE` says otherwise.

- The earlier protocol **v3n-sa** (pairwise additive masking with
  pre-shared pair tokens, A1) stays available only behind an explicit
  legacy flag: `CE_SECAGG_MODE=v3n-sa` **and** `CE_SECAGG_LEGACY=1`.
  Both sides then print a one-line LEGACY banner. See Part 2.
- The **DH key-agreement variants** of the old protocol (v2-sa-dh on a
  256-bit group and v2-sa-dh-2048 on RFC 7919 Group 14; `CE_SECAGG_DH`,
  `CE_SECAGG_DH_2048`, `CE_SECAGG_ALLOW_WEAK_DH`) were **deleted** in
  A2.5. The coordinator relayed the DH public keys without
  authentication, so it could man-in-the-middle every pair secret. Each
  of those variables is now refused. See Part 3.
- With `CE_SECAGG_ENABLED` unset nothing changed: `/fed_join` and the
  coordinator speak plain v1 (trusted coordinator plus local DP,
  `FEDERATED_AUDIT.md`).

**Contents.**
- Part 1 -- SecAgg v4 (protocol v4-sa3): configuration, threat model,
  what is and is not covered, operator setup, wire summary, tests, and
  the design reference (A2.0 to A2.4c).
- Part 2 -- Legacy: v3n-sa (behind `CE_SECAGG_LEGACY=1`).
- Part 3 -- History: the protocol timeline, the corrections, the removed
  DH modes, and the bignum, Byzantine-aggregation and Ed25519 appendices.

## Part 1 -- SecAgg v4 (protocol v4-sa3)

### Configuration (A2.5)

Protocol selection is `sa4f_select` in `src/learning/sa4_fed.nova`. The chat
(`examples/crossengin_chat.nova`) and the coordinator
(`examples/crossengin_fed_coordinator.nova`) both call it, so both sides
take the same decision. With `CE_SECAGG_ENABLED=1`:

| Environment | Result (chat soul and coordinator alike) |
|---|---|
| `CE_SECAGG_MODE` unset, empty, `v4` or `v4-sa` | SecAgg v4, protocol v4-sa3 on the wire. |
| ... and `CE_SECAGG_ROSTER`, `CE_SECAGG_V4_TAGS` or (soul only) `CE_SECAGG_ID_KEY` unset or empty | Refused. The message names each missing variable and the setup steps (`scripts/secagg_keygen.sh`, the roster file, the identity key, the pinned tags). Never a fallback to v3n-sa or to plain v1. |
| `CE_SECAGG_MODE=v3n-sa` and `CE_SECAGG_LEGACY=1` | Legacy v3n-sa (Part 2). One banner line on each side: `LEGACY protocol v3n-sa (CE_SECAGG_LEGACY=1): weaker than the default SecAgg v4 (no signed roster, no verifiable shares, no safe dropout handling); see SECAGG_AUDIT.md`. |
| `CE_SECAGG_MODE=v3n-sa` without `CE_SECAGG_LEGACY=1` | Refused: v3n-sa is the legacy protocol, weaker than v4. The flag is on only for the exact value `1`. |
| `CE_SECAGG_LEGACY=1` with any other mode (including unset) | Refused: the flag applies only to `CE_SECAGG_MODE=v3n-sa`. |
| Any other `CE_SECAGG_MODE` | Refused (`v4` (the default) or `v3n-sa` (legacy)). |
| `CE_SECAGG_DH`, `CE_SECAGG_DH_2048` or `CE_SECAGG_ALLOW_WEAK_DH` set to any non-empty value | Refused in every mode: the DH modes were removed. Checked first. |
| `CE_SECAGG_ALLOW_RECON` set in v4 | Refused: it is a v3n-sa option; v4 handles dropouts in the protocol. |

Without `CE_SECAGG_ENABLED=1` (unset, empty or `0`) there is no SecAgg and
the behaviour is the same as before A2.5. As since A2.3c, `CE_SECAGG_MODE`
set to `v4`, `v4-sa` or an unknown value without `CE_SECAGG_ENABLED=1` is
refused, because it would otherwise fall back to plain v1, which sends each
soul's stats in the clear; `CE_SECAGG_MODE=v3n-sa` alone is ignored, as
before.

How the refusals look: the chat prints `fed_join: [SECAGG] refusing: ...`
(selection) or `fed_join: [SA4] refusing: ...` (v4 setup) and dials
nothing; the coordinator prints `fed-coord: [SECAGG] REFUSE: ...` or
`fed-coord: [SA4] REFUSE: ...` and exits 1 before it listens.

### Threat model

**Parties.** N souls, 2 ≤ N ≤ 255, each pinned by its Ed25519 public key
in one roster that every party loads; and a coordinator that relays every
line, holds no signing key and is not trusted. The threshold is
t = max(⌊2N/3⌋+1, ⌊N/2⌋+1).

**Goal.** The coordinator learns the per-word sum (mod 2^32) of the input
vectors of the souls in U3 and nothing else about any single honest soul's
input, even when it deviates from the protocol: it may drop, reorder,
alter or forge lines, show different souls different sets, lie about
dropouts, replay round ids and collude with some souls (up to the
collusion bound below). This is a privacy goal: such a coordinator can
still remove souls or cancel rounds (see "What is and is not covered").

**Mechanism** (details in the design reference below). In R0 each soul u
draws two X25519 key pairs (c_u for share encryption, s_u for the pairwise
masks) and a self-mask seed b_u, splits b_u and s_u^SK t-of-N with GF(256)
Shamir (each soul's roster position is its Shamir x), commits to every
share (B_u and a Merkle root M_u) and signs the `SA4_ADV` with its roster
key. Shares go to each peer sealed under a one-time key e_uv, under a
signed share root; a receiver whose share fails its check sends a signed
complaint instead of aborting. The masked vector is
y_u = x_u + PRG(b_u) + Σ_{v∈U2, v>u} PRG(s_uv) − Σ_{v∈U2, v<u} PRG(s_uv).
Each soul signs the transcript T3 (H1, the U2 and U3 bitmaps); only after t
valid signatures over the T3 it signed does it reveal, for every v in U2,
v's b-share if v is in that U3 and v's s-share otherwise -- never both.
The coordinator rebuilds each b_u and each dropped soul's s key from t
reveals, checks them against the commitments, unmasks the sum over U3 and
publishes one `FED_AGGREGATE_SUM` per pinned tag.

**Assumptions.** Each honest soul keeps its identity seed
(`CE_SECAGG_ID_KEY`) secret, has OS entropy (`sac_os_rng`; without it no
round runs), keeps its last-round file in persistent storage, and pins the
same roster and tag set as the others, compared out of band. The
operators distribute the roster; the coordinator never chooses the souls
or the tags.

**Collusion bound.** To learn one honest soul v's input, the coordinator
needs t shares of both b_v and s_v^SK. An honest soul reveals one kind
about v, and only after t valid SIG3 signatures over the U3 it signed,
so the b- and s-reveals about v come from disjoint groups of honest
souls. With C souls colluding with the coordinator, a leak needs
2(t − C) ≤ N − C, that is C ≥ 2t − N. There is also a trivial limit: if
U3 is v plus t − 1 colluders, the sum alone gives x_v. v4 is therefore
private against the coordinator plus C colluding souls only when
C ≤ 2t − N − 1 (and C < t − 1):

| N | t | Largest tolerated C |
|---|---|---|
| 3 | 3 | 1 |
| 4 | 3 | 1 |
| 5 | 4 | 2 |
| 10 | 7 | 3 |
| 255 | 171 | 86 |

`scenario_u4_evil.sh` checks both sides of this bound at N = 10 (A2.4a).

### What is and is not covered

**What this does and does not protect.**
- **What the coordinator sees.** It sees the sum per word over U3 (masks
  cancel only there), the sets, and who joined. With the minimum-present
  rule, a sum is published to the souls only when it covers at least
  min-present souls (default t).
- **The present flag is not private, and a tag one soul has is not
  hidden from the coordinator.** Each tag's `present` word is part of the
  sum, so the coordinator learns how many souls in U3 have samples for
  that tag. The coordinator unmasks every word: when only one soul in U3
  has samples for a tag, the coordinator learns that soul's promo and atr
  values for it exactly (the other souls add zeros). Withholding the tag
  hides it from the souls only. Pinned tags stop the coordinator asking
  for a tag of its choice; they do not stop a pinned tag from being rare.
  Operators should pin only tags that every soul is expected to have.
- **Unauthenticated lines.**
  - `FED_JOIN` is not authenticated, but a squatter cannot sign the ADV,
    so it is left out: denial of service only.
  - `FED_AGGREGATE_SUM` is unsigned, the same trust as in v3n-sa: a
    malicious coordinator can publish a wrong sum.
  - Reveals are attributed by connection only (FED_JOIN is
    unauthenticated and reveals are not signed). Since A2.4b a wrong
    b-share or s-share in a reveal no longer gives a wrong sum or kills the
    round: the coordinator excludes that revealer and still publishes the
    correct sum while t good shares remain (see "SecAgg v4-sa2: verifiable
    shares (A2.4b)").
  - A soul that sends an unopenable share, or one that does not match its
    signed commitment, is blamed since v4-sa3: its receiver complains
    instead of aborting, the sender is removed (code 1 with evidence, or
    3 / 4 unproven) and the receiver stays (see "SecAgg v4-sa3: complaint
    round (A2.4c)"). Up to v4-sa2 the receiver aborted (`bad_share` /
    `bad_commit`) and was recorded as "possibly a victim".
- **Scaling and denial of service.** The coordinator reads souls one
  after another (no `poll`), so a phase takes about as long as its
  slowest soul or the deadline. Joins are handled one at a time too: a
  client that opens connections and sends nothing costs up to 3 s each,
  so enough idle connections can use up the join window. Anyone who can
  reach the port can do that (and squat ids); expose the coordinator only
  to the souls (bind address, firewall).

**Blame (v4-sa3, A2.4c).**

- Covered: a sender of a share that does not open, has wrong fields or
  misses its commitment is removed (code 1, 3 or 4) and its honest
  receiver stays; a false complainer is removed (code 2 or 5) at its first
  judged complaint that the accused answers with an opening; if the
  accused does not open (silent, its END 5 lost, or colluding with the
  liar), the accused is removed instead (code 3) and the complainer stays
  for that pair (each judged pair still removes one soul); the round
  completes while |U2| ≥ t; no transferable evidence can be made against
  an honest soul; a malicious
  coordinator cannot open an honest share at an honest x (forged
  complaints get no OPEN).
- Not covered (SPEC A2.4c section 2):
  1. Off-polynomial but on-commitment shares (an inconsistent dealer) are
     still caught only at unmask by the v4-sa2 rebuild, which refuses the
     round and names the dealer; no continuation (needs a post-y removal,
     A2.4d).
  2. Structural faults (wrong ct length, bad / low-order / non-canonical
     e_pk, missing / duplicate / misaddressed SHARE, no SHSIG) are removed
     at receipt (code 0), not proven.
  3. Codes 3, 4 and 5 are not transferable: a cheater can always choose an
     unproven removal (stay silent, send a bad SHSIG). Removal is
     guaranteed, proof is not.
  4. A network MITM or a malicious coordinator can still remove honest
     souls (codes 3/4/5 or as dropouts) and cancel rounds. It cannot make
     transferable evidence against an honest soul or open an honest share
     at an honest x. The coordinator has no signing key and is not
     accountable; `FED_AGGREGATE_SUM` stays unsigned.
  5. ADV equivocation is not blamed: two valid ADVs of one soul are proof,
     but they are not collected; the affected honest souls are removed
     unproven. A1 (a corrupt receiver's second ADV shown to an honest
     sender): with an honest coordinator and a network attacker that swaps
     only the ADV, the sender cannot verify the complaint (signed over the
     coordinator's H1, not its own), sends no OPEN and gets code 3; if the
     complaint it is shown is also re-signed over its own H1 (a colluding
     coordinator, or an attacker on its downlink with the complainer's
     help) it opens and gets code 4. A2 (a corrupt sender's second ADV
     shown to an honest receiver): the receiver gets code 5.
  6. Faults after the final SET 2 are as in v4-sa2: wrong REVEAL shares
     (robust rebuild), a wrong y (indistinguishable from a wrong input),
     SIG3 problems (U4 shrinks).
  7. Liveness: |U2'| − t + 1 souls can still cancel a round, as they can
     by dropping out. Rounds are never published with a wrong sum.
  8. What operators do with codes 1 / 2 across rounds (roster eviction) is
     out of scope, as are input validity and poisoning.
  9. Transport corruption of a routed line gives an honest complainer code
     5; of an uplink line, an honest sender code 3 or 4 (only if someone
     complains).

**Verifiable shares (v4-sa2, A2.4b).**

**What it gives.**
- **Privacy is unchanged.** Every revealer is in U3 and could already
  garble the sum. B_u leaks nothing, and a proof carries only a hash of the
  other share. The collusion bound above still holds.
- **Robustness to |R| − t bad revealers in total.** Exclusion is global:
  a revealer caught with one bad share is left out for every secret, even
  ones it revealed honestly. So while at least t revealers have sent no
  share that fails its proof (that is, at most |R| − t liars in the whole
  round, not per secret), the published sum is exactly Σ_{U3} x_u, a
  well-defined result: b_u is the secret behind u's signed B_u. Proofs are
  checked lazily, only until t verify, so a liar after the t-th verified
  share is not looked at and not excluded (harmless: its share is unused). A wrong s-share in a
  round with a dropout no longer kills the round.
- **Honest revealers cannot be framed.** Their proofs always verify,
  because their soul checked the share in R2. Blame for an inconsistent
  dealer is sound.
- **Clamped bits.** An s-share error confined to the bits X25519 clamps
  gives the same s_pk and the same DH. It is harmless and is accepted with
  no exclusion.
- **Liars outside the first t** are not looked for. They did not affect
  the result.

**What it does not give.**
- **Reveals are still attributed by connection only.** FED_JOIN is
  unauthenticated and reveals are unsigned, so an exclusion names a
  connection, not a provable signer. A signed reveal batch was optional
  in the design and is not shipped.
- **`FED_AGGREGATE_SUM` is still unsigned.** A malicious coordinator can
  still publish a wrong sum to the souls.
- **No complaint round in v4-sa2.** A dealer that sealed a receiver a
  share that did not match its commitment made that receiver abort with
  `bad_commit`; the receiver was recorded as "possibly a victim" and the
  dealer was not blamed (a revealed directional c key proves nothing on
  its own: ChaCha20-Poly1305 is not key-committing). Protocol v4-sa3
  (A2.4c) closes this with one-time share keys and a signed share root:
  see "SecAgg v4-sa3: complaint round (A2.4c)".

**Still open** (from the upgrade path in Part 3): signed results
(`FED_AGGREGATE_SUM` is unsigned), blame for ADV equivocation and for
faults after the final U2 (A2.4d), and TLS on the coordinator connection.
The present flag of a tag is part of the published sum (see above). A soul
can still submit a garbage but well-formed input: v4 does not validate
inputs, and Byzantine-robust aggregation needs per-soul values, which SecAgg
hides (R9F appendix in Part 3).

### Operator setup

1. **Keys.** Each soul's operator creates a private directory for the key
   (for example `mkdir -p -m 700 ~/.ce`) and runs
   `scripts/secagg_keygen.sh <basepath> <id> <name>`. It writes
   `<basepath>.priv` (the raw 32-byte Ed25519 seed, mode 0600; this is
   `CE_SECAGG_ID_KEY`) and `<basepath>.pub` (the raw public key, mode
   0644), and prints the soul's roster line and the SHA-256 of the public
   key. The private seed stays on the soul's machine.
2. **Roster.** Collect the printed roster lines, ids ascending, under the
   header `crossengin-secagg-roster v1` in one file. Every party (each soul
   and the coordinator) installs the same file as `CE_SECAGG_ROSTER` and
   compares its fingerprint out of band.
3. **Identity.** Each soul sets `CE_SECAGG_ID_KEY` to its own seed file.
   `CE_FED_SOUL_ID`, if set, must equal the soul's roster name.
4. **Tags.** Everyone sets the same tag set,
   `CE_SECAGG_V4_TAGS=tag1,tag2,...`. Pin only tags that every soul is
   expected to have (see "The present flag is not private" above).
5. **Run dir.** Set `CE_RUN_DIR` to persistent storage on every party (the
   round counter and the last-round files live there).
6. **Check.** `examples/secagg_roster_check.nova` prints N, t, the
   fingerprint and each soul's id, name and x, and which entry the identity
   key belongs to.
7. **Run.** Start the coordinator with `CE_SECAGG_ENABLED=1`,
   `CE_SECAGG_ROSTER` and `CE_SECAGG_V4_TAGS`; then each soul runs the chat
   with `CE_SECAGG_ENABLED=1`, `CE_SECAGG_ROSTER`, `CE_SECAGG_ID_KEY` and
   `CE_SECAGG_V4_TAGS` and types `/cap grant network_send` and
   `/fed_join HOST:PORT`. `CE_SECAGG_MODE=v4` may be set but is not needed.

```
# coordinator
CE_SECAGG_ENABLED=1 CE_SECAGG_ROSTER=/etc/ce/roster \
CE_SECAGG_V4_TAGS=seed,user-teach CE_RUN_DIR=/var/lib/ce \
  ./bin/crossengin-fed-coordinator
# each soul
CE_SECAGG_ENABLED=1 CE_SECAGG_ROSTER=/etc/ce/roster \
CE_SECAGG_ID_KEY=$HOME/.ce/soul1.priv CE_SECAGG_V4_TAGS=seed,user-teach \
CE_RUN_DIR=$HOME/.ce/run ./bin/crossengin-chat
```

**Environment variables (v4).**

| Variable | Side | Meaning |
|---|---|---|
| `CE_SECAGG_ENABLED` | both | `1`: SecAgg (v4 by default). |
| `CE_SECAGG_MODE` | both | Unset, `v4` or `v4-sa`: v4. `v3n-sa`: legacy (needs `CE_SECAGG_LEGACY=1`). |
| `CE_SECAGG_ROSTER` | both | The pinned roster file. Required. |
| `CE_SECAGG_ID_KEY` | soul | This soul's 32-byte identity seed. Required. |
| `CE_SECAGG_V4_TAGS` | both | The pinned tag set. Required; must be equal everywhere. |
| `CE_FED_SOULS` | coordinator | Souls to wait for (default: the roster size; at least t). |
| `CE_SECAGG_V4_JOIN_MS` | coordinator | Join window (default 60 s). |
| `CE_SECAGG_V4_PHASE_MS` | coordinator | Deadline of each collecting phase (default 30 s). |
| `CE_SECAGG_V4_MIN_PRESENT` | coordinator | Minimum `present` count for a tag to be published (default t; at least 2). |
| `CE_SECAGG_EVIDENCE_DIR` | coordinator | Where evidence files for blame codes 1 and 2 are written. |
| `CE_SECAGG_V4_SOUL_MS` | soul | Bound on the whole `/fed_join` (default 360 s). |
| `CE_FED_PORT`, `CE_FED_BIND` | coordinator | Listen port and address (default 8777, 127.0.0.1). Expose the port only to the souls. |
| `CE_FED_WIRE_LOG` | coordinator | Append every line sent and received (mode 0600). |
| `CE_RUN_DIR` | both | Run dir for the round counter and the last-round files. |

Not used in v4: `CE_FED_MAX_ROUNDS`, `CE_FED_TOKEN` and the v3n-sa round
deadline (one round per coordinator process). Refused in v4:
`CE_SECAGG_ALLOW_RECON`, `CE_SECAGG_LEGACY=1`, and the removed DH variables.

**Roster file.** This is `CE_SECAGG_ROSTER`, parsed by
`src/learning/sa_roster.nova`.
- The first line other than blanks and `#` comments is the header
  `crossengin-secagg-roster v1`.
- Every other line is `<id> <name> <public key hex>`, one per soul.

The loader refuses the roster unless all of these hold:

| Item | Rule |
|---|---|
| Ids | Decimal u32, strictly ascending. Never derived from names. |
| Names | `[A-Za-z0-9_-]{1,64}`, unique. |
| Public keys | Unique, decode as a curve point, and not of small order. |
| Soul count | 2 ≤ N ≤ 255. |
| Size | Lines at most 1024 bytes; file at most 64 KiB; printable ASCII. |
| File | A regular file (opened `O_NOFOLLOW` and `O_NONBLOCK`, so a symlink or FIFO is refused), owned by the user or root, not writable by group or others. |

**Derived values.**
- Each soul's Shamir x is its position in id order, counting from 1
  (1..N; x = 0 is where the secret sits).
- The threshold is t = max(⌊2N/3⌋+1, ⌊N/2⌋+1).
- The fingerprint is the SHA-256 of the canonical roster text. Comments and
  spacing do not change it. Operators compare it out of band, and A2.2 binds
  it into every signed message.

**Identity key.** `CE_SECAGG_ID_KEY` must be a regular file, not a symlink.
It must be owned by the user, with no group or other permission bits, and
be exactly 32 bytes long. Its public key must equal exactly one roster
entry, and that entry is the soul's identity. The loaders for snapshot keys
(`merkle_signing_keypair_load`) do not make these checks, so this is a
separate key with a separate loader.

### Wire summary (v4-sa3)

Every line is at most 1000 bytes. All signed messages use the domain
`crossengin/v4-sa/v3/sig` and carry the message tag, the roster
fingerprint and the round. Since A2.4c the coordinator runs the phases in
the order 0, 1, 8, 9, 2, 3, 4 (`sa4c_phase_order`; state 9 only when a
complaint was forwarded).

| Step | Lines |
|---|---|
| Join | soul: `SECAGG_HELLO ce-fed v4-sa3`; coordinator: exactly `OK ce-fed v4-sa3 protocol accepted`; soul: `FED_JOIN <roster id> 1000`. The v3n-sa, v4-sa and v4-sa2 hellos are refused both ways (no fallback). |
| Round open | `SA4_ROUND` (round id, fingerprint, L, layout hash); the coordinator persists the round id first, the soul saves it before it handles the round. |
| Phase 0, ADV | soul: signed `SA4_ADV r id cpk spk bcm mroot sig` (8 tokens); coordinator: all ADVs and `SA4_SET r 1` (U1). |
| Phase 1, shares | soul: one `SA4_SHARE r from to epk ct` per peer (6 tokens), one `SA4_SHSIG r from sig`, `SA4_END`; coordinator: routes the shares, `SA4_SET r 5` (U2'). |
| Phase 8, check | soul: one signed `SA4_COMPLAINT r from about lh sig` per failing share, then END 4. |
| Phase 9, open (only after a complaint) | coordinator: the complaints and `SA4_ACCUSE r bm`; accused: `SA4_OPEN r from about e` per valid complaint, then END 5. Then verdicts and the final `SA4_SET r 2` (U2). |
| Phase 2, Y | soul: the masked vector in 100-word `SA4_Y` chunks, `SA4_END`; coordinator: `SA4_SET r 3` (U3). |
| Phase 3, SIG3 | soul: `SA4_SIG3` over T3; coordinator: all SIG3s and `SA4_SET r 4`. |
| Phase 4, reveals | soul: 7-token `SA4_REVEAL` lines (share and proof), `SA4_END`. |
| Result | coordinator: `FED_AGGREGATE_SUM <r> <tag> <sum promo> <sum atr> <present>` per published tag, then `BYE`. |
| Refusal | soul: one `SA4_ABORT` line with a code, then nothing. |

Byte layouts, the signed transcripts and the line sizes are in the design
reference below (A2.2a, A2.4b, A2.4c).

### Tests

- **Unit** (`tests/unit/`, run in CI by `scripts/test_ci.sh`):
  `test_gf256`, `test_shamir`, `test_saprg`, `test_sa_crypto`,
  `test_sa_roster`, `test_sa4_wire`, `test_sa4_commit`,
  `test_sa4_blame_kat`, `test_sa4_wipe_hash`, `test_sa4_soul`,
  `test_sa4_soul_api`, `test_sa4_soul_check`, `test_sa4_soul_dropout`,
  `test_sa4_soul_dropout2`, `test_sa4_soul_u4`, `test_sa4_soul_refuse`,
  `test_sa4_soul_refuse5`, `test_sa4_coord`, `test_sa4_coord2` to
  `test_sa4_coord6`, `test_sa4_coord_n3`, `test_sa4_coord_refuse`,
  `test_sa4_coord_refuse2`, `test_sa4_coord_blame`, `test_sa4_attack`,
  `test_sa4_fed`. The per-test check counts are in the design reference.
  A2.5 adds the protocol-selection cases to `test_sa4_fed` (148 checks):
  the `CE_SECAGG_MODE` parser, `sa4f_select_of` for every selection row
  (mode, legacy flag, removed DH variables; the `CE_SECAGG_ALLOW_RECON`
  refusal is covered by U4.refuse), and `sa4f_v4_unset_of` (which variables the setup
  hint names, on the soul and on the coordinator).
- **Integration** (all in CI with `CE_IT_STRICT=1`, where an environment
  SKIP is a failure):
  - `scenario_sroster.sh`: keygen script, roster checker, fingerprint
    against Python, agreement with openssl.
  - `scenario_sa4_pyref.sh`: the NOVA soul and coordinator against the
    independent Python reference `scripts/sa4_ref.py` (byte-identical
    transcripts, refusal cases, complaint / blame rounds with judged
    evidence, the soul differential).
  - `scenario_u4_secagg.sh`: v4 over the network with chat and Python
    souls. Since A2.5 `start_coord` and `chat_soul` no longer set
    `CE_SECAGG_MODE`, so the stages built on them run the default; U4.mixed
    sets `CE_SECAGG_MODE=v4` explicitly, and U4.refuse's `coord_once` /
    `chat_once` still set it except in the two default-mode checks (r1b and
    the empty roster). `scenario_u4_evil.sh` sets it through `_sa4_lib.sh`.
    U4.replay
    asserts that both the coordinator and the chat soul run v4-sa3 with the
    mode unset, and U4.refuse that an empty roster (coordinator) or an
    empty identity key (chat) is refused by name in the default mode.
  - `scenario_u4_evil.sh`: `scripts/secagg_evil_coord.py` attacks real
    chat and Python souls.
  - `scenario_u_secagg.sh`: the legacy v3n-sa protocol (Part 2) and the
    A2.5 selection: U.select (both sides: v3n-sa without the legacy flag,
    the flag without v3n-sa, an unknown mode, each removed DH variable with
    and without the legacy flags, and `CE_SECAGG_ENABLED=1` with no mode
    and no v4 setup refused by name; `CE_SECAGG_ENABLED` unset still plain
    v1) and U.v4default (a roster made with `scripts/secagg_keygen.sh`, no
    `CE_SECAGG_MODE` anywhere: the coordinator, two chat souls and a
    Python soul complete a v4-sa3 round).
- **Python reference**: `python3 -I scripts/sa4_ref.py --selftest`.

### Design reference

The sections below are the v4 design as it was built, step by step. They
are current: later steps say where they changed an earlier one.

#### SecAgg v4 primitives (A2.0)

SecAgg v4 is double masking after Bonawitz et al. (CCS 2017). It was
built in steps A2.0 to A2.5. A2.0 adds only the building blocks, as leaf
modules that unit tests and a benchmark use. The chat, the coordinator,
`federated_aggregator.nova` and v3n-sa (`secure_aggregation.nova`) do not
import them, so nothing in this document's v3n-sa description changes.

| Module | What it provides |
|---|---|
| `src/safety/gf256.nova` | GF(2^8) with the AES polynomial 0x11B. Multiply is 8 fixed rounds of shift-and-xor with masks; inverse is a^254 by a fixed chain. No tables, no branches on values. |
| `src/safety/shamir.nova` | Byte-wise t-of-n Shamir sharing (n ≤ 255, x = 1..n). A share is [x, buf, len]. `shamir_split` draws coefficients from an `rng.nova` context and wipes its copy afterwards. `shamir_combine` interpolates at 0 and refuses an empty set, an x outside 1..255, a repeated x, or a share whose length is not the expected one. It cannot tell when it has fewer than t shares: the caller enforces the threshold. |
| `src/safety/saprg.nova` | The mask generator: ChaCha20 keyed by a 32-byte seed, zero nonce, counter from 0; word i is little-endian keystream word i. Includes mod-2^32 vector add and subtract. |
| `src/learning/sa_crypto.nova` | X25519 key pairs from an `rng.nova` context. `sac_os_rng` returns an OS-entropy context or 0, with no fallback; the deterministic test context is for tests only. KA = HKDF-SHA256 over the X25519 output, refusing an all-zero result. Pairwise mask seeds are symmetric; share-encryption keys are per direction. Shares are sealed with ChaCha20-Poly1305 and sent as ciphertext‖tag. |
| `ed25519_pk_from_seed` in `src/safety/ed25519.nova` | Public key from a 32-byte seed, for checking identity keys against a pinned roster (A2.1). |

**Domain separation.**
- The HKDF info is `crossengin/v4-sa/v1` ‖ u8(len purpose) ‖ purpose ‖
  u64be(round) ‖ u32be(id_a) ‖ u32be(id_b).
- The share AAD is `crossengin/v4-sa/v1/share` ‖ u64be(round) ‖
  u32be(sender) ‖ u32be(receiver).

**Nonce rule.** Share encryption uses a zero nonce. That is safe only
because each directional key, fresh per round, encrypts exactly one
message. The A2.2 state machine must keep that true.

**Constant time is best effort.**
- In `gf256`, `shamir`, `saprg` and the wrappers, secret bytes pass only
  through branch-free `int_*` builtins. NOVA itself gives no constant-time
  guarantee.
- `ed25519_pk_from_seed` is SHA-512, clamping and the Ed25519 scalar
  multiply. Since A2.3a that is a swap-based ladder on field25519 with no
  branch on key bits, and no bn256 step is involved; the bn256 mod-L
  caveat applies to signing only (see the R14F appendix). As everywhere,
  NOVA gives no guarantee about the machine code.
- Wiping is limited to the copies these modules make. The RNG pool, the
  ChaCha20 state and the HKDF intermediates are not wiped.

**Tests.**
- Unit tests: `test_gf256`, `test_shamir`, `test_saprg`, `test_sa_crypto`.
- They check RFC 7748, 8032 and 8439 and FIPS-197 values, plus vectors from an
  independent Python reference.
- `tests/benchmark/bench_sa_primitives.nova` reports timings. Measured here:

| Operation | Time |
|---|---|
| X25519 key pair | about 3 ms |
| KA | about 4 ms |
| Seal or open of a share | about 0.05 ms |
| Shamir split, 32 bytes, t = 67, n = 100 | about 23 ms |
| 10,000 mask words | about 8 ms |
| Ed25519 public key from a seed | about 4 ms (about 0.5 s before A2.3a) |

#### SecAgg v4 roster and identity keys (A2.1)

In v3n-sa the coordinator learns the peer set from the souls and relays
their nonces (and, until A2.5 removed the DH modes, their DH public keys). A coordinator can therefore add a soul, or stand in for one.
v4 replaces that trust-on-first-use with a roster that the operator pins.
Every party loads the same roster: each soul and the coordinator. A2.1
adds the roster loader and the key tooling. A2.2 onward will sign round
messages with these keys.

**Making keys.** `scripts/secagg_keygen.sh <basepath> <id> <name>` writes:
- `<basepath>.priv`: the raw 32-byte Ed25519 seed, mode 0600. This is
  `CE_SECAGG_ID_KEY`.
- `<basepath>.pub`: the raw public key, mode 0644.

It prints the soul's roster line and the SHA-256 of the public key. It
runs with `umask 077`. It refuses to overwrite an existing file or to
follow a symlink at either path, and it checks the DER layout that openssl
produced.

The roster file rules and the identity key are under "Operator setup"
above.

**Tests.**
- `tests/unit/test_sa_roster.nova`: 147 checks, including N = 255 and 256, all eight small-order keys,
  and file mode, owner, symlink and length refusals.
- `tests/integration/scenario_sroster.sh`, run in CI. It covers the keygen
  script, the roster checker, the fingerprint against Python, and
  agreement with openssl.

#### SecAgg v4 wire format and soul state machine (A2.2a)

A2.2a adds two modules:
- `src/learning/sa4_wire.nova`: the `SA4_*` line protocol and the exact
  byte strings that get signed.
- `src/learning/sa4_soul.nova`: one soul's side of a round, as a
  transport-free state machine. The caller feeds it lines with
  `sa4s_handle` and sends whatever it returns.

The coordinator logic is A2.2b; the chat and fed-coordinator integration
is A2.3c (see "SecAgg v4 over the network").

Since A2.4b (protocol v4-sa2) both Shamir splits happen in R0, the signed
ADV also commits to every share (B_u and a Merkle root M_u), each share
message carries its receiver's authentication path, R2 checks it against
the commitment, and every reveal carries a proof. The table below is the
A2.2a round; the v4-sa2 changes are in "SecAgg v4-sa2: verifiable shares
(A2.4b)".

**The round, as seen by soul u** (Bonawitz et al. 2017, actively secure
variant; all sums mod 2^32):

| Round | Soul u receives | Soul u does, then sends |
|---|---|---|
| R0 | `SA4_ROUND` | Makes fresh X25519 pairs c_u and s_u and a self-mask seed b_u. Sends the signed `SA4_ADV`. |
| R1 | Every `SA4_ADV`, then `SA4_SET 1` (U1) | Checks the batch and verifies every other ADV signature against the roster. Splits b_u and s_u^SK t-of-N, with each soul's roster x as its Shamir x. Seals one share message per peer. |
| R2 | The shares addressed to u, then `SA4_SET 2` (U2) | Opens and checks each share. Sends the masked vector in 100-word `SA4_Y` chunks, then wipes b_u, s_u^SK and c_u^SK. The vector is y_u = x_u + PRG(b_u) + Σ_{v∈U2, v>u} PRG(s_uv) − Σ_{v∈U2, v<u} PRG(s_uv). |
| R3 | `SA4_SET 3` (U3) | Signs T3. |
| R4 | The `SA4_SIG3` lines, then `SA4_SET 4` | Verifies the signatures in ascending x until it has t valid ones over its own T3. For every v in U2, reveals v's b-share if v is in the U3 it signed, otherwise v's s-share. Never both. |

**What is signed.** Every signed message carries a prefix of
`crossengin/v4-sa/v1/sig` (`crossengin/v4-sa/v2/sig` since A2.4b), the
message tag, the roster fingerprint and the round.
- **ADV** also covers the soul id, the vector length, the hash of the
  public vector layout and both public keys.
- **T3** covers:
  - H1, a hash over the U1 bitmap and every advertised key pair;
  - the U2 bitmap;
  - the U3 bitmap.

  So a coordinator that shows different souls different sets cannot
  collect t valid signatures.

**Share messages.** Each sender sends each peer one share message,
sealed under the directional per-round key from A2.0. It carries:
- both ids and the round;
- the receiver's x;
- the receiver's s-share and b-share.

**Refusal.** Any failed check ends the round for that soul. The state
becomes ABORTED, the soul wipes every round secret, sends one `SA4_ABORT`
line with a code, and answers nothing more.

Checks run cheapest first: format, round, fingerprint, membership, counts,
duplicates and keys, then signatures. The soul refuses all of these:
- **R0 (`SA4_ROUND`):** a wrong fingerprint, a round not after the last
  one, or a wrong vector length or layout.
- **ADV batch:**
  - |U1| < t;
  - a batch that does not match U1;
  - unknown or duplicate souls;
  - its own ADV coming back altered;
  - c = s for a peer, any two equal keys, or a low-order key;
  - a bad ADV signature.
- **Share batch:**
  - |U2| < t, or U2 not a subset of U1;
  - a missing, duplicate or misaddressed share;
  - a share that does not open, or whose fields do not match.
- **R3 (`SA4_SET 3`):** |U3| < t, or U3 not a subset of U2.
- **SIG3 batch:**
  - |U4| < t;
  - a missing or duplicate signature;
  - its own signature coming back altered;
  - an invalid signature among those checked, including one over a
    different transcript. The soul checks in ascending x and stops at t
    valid ones (its own counts); later signatures are not checked, because
    t valid signatures over one T3 are what the protocol needs.
- **Any batch:** lines for another round, or a line that does not fit the
  current state.

**The caller's duties.**
- Pass an RNG context. Without OS entropy, do not run a round.
- Persist `sa4s_done_round` and pass it back next time, so an old round id
  cannot be replayed. The chat does this since A2.3c (a last-round file
  per roster and id, saved before the round is handled).
- Keep every word's sum over all souls below 2^32.

**Tests.**

| Test | Checks | What it covers |
|---|---|---|
| `test_sa4_wire` | 153 | Parsing, formatting, chunking and bitmaps. Transcript digests are checked against Python (v4-sa2: 8-token ADV, ciphertext and proof length bounds). |
| `test_sa4_soul` | 15 | An honest round at N = 3. |
| `test_sa4_soul_dropout` | 8 | A dropout after shares at N = 5. |
| `test_sa4_soul_dropout2` | 3 | A dropout after ADV at N = 5. |
| `test_sa4_soul_u4` | 11 | A soul in U3 that sends no signature (U4 smaller than U3): its b-share is revealed. A SIG3 verifies over a T3 recomputed from the public lines. |
| `test_sa4_soul_refuse` | 251 | The refusals reachable at N = 3, with the abort code (v4-sa2: own ADV with B or M altered, a peer's B or M altered in transit). |
| `test_sa4_soul_refuse5` | 138 | The subset, membership, share-field, batch-cap and equivocation refusals that need N > t, with code and reason; secret bytes zeroed (v4-sa2: `bad_commit` for an altered s-share, b-share, path node or another receiver's share and path; two ADVs differing only in B). |

The round tests use an in-memory coordinator (`tests/sa4_harness.nova`).
It rebuilds the aggregate from the reveals and compares it with the sum of
the inputs. In a mutation check, each of 15 weakened checks made at least
one of these tests fail. The weakenings covered the subset and membership
checks, the share-field check, the T3 and H1 contents, the reveal policy,
the batch caps, the R2 wipe and two wire rules. A mask-sign mutant is
caught only by the dropout tests: with nobody dropping, the masks cancel
under either convention.

**Cost.**
- Each soul makes 2 signatures per round.
- Each soul makes (|U1| − 1) + (t − 1) signature checks per round.
- NOVA's allocator never frees, so heap per operation matters as much as
  time. Since A2.3a an Ed25519 signature takes about 4 ms and 45 KB, and a
  check about 8 ms and 30 KB (`test_ed25519_equiv` bounds both at 512 KB).
  One soul's round at N = 255 (t = 171) then needs 424 checks: about
  3.5 s and about 13 MB of Ed25519 work.
- Before A2.3a the figures were about 0.5 s and 23 MB per signature and
  0.9 s and 46 MB per check: about 0.75 GB at N = 10 and about 19 GB at
  N = 255.

#### SecAgg v4 coordinator (A2.2b)

`src/learning/sa4_coord.nova` implements the coordinator's side of a round.
- **Transport-free:** the caller passes each line it receives together
  with the roster id of the connection it came from. It closes each phase
  (normally on a deadline) and sends the `[to, line]` messages it gets
  back.
- **Rounds:** the caller chooses the round id and must keep it
  increasing. The fed coordinator persists it since A2.3c (one counter per
  roster fingerprint, saved before SA4_ROUND is sent).

**Phases.**

| Phase | Collects | On close |
|---|---|---|
| 0 | ADV | Builds U1 and sends every U1 soul all the ADVs plus `SET 1`. |
| 1 | Shares + `END` | Builds U2 and routes each share to its receiver, plus `SET 2`. |
| 2 | y chunks + `END` | Builds U3 and sends `SET 3`. |
| 3 | SIG3 | Builds U4 and sends every U4 soul all the SIG3s plus `SET 4`. |
| 4 | Reveals + `END` | Builds the set of revealers. |

A set below t cancels the round. In that case nothing is unmasked, and
`sa4c_unmask` and `sa4c_close` refuse.

**Leaving souls out.** If a soul breaks a rule the coordinator can check,
the coordinator leaves it out of every later set and records the reason
(`sa4c_why`). The round continues for the others. The rules:
- every line parses;
- the line speaks only for the soul's own id;
- the line fits the current phase.

It also checks, by phase:
- **ADV:** a bad signature, c = s, or a low-order key.
- **Shares:** exactly one share per receiver in U1, with an END count that
  matches.
- **y:** each chunk must match this round's L in count, index and length,
  so what one soul can make the coordinator store is bounded by L. The
  chunks must assemble to exactly L words.
- **SIG3:** it must verify over the T3 the coordinator computes itself.
- **Reveals:** exactly one per soul in U2, of the right kind (b for U3, s
  for U2∖U3).

The coordinator also leaves out both souls of any pair that advertised the
same key. Without these exclusions, one bad ADV would make every honest
soul refuse the round.

**Share contents.** Only a share's receiver can open it.
- Up to A2.4b, a receiver of a share that did not open, held the wrong
  fields or (A2.4b) missed the sender's signed commitment refused the
  round, and the coordinator left the receiver out, not the sender, with a
  "possibly a victim" record.
- Since protocol v4-sa3 (A2.4c) such a receiver no longer aborts. It sends
  a signed `SA4_COMPLAINT`, the accused sender reveals the one-time key of
  that one share, and the coordinator judges: the sender is removed (code
  1, with evidence a third party can check; or 3 / 4 unproven) and the
  receiver stays in the round. `test_sa4_coord5` now expects the sender
  blamed with code 1 and the round completed. See "SecAgg v4-sa3:
  complaint round (A2.4c)".
- `sa4c_aborted` still marks souls that sent `SA4_ABORT` (structural,
  coordinator or transport faults, or refusals); their reason still says
  "possibly a victim". An abort is not evidence of misbehaviour and must
  not be used to penalise a soul.

**Unmasking** (`sa4c_unmask`, at most once):
- Start from the sum of y over U3.
- Subtract PRG(b_u) for each u in U3.
- Undo each dropped soul's pairwise masks.

b_u and s_d^SK are rebuilt from t reveals, taking revealers in ascending x.
Rebuilt secrets are wiped after use.

**Before A2.4b (protocol v4-sa)** the rebuild was not robust: b_u had no
public commitment, so a soul that sent a wrong b-share in R4 produced a
silently wrong sum, and a wrong s-share (caught by the s_pk check) made the
coordinator refuse the whole round. **Since A2.4b (v4-sa2)** each rebuilt
b_u is checked against the dealer's signed B_u and each s_d^SK against
s_pk_d; on a mismatch the coordinator verifies the revealers' proofs,
excludes the ones that do not match the dealer's commitment, and still
unmasks the correct sum while t good shares remain. See "SecAgg v4-sa2:
verifiable shares (A2.4b)".

**False-dropout attack** (`test_sa4_attack`). A malicious coordinator tells
four of five souls that soul E dropped, although E sent its y, and shows E
a different U3.
- The four souls reveal E's s-share. The coordinator can therefore rebuild
  E's s key.
- No b-share about E is revealed. Only souls that signed a U3 containing E
  would reveal one.
- E refuses to reveal anything, because the other signatures are over a
  different T3.
- Stripping the pairwise masks from y_E therefore leaves x_E + PRG(b_E),
  which matches x_E in no word.
- As a control, the same reveals give the exact aggregate over the other
  four souls.

**Tests.**

| Test | Checks | Covers |
|---|---|---|
| `test_sa4_coord_n3` | 7 | Honest N = 3 round; a second unmask and late lines are refused. |
| `test_sa4_coord` | 15 | Dropout with exactly t reveals; an altered s-share with \|R\| = t: the liar is excluded (v4-sa2) and the round is refused, fewer than t good shares remain (with \|R\| > t it is a correct sum: `test_sa4_coord6`); a cancel at \|U2\| < t. |
| `test_sa4_coord2` | 7 | A soul stops after ADV; a soul in U3 sends no SIG3. |
| `test_sa4_coord3` | 8 | A bad ADV signature leaves a soul out of U1; a bad SIG3 leaves a soul out of U4. |
| `test_sa4_coord4` | 4 | A wrong reveal kind: that soul's reveals are ignored. |
| `test_sa4_coord5` | 11 | One corrupted share: its receiver is left out as an abort and the round completes. Every share corrupted: the round is cancelled. |
| `test_sa4_coord_refuse` | 85 | Recv rules in the ADV, share, SIG3 and reveal phases, each with its reason (v4-sa2: share ciphertext and reveal proof lengths against D(N)). |
| `test_sa4_coord_refuse2` | 39 | With a soul outside U2: lines from outside the current set, a reveal about a soul outside U2, END rules in every phase, y-chunk bounds, and cancels at U3, U4 and the revealers. |
| `test_sa4_attack` | 14 | The false-dropout attack. |

In a mutation check, each of 10 weakened coordinator checks made at least
one of these tests fail. The checks were:
- ADV and SIG3 verification;
- the duplicate-key and low-order rules;
- the reveal-kind rule;
- the s_pk check (since A2.4b part of the robust rebuild);
- the single unmask;
- the correction sign;
- the t check on U2;
- share routing.

#### SecAgg v4 independent reference soul (A2.3b)

`scripts/sa4_ref.py` is a second implementation of the v4 soul. It is
written in Python with only the standard library, and uses its own
primitives:
- Ed25519 (RFC 8032, strict decode, cofactorless verify, the same `pk_check`);
- X25519 (RFC 7748);
- HKDF-SHA256 (RFC 5869);
- ChaCha20-Poly1305 (RFC 8439);
- the ChaCha20 PRG;
- GF(256) Shamir;
- the test RNG stream.

It parses and formats every `SA4_*` line, builds the same transcripts and
runs the same soul state machine, including the abort codes. Its purpose is
to cross-check the NOVA code. It is not a production soul: Python cannot
wipe secret bytes, and its PRG is slow for long vectors.

**How it is checked.**
- `python3 -I scripts/sa4_ref.py --selftest` runs RFC 7748, 8032, 8439 and
  5869 vectors, FIPS-197 GF(256) values and the repo's `test_sa_crypto` KATs.
- `tests/tools/sa4_dump.nova` prints the full transcript of five
  deterministic harness rounds (same roster, seeds and test RNG as
  `tests/sa4_harness.nova`). `sa4_ref.py --harness X` replays each round
  in Python and compares line by line:

  | Scenario | Setup | Lines |
  |---|---|---|
  | A | N = 3, honest (roster fingerprint too) | 36 |
  | B | N = 5, one soul in U2 but not U3 | 73 |
  | C | N = 4, one soul drops after its ADV | 44 |
  | D | N = 5, one soul in U3 but not U4 | 74 |
  | E | 15 refusals (abort line and code; v4-sa2: own ADV with B or M altered, a peer ADV with M altered, a v1 6-token ADV) | 15 |

  Every ADV, SHARE, Y, SIG3 and REVEAL line carries a signature, a
  ciphertext, masked words or a share. Matching lines therefore pin the KDF
  info strings, the AEAD framing, the Shamir share layout, the PRG, the
  mask signs, the signed transcripts, the share commitments (B_u, Merkle
  roots, authentication paths, reveal proofs; v4-sa2) and the reveal policy
  on both sides. Scenario E compares abort lines.
- A differential run checks that the two souls refuse the same things.
  `tests/tools/sa4_cases.py gen` builds 793 cases from honest rounds,
  perturbed in every phase:
  - every abort code;
  - forged shares (sealed with the sender's real key) and signatures;
  - v4-sa2: shares or paths that do not match the dealer's commitment
    (`bad_commit`; every share and path byte class, another x's share and
    path, s and b swapped), B or M altered or re-signed in an ADV, wrong
    share ciphertext lengths;
  - low-order and out-of-range keys;
  - `set_input` validation;
  - seeded random mutations, moves, duplications and deletions of every
    line of four rounds.

  `tests/tools/sa4_script.nova` runs them through the NOVA soul and
  `sa4_cases.py run` through the Python soul. At every step the two must
  agree on ok, state, round and output lines. Only the human-readable
  reason text may differ.
- The self-test also pins strict Ed25519 decoding (a non-canonical key that
  is not small order; signatures that verify only if "-0" or a y >= p were
  read as the identity), RFC 7748 vectors with bit 255 of u set, and the
  file checks (roster and seed modes, symlink, FIFO, seed length).
- `tests/integration/scenario_sa4_pyref.sh` (in CI) runs the self-test, all
  five comparisons, the differential run (including `sa4_cases.py check`,
  which asserts the outcome of 62 named v4-sa2 cases), and a negative
  control: one changed hex digit in a masked word must be reported. It
  needs no sockets.

The live mixed round, in which a Python soul talks to the NOVA coordinator
over the network next to chat souls, is in `scenario_u4_secagg.sh` (see
"SecAgg v4 over the network" below).

#### SecAgg v4 over the network (A2.3c)

`CE_SECAGG_ENABLED=1` runs one v4 round between the fed coordinator
(`examples/crossengin_fed_coordinator.nova`) and chat souls (`/fed_join`).
At A2.3c this needed `CE_SECAGG_MODE=v4` (unset or `v3n-sa` kept the
v3n-sa path); since A2.5 v4 is the default and v3n-sa needs
`CE_SECAGG_LEGACY=1` (see "Configuration (A2.5)" above). Any other mode is
refused on both sides, and so is `CE_SECAGG_MODE` without
`CE_SECAGG_ENABLED=1` (it would otherwise fall back to plain v1, which
sends each soul's stats in the clear). The shared glue is
`src/learning/sa4_fed.nova`.

**Setup.**
1. Each soul's operator runs `scripts/secagg_keygen.sh <base> <id> <name>`.
   The private seed stays on the soul's machine; the printed roster line
   is shared.
2. Everyone installs the same roster file (`CE_SECAGG_ROSTER`) and compares
   its fingerprint out of band. Each soul also sets `CE_SECAGG_ID_KEY` to its
   seed.
3. Everyone sets the same tag set, `CE_SECAGG_V4_TAGS=tag1,tag2,...`.

**The tag set is pinned by each operator, not announced by the
coordinator.**
- Each tag gives three words: promotion rate, atrophy rate (milli) and
  present (1 when the soul has samples for it).
- The layout hash is SHA-256 of `crossengin-fed-layout v1\n` plus one
  `<tag> promo atr present\n` line per sorted tag.
- `SA4_ROUND` and every signed ADV carry L and this hash. A soul with
  another tag set therefore refuses the round (`bad_len` / `bad_layout`)
  instead of mixing vectors.
- If the coordinator chose the tags, it could ask for a tag only one soul
  has and read that soul's value from the sum.

**Flow.**
- **Join.** `SECAGG_HELLO ce-fed v4-sa3`, answered exactly by
  `OK ce-fed v4-sa3 protocol accepted`, then `FED_JOIN <roster id> 1000`
  (the hello was `v4-sa` before A2.4b and `v4-sa2` before A2.4c).
  - v3n-sa and v4 refuse each other's hello. A v4-sa3 soul or coordinator
    also refuses the v4-sa (v1) and v4-sa2 hellos: no fallback, so the
    versions part at the hello instead of at a mid-round `bad_sig`.
    `CE_SECAGG_MODE` unset, `v4` or `v4-sa` selects the v4 path (the
    default since A2.5), which speaks v4-sa3.
  - Unknown ids and duplicate connections are rejected.
  - The coordinator waits for `CE_FED_SOULS` souls (default: the roster
    size; at least t) for up to `CE_SECAGG_V4_JOIN_MS` (default 60 s).
    Each connection gets at most 3 s to send its hello and join.
- **Round id.**
  - The coordinator keeps a counter per roster fingerprint in its run dir
    (`crossengin_fed_sa4_round_<fp16>`, 0600, flock) and saves the new id
    before it sends `SA4_ROUND`.
  - Each soul keeps the last round it took part in
    (`crossengin_sa4_last_round_<fp16>_<id>`: header, fingerprint, id, round;
    0600, owner-only, flock) and saves a new id before it handles the
    round. A crash can therefore never let it reuse a round id.
  - A coordinator that restarts at round 1 is refused (`stale_round`).
  - A damaged file is refused, never treated as missing.
  - Deleting a soul's run dir re-arms old round ids for that soul. The
    files are only as durable as the run dir: with `CE_RUN_DIR` unset the
    default is `$XDG_RUNTIME_DIR/crossengin`, usually a tmpfs cleared at
    logout and reboot, so both sides print a warning in that case; set
    `CE_RUN_DIR` to persistent storage. (Every round uses fresh keys and
    seeds, so a reused round id does not repeat any mask; the guard is
    defence in depth.)
- **Phases.**
  - Since v4-sa3 the phases follow the coordinator state
    (`sa4c_phase_order`: ADV, shares, check, open only when a complaint was
    forwarded, Y, SIG3, reveals). The coordinator reads the lines of the
    souls the state expects (`sa4c_expect`; in the open phase only the
    accused) up to their terminator: one ADV or SIG3 line, or up to
    `SA4_END` or `SA4_ABORT` with at most N + 2 (shares), N + 1 (check,
    open, reveals) or ⌈L/100⌉ + 1 (Y) lines. All reads share one
    deadline, `CE_SECAGG_V4_PHASE_MS` (default 30 s).
  - The receive timeout is re-armed before every byte, so a soul that
    trickles bytes cannot stretch the phase.
  - A soul read after the deadline still gets a 250 ms grace window for
    lines it has already sent.
  - A soul that times out, closes, sends a line over 1000 bytes, a NUL byte
    or too many lines is disconnected.
  - All lines go to `sa4c_recv` only after collection, so signature checks
    never use up the read deadline.
  - Then the coordinator closes the phase, routes the messages, and
    disconnects souls outside the next set.
- **Result.**
  - After the reveals, the coordinator unmasks the sum over U3 and sends
    `FED_AGGREGATE_SUM <r> <tag> <sum promo> <sum atr> <present>` for each
    tag, then `BYE`.
  - A tag is published only when `present` is at least
    max(2, `CE_SECAGG_V4_MIN_PRESENT`, default t).
  - The chat accepts a result only for its round, for a pinned tag, once
    per tag, and with 1 ≤ n ≤ |U3| (the U3 it signed). It applies it like
    a v3n-sa sum (the source-tier nudge). After the round it reads at
    most one line per tag plus `BYE`.
  - The whole `/fed_join` (dial, join wait, round, results) is bounded by
    `CE_SECAGG_V4_SOUL_MS` (default 360 s since v4-sa3, which added two
    collecting phases; 300 s before), read with the same per-byte
    deadline, so a coordinator cannot hold the chat. SIGPIPE is ignored,
    so a coordinator that disconnects cannot kill the chat process.
  - One round per coordinator process.

The collusion bound and what this does and does not protect are under
"Threat model" and "What is and is not covered" above.

**Hardening after the malicious-coordinator mapping (A2.4a).**
- **No round-id burn.** A soul saves a round id only for a round it would
  accept (`sa4s_round_ok`: input set, fingerprint, r after the last round,
  L, layout). Before, one `SA4_ROUND` with a wrong fingerprint and
  r = 2^62 − 1 made the soul refuse every later round of that roster.
  A coordinator with the right fingerprint can still advance the soul's
  last round to any value (a denial of service it can cause anyway by
  not running rounds).
- **Strict results.** The soul parses `FED_AGGREGATE_SUM` itself
  (`sa4f_parse_result`): canonical decimals, the sums and n as u32. The
  shared v3n-sa parser accepted `-5000` and wrapped long numbers.
- **Transport failures wipe secrets.** When the connection fails before
  the round is done (closed, timeout, a line over 1000 bytes, a NUL
  byte), the chat calls `sa4s_abort` (round secrets wiped, `SA4_ABORT
  ... transport` sent if possible) and says which of these it was. Every
  refusal message names the abort code it sent.
- **Python reference soul.** The same round check before saving its
  state, the same result checks, a clean refusal on transport errors,
  an overall `--deadline` (default 300 s) and at most one line per tag
  after the round.

**Tests.**
- `tests/unit/test_sa4_soul_api.nova` (24 checks): `sa4s_round_ok` codes
  and `sa4s_abort` (mid-round, idle, repeated, and after DONE).
- `tests/unit/test_sa4_fed.nova` (105 checks at A2.3c; 148 since A2.5,
  which adds the protocol selection): tag parsing, the layout text
  and hash (checked against Python hashlib), input words and sums, the
  `FED_JOIN` parser, the strict result parser and the soul's result
  checks, and the last-round file (missing, durable save, exact content,
  0600, the refusals).
- `tests/integration/scenario_u4_secagg.sh` (in CI):
  - a mixed round: two chat souls and one Python soul, all printing the same
    sums, which equal the inputs each soul printed locally; the Python soul's
    plain input words never appear on the wire;
  - replay refused after a coordinator restart;
  - a dropout after the shares (s-shares revealed);
  - a silent soul and a byte-trickling soul, each read first: cut off at
    the deadline and not before it, while the souls read after them still
    complete;
  - every other fault mode (stop after ADV / Y / SIG3, bad ADV signature,
    bad SIG3) with its expected sets and sums;
  - a tag only two souls have (withheld);
  - write-ahead: a chat soul records the round id even when the round is
    cancelled;
  - a corrupted share (receiver aborts, recorded as a possible victim);
  - a swapped reveal kind;
  - v4-sa2 verifiable shares: a bad b reveal at N = 4 (sums equal the
    inputs, excluded revealer logged), a bad s reveal with a dropout at
    N = 7 (sums correct), a share that does not match its commitment
    (receiver aborts `bad_commit`, possible victim), an inconsistent dealer
    (round refused, that dealer blamed);
  - a different tag set;
  - an unknown id, a duplicate id, too few souls;
  - configuration refusals, v3n-sa / v4 hello cross-refusal, and the v4-sa
    (v1) hello refused by a v4-sa2 coordinator and a v1 OK refused by v4-sa2
    souls (chat and Python).
- `scripts/sa4_ref.py --connect` is the Python soul used there. Its
  `--fault` options drive the failure cases.
- `tests/integration/scenario_u4_evil.sh` (in CI, about 70 s):
  `scripts/secagg_evil_coord.py` plays a malicious coordinator against
  real chat and Python souls, one lie per stage:
  - round ids: replay, a burnt id, bad fingerprint / length / layout;
  - R1: own ADV altered, a forged or old ADV, another soul's ADV with its
    Merkle root altered (v4-sa2: `bad_sig`, the signature covers B and M),
    U1 too small or without the receiver, U1 equivocation (only H1 differs);
  - R2-R4: an altered share, U2 / U4 too small or not a subset, U2
    without the receiver, U3 split between groups, bad or altered SIG3s;
  - false dropout of a chat and of a Python victim (its y is used, its
    s-key is never revealed);
  - transport: lines out of phase, an early line, a long line, NUL, a
    hang and a byte trickle (with timing bounds);
  - forged results after an honest round (only the first valid line per
    tag is applied, then the soul closes past the cap);
  - collusion at N = 10, t = 7: C = 3 colluders learn nothing; C = 4 do
    (so the bound is tight).
  Its `--check` mode rebuilds what each soul was sent and sent from the
  log: abort codes, no line after an abort, every revealer had t valid
  SIG3s over its own T3 and followed the reveal rule, and no soul's input
  can be rebuilt. Negative controls on altered copies of a log (a line
  after an abort, missing or altered SIG3s, a REVEAL of the wrong kind,
  before SET 4, or twice) show the checker reports each one.

#### SecAgg v4-sa2: verifiable shares (A2.4b)

Protocol v4-sa2 makes every Shamir share in a v4 round verifiable. Before
it (v4-sa), a soul that revealed a wrong b-share in R4 gave a silently
wrong sum, and one that revealed a wrong s-share made the coordinator
refuse the whole round. Now every share is committed in the dealer's
signed ADV, every receiver checks its shares against that commitment in
R2, and the coordinator rebuilds b_u and s_u robustly.

**Commitments.** Dealer u makes them in R0, for roster fingerprint fp and
round r. H is SHA-256 and the domains are ASCII with no length prefix.
- B_u = H("crossengin/v4-sa/v2/bcommit" ‖ fp ‖ u64be r ‖ u32be u ‖ b_u).
- For every roster x = 1..N, the dealer's own x included:
  - hb_x = H("…/v2/bshare" ‖ fp ‖ r ‖ u ‖ u8 x ‖ b-share_x);
  - hs_x = H("…/v2/sshare" ‖ fp ‖ r ‖ u ‖ u8 x ‖ s-share_x);
  - leaf_x = H(0x00 ‖ hs_x ‖ hb_x), at index x − 1.
- The tree has depth D(N) = max(1, ⌈log2 N⌉). Padding leaves are 32 zero
  bytes. A node is H(0x01 ‖ left ‖ right). M_u is the root.
- An authentication path lists the siblings from the leaf level up.
- The fold sets h to H(0x01 ‖ path[k] ‖ h) when index bit k is 1, and to
  H(0x01 ‖ h ‖ path[k]) otherwise.

B_u reveals nothing useful about b_u: b_u is 256 fresh uniform bits each
round, hashed in a context-bound domain. No B_u-style commitment is needed
for s: s_pk already plays that role for s_u^SK.

**Wire changes.** Every line stays at or below 1000 bytes.

| Item | v4-sa | v4-sa2 |
|---|---|---|
| Hello | `SECAGG_HELLO ce-fed v4-sa` | `SECAGG_HELLO ce-fed v4-sa2`, reply `OK ce-fed v4-sa2 protocol accepted`. Each version refuses the other's hello; there is no fallback. |
| Signature domain | `crossengin/v4-sa/v1/sig` and `/advset` | `crossengin/v4-sa/v2/sig` and `/advset`. The sa_crypto KDF info and the share AAD stay `v1`. |
| ADV | 6 tokens | `SA4_ADV r id cpk spk bcm mroot sig`: 8 tokens, at most 427 bytes. The 235-byte transcript ends with B_u ‖ M_u, so the signature covers both. |
| H1 | c_pk ‖ s_pk per soul | c_pk ‖ s_pk ‖ B ‖ M per soul in U1. A dealer that signs two ADVs therefore cannot show different souls different roots. |
| Share plaintext | 82 bytes, version 1 | 82 + 32D bytes, version 2: … ‖ s-share ‖ b-share ‖ path[D]. The receiver's path is sealed with its share. |
| SHARE line | ciphertext of 98 bytes | ciphertext of 98 + 32k bytes. The parser accepts k = 1..8; the soul and the coordinator require k = D(N). |
| REVEAL | 6 tokens | 7 tokens, ending with a proof of (D + 1) × 32 bytes. The proof is the other share's hash ‖ the path; it never carries the other share. |

Line sizes at N = 3, 10 and 255 (D = 2, 4 and 8):
- SHARE, at most: 376, 504 and 760 bytes;
- REVEAL, at most: 312, 440 and 696 bytes.

**The soul.**
- **R0.** Draws c, s and b, then does both splits (b, then s). The RNG draw
  order is unchanged, so harness rounds A–D produce byte-identical Y lines
  to v4-sa. It hashes every share, builds the tree, and signs ADV v2.
- **R1.** Checks that its own ADV comes back with B and M unchanged
  (`bad_adv`), then seals each receiver's shares together with its path.
  The dealt shares and the tree are wiped after sealing, or on any
  refusal.
- **R2.** For each share, in batch order:
  1. the ciphertext length and the AEAD open, the plaintext length, the
     version and the fields; any failure is `bad_share`;
  2. hs, hb and the leaf at its own x, folded with the path against the
     dealer's signed M; a mismatch is the new abort code `bad_commit`.

  This R2 check is what makes an honest revealer unframeable. A share
  that passed it always verifies later.
- **R4.** Each reveal carries share ‖ proof: the hash of the other kind's
  held share, then the held path.

**The coordinator's robust rebuild.** The coordinator keeps B_u and M_u
from each verified ADV and checks the SHARE and proof lengths against D(N)
on receipt. A soul whose line has a wrong length is left out with a reason
(it is not an exclusion). Then, lazily, for each b_u (u in U3) and each
s_d^SK (d in U2∖U3):
1. **Candidates.** The revealers of that share, in ascending x, minus every
   revealer already excluded for any dealer (exclusion is global). With
   fewer than t candidates, the round is refused.
2. **Fast path.** Combine the first t candidates and check the result:
   H(bcommit … b) = B_u, or X25519_base(s) = s_pk_d. If it holds, use it.
   An honest round does no proof work.
3. **Proof check.** Otherwise, verify the candidates' proofs in ascending
   x until t verify. Each (revealer, dealer, kind) proof is verified at
   most once. A failing revealer is excluded: `sa4c_why` reads "reveal
   about soul u does not match its commitment", and it is not counted as
   an abort.
4. With fewer than t verified, the round is refused.
5. **Recombine.** Combine the t verified shares. If the check still fails,
   dealer u dealt shares that do not lie on one polynomial. That is
   provable from u's signed ADV plus t shares and their paths. The round
   is refused and u is blamed ("soul u dealt shares that do not match its
   commitment").

`sa4c_bad_revealers(c)` lists the excluded revealers. After a successful
unmask the fed coordinator logs `fed-coord: [SA4] excluded revealer(s):
<id>,<id>` and still publishes.

What it gives and does not give is under "What is and is not covered"
above.

**Costs.** These are the design report's measurements: a SHA-256 of about
100 bytes in NOVA takes about 46 µs and about 2.6 KB of heap.
- **Dealer, per soul at N = 255:** about 1020 hashes, about 47 ms and
  2.7 MB.
- **Receiver, per soul at N = 255:** 254 × 11 hashes, about 130 ms and
  7.3 MB.
- For comparison, the Ed25519 work is about 3.5 s and 13 MB per soul.
- **Coordinator, honest path:** |U3| B hashes, about 12 ms.
- **Coordinator, one dispute:** up to |R| proofs of D + 2 hashes each
  (the share hash, the leaf, D nodes), about 120 ms at N = 255.
- **Coordinator, worst case:** with global exclusion each liar can force at
  most one disputed secret, so at N = 255 with |R| − t = 84 liars at most
  about 84 · (t + 1) ≈ 14.4k proofs: about 7 s and about 400 MB, estimated
  from the per-hash figure. Checking every proof of every secret eagerly
  would be about |U2| · |R| ≈ 65k proofs, so the rebuild is lazy.
- **Memory hygiene:** the hashes over secret bytes (hs, hb, B_u) use
  `sha256_oneshot_wipe`, which zeroes its padded block and message
  schedule, and the hash input is zeroed after use, so no raw copy of a
  share or of b_u is left on the never-freed heap
  (tests/unit/test_sa4_wipe_hash.nova scans the heap for it). This is best
  effort, as for the other primitives: ChaCha20 and HKDF state are not
  wiped. Hex encoding is linear (one allocation per string), so the longer
  v2 SHARE and REVEAL lines cost about 1 KB of heap each, not about 260 KB.
- **Bandwidth at N = 255:**
  - share phase: about 49 MB (from about 16 MB);
  - reveal phase: about 45 MB (from about 7 MB).

  At N = 10, both phases are about 45 KB.

**Tests.**
- `test_sa4_wire` (153 checks): v2 ADV, SHARE and REVEAL parsing and
  formatting, the length bounds, and the transcript, H1, T3, share
  plaintext and commitment digests, pinned from Python hashlib.
- `test_sa4_commit` (157 checks), new:
  - D(N) and tree KATs at N = 2, 3, 5 and 255;
  - every leaf position folds to the root, padding included;
  - a b proof used as an s proof fails, and so does leaf/node prefix
    confusion; the index bit matters;
  - the `scripts/sa4_ref.py --pins` vector: roots, full paths, reveal
    proofs, the ADV transcript, H1, T3 and the share plaintext.
- `test_sa4_soul_refuse` (251) and `test_sa4_soul_refuse5` (138):
  - `bad_commit` for an altered s-share, b-share or path node, or for
    another receiver's share and path;
  - own ADV with B or M altered (`bad_adv`);
  - a peer's B or M altered in transit (`bad_sig`);
  - two ADVs differing only in B (H1 differs, `bad_sig3`);
  - the dealt shares zeroed on a refusal.
- `test_sa4_wipe_hash` (25 checks), new: `sha256_oneshot_wipe` matches
  `sha256_oneshot` across padding boundaries; hs, hb and B_u leave no raw
  copy of their secret on the heap (with a positive control);
  `sa4w_hex` stays under 4 KB for a 354-byte ciphertext.
- `test_sa4_coord6` (47 checks), new:
  - a wrong b-share with |R| = t + 1: correct sum, liar listed;
  - a wrong s-share with a dropout at N = 7: correct sum;
  - |R| − t + 1 liars: refused;
  - two liars about two dealers: refused (global exclusion);
  - an inconsistent dealer: refused, that dealer blamed;
  - a clamped-bit s error: correct sum, no exclusion;
  - a proof of the wrong length: left out on receipt;
  - one liar about every dealer: excluded once;
  - lazy verification at N = 7: a liar after the t-th verified share is
    not looked at (only the liar inside the first t is excluded).
- Updated tests:
  - `test_sa4_coord` (15): an altered s-share at |R| = t is still refused,
    now as "fewer than t good shares", with the liar excluded;
  - `test_sa4_coord_refuse` (85) and `test_sa4_coord_refuse2` (39);
  - `test_sa4_fed` (105): the v4-sa2 hello; the v1 strings differ.
  - `test_sa4_attack` (14) passes unchanged, and harness rounds A–D are
    byte-identical to v4-sa.
- **Mutation check.** Each of 12 weakened checks made at least one test
  fail:
  - the R2 path check, the B_u check and the proof check;
  - the index bit in the fold;
  - B and M left out of H1;
  - the global exclusion;
  - the 0x00 and 0x01 prefixes;
  - the soul's own-ADV B and M checks;
  - the coordinator's proof and ciphertext length checks.
- `scenario_sa4_pyref.sh`:
  - NOVA and Python are byte-identical on rounds A–D;
  - 15 refusal cases, including own B/M, peer M and a v1 ADV;
  - a 793-case differential, including 15 `bad_commit` refusals;
  - `sa4_cases.py check`, 62 named outcomes.
- `scenario_u4_secagg.sh`, with new `sa4_ref.py --fault` modes:
  - `bad-b-reveal` at N = 4;
  - two `bad-b-reveal` souls at N = 4: refused, and the coordinator still
    logs both excluded revealers;
  - `bad-s-reveal` with a dropout at N = 7;
  - `bad-commit-share`;
  - `inconsistent-deal`;
  - the v1 and v2 hello cross-refusal.
- `scenario_u4_evil.sh`: `alter-m`, another soul's M altered by the
  coordinator, gives `bad_sig` at every soul.

#### SecAgg v4-sa3: complaint round (A2.4c)

Protocol v4-sa3 gives verifiable blame for bad shares. Up to v4-sa2 the
receiver of a share that did not open, held the wrong fields or missed the
dealer's commitment refused the round and was left out as "possibly a
victim"; the dealer was not blamed. Now that receiver sends a signed
complaint and stays in the round; the accused dealer reveals the one-time
key of that one share, and the coordinator decides who is removed. For a
bad share (code 1) and a false complaint (code 2) it writes an evidence
file that anyone with the roster can check. This section summarises the
A2.4c design spec; the byte-exact vectors are pinned in
`scripts/sa4_ref.py --selftest` and the NOVA unit tests.

**Design.**
- **One-time share keys.** In R0 each soul draws a 32-byte `eseed` as the
  last rng draw (after the s-coefficients), so every v4-sa2 byte (keys,
  shares, SA4_Y, REVEAL) is unchanged for the same rng. For each receiver
  v the sender derives e_uv = HKDF(eseed, kdf_info("eph", r, u, v)) and
  seals the share (plaintext v2, same AAD) under
  `sac_enc_key(e_uv, c_v^PK)`. The SHARE line carries e_pk = X25519_base(e_uv).
  The receiver opens with `sac_enc_key(c_v^SK, e_pk)`. Revealing e_uv opens
  exactly one message, and the key is bound to (r, u, v).
- **Signed share root.** Each sender builds a share tree S_u over sleaf =
  H(0x00 ‖ `crossengin/v4-sa/v3/sleaf` ‖ fp ‖ r ‖ u ‖ x ‖ v ‖ e_pk ‖ ct) at
  each receiver's x (zero at its own x and outside U1; the v4-sa2 tree
  shape) and signs T_sh = SIGPFX("shares") ‖ u ‖ H1 ‖ S_u (138 bytes) in one
  `SA4_SHSIG` line. Binding (e_pk, ct) stops a receiver, who knows k_uv,
  from forging a ciphertext that frames the dealer; binding H1 stops an
  equivocated ADV from framing it (attack A1 of the design).
- **Signed complaint.** T_c = SIGPFX("complaint") ‖ v ‖ u ‖ H1 ‖ lh (145
  bytes), lh = sleaf of the line v received. Binding H1 stops an
  equivocated ADV from framing the complainer (attack A2).
- **One content check.** `sa4w_share_check` (open, length, version,
  fields, commitment against M_u) is used by the receiver (open key) and
  by the coordinator and judge (key from the revealed e and c_v^PK). Since
  e_pk = X25519_base(e), both get the same key, so the judge reaches the
  receiver's result exactly.
- **Privacy gate.** The accused reveals e_uv only when the complaint's lh
  equals its own leaf for that receiver (compared first) and v's signature
  over the accused's own H1 verifies. An honest dealer's genuine line
  passes an honest receiver's check, and a tampered line has another lh,
  so an honest dealer's key is revealed only to a corrupt receiver, which
  already holds that share. The coalition's share count of any honest
  secret stays at most n_C.
- `SIG_DOMAIN` is `crossengin/v4-sa/v3/sig`, so no v4-sa2 signature
  verifies; the ADVSET, commitment and share domains are unchanged.

**Wire** (every line at most 1000 bytes; at N = 255 the SHARE line is
825 bytes, every other new line at most 249).

| Line | Direction | Grammar |
|---|---|---|
| SHARE (changed) | soul → coordinator → soul | `SA4_SHARE r from to epk ct` (6 tokens; a 5-token v4-sa2 SHARE is refused) |
| SHSIG (new) | soul → coordinator | `SA4_SHSIG r from sig` |
| SET 5 (new k) | coordinator → soul | `SA4_SET r 5 bm(U2')`: starts the check |
| COMPLAINT (new) | soul → coordinator → accused | `SA4_COMPLAINT r from about lh sig` |
| ACCUSE (new) | coordinator → accused | `SA4_ACCUSE r bm(complainers)` |
| OPEN (new) | accused → coordinator | `SA4_OPEN r from about e` |
| END 4 / END 5 | soul → coordinator | complaints / openings sent |
| Hello | both | `SECAGG_HELLO ce-fed v4-sa3`, `OK ce-fed v4-sa3 protocol accepted`; the v4-sa2 hello is refused by both sides |

**Phases** (coordinator states in run order 0, 1, 8, 9, 2, 3, 4;
`sa4c_phase_order`):
1. ADV (unchanged; the coordinator also caches H1).
2. Shares: SHARE lines, SHSIG, END 1. Receipt is structural only (no
   crypto): wrong ct length, an e_pk that is not canonical or is one of the
   five low-order points, a missing, duplicate or misaddressed SHARE, or no
   SHSIG leaves the sender out of U2' (code 0).
3. Check (SET 5 with U2'): each soul checks every routed share (pass 1
   structural, refusing `bad_share`; pass 2 content) and sends one signed
   COMPLAINT per failing share, then END 4. A content failure never makes
   it refuse. Its c key is wiped after this phase.
4. Open (only when a complaint was forwarded): each accused gets its
   complaints and `SA4_ACCUSE`; it answers OPEN for each valid complaint,
   then END 5. Non-accused souls send nothing.
5. Verdicts, then the final `SA4_SET 2` (U2 = U2' without removed souls);
   Y, SIG3 and REVEAL as before (T3 binds the final U2). A soul refuses a
   final U2 that contains a soul it complained about.

An honest round costs one extra round trip (the check); a complaint adds
one more. Honest rounds run no extra signature, X25519 or hash at the
coordinator.

**Blame codes** (`sa4c_blamed`; why texts via `sa4c_why`).

| Code | Meaning | Removed | Proof |
|---|---|---|---|
| 0 | not blamed: dropout, structural leave-out, abort | – | – |
| 1 | sent a share that fails its receiver's check (open, fields, commit ...), shown with its revealed key | sender | yes (evidence) |
| 2 | false complaint: the share opens and matches | complainer | yes (evidence) |
| 3 | no opening matching its e_pk for a complaint the coordinator found valid: a silent accused, a lost END 5, or a complaint it could not verify (its H1 differs, e.g. ADV equivocation) | accused | no |
| 4 | its share signature does not verify over the lines the coordinator received | sender | no (sender or its uplink) |
| 5 | complaint names a share it was not routed, or does not verify | complainer | no (complainer or its downlink) |

The verdict loop judges pairs complainer first, checks lh and the
complaint signature before it looks at the opening, proves a false
complaint without the sender's root, and computes a root only for a
code-1/4 decision. Each judged pair removes one soul; judging stops once
|U2'| − t + 1 souls are gone (the round is lost). Codes 3–5 mean "out for
this round", like an abort; operators must not treat them as evidence.
Code 3 in particular does not mean the accused chose to stay silent: its
why text ("did not open its share to soul <v> with its one-time key (not
proven)", identical in NOVA and Python) is also what an honest accused
gets when it could not verify the complaint because its view of H1
differs from the coordinator's (ADV equivocation by the complainer, shown
to it by a network attacker or the coordinator: "not covered" item 5), or
when its OPEN arrived without END 5 (openings count only once END 5
arrived).

**Evidence and judge.**
- For codes 1 and 2 the coordinator holds an evidence text
  (`sa4c_evidence`): header `crossengin-sa4-evidence v1`, fp, round, code,
  sender, complainer, the U1 bitmap, one key line per U1 soul, the routed
  SHARE line, its path in S_u and the SHSIG (code 1; `-` for code 2), the
  COMPLAINT line and the revealed e. About 275 bytes per U1 soul plus about
  1.6 KB (2682 bytes for the 5-soul vector round F).
- The fed coordinator logs `blamed: <id>:<code>,...` and one
  `soul <id>: <why>` line per blamed soul after the round (cancelled or
  not), and writes evidence to
  `CE_SECAGG_EVIDENCE_DIR/sa4_evidence_r<r>_<id>.txt` (O_CREAT|O_EXCL, mode
  0644, never overwritten); unset, it logs that the evidence was not kept.
- `scripts/sa4_ref.py --judge FILE [--roster R]` checks a file against the
  roster alone: the exact lines and keys of the format (canonical hex and
  decimal, no CR, no trailing space, nothing after `open`; code 2 carries
  exactly `path -` and `shsig -`), the fingerprint, the key lines against
  the roster, H1, X25519_base(e) = e_pk, the content check, then the
  sender's root signature (code 1); for both codes the `complaint` line
  must be the canonical SA4_COMPLAINT of the complainer about the sender
  for that round, naming the recomputed leaf, with a complainer signature
  over H1 that verifies (for code 1 the coordinator checked the same line
  before judging, so it is authenticated too, not free text). It prints
  `verdict: sender <u>` / `verdict: complainer <v>` (exit 0) or
  `invalid: <why>` (exit 2). ADV signatures are not needed: H1 is bound by
  the signer whose guilt is shown.
- Evidence files are not unique. X25519 clamps its scalar, so bits 0–2 of
  byte 0 and bits 6–7 of byte 31 of the `open` key do not change
  X25519_base(e) or the sealing key: 32 encodings of one opening judge
  alike, and anyone relaying a file can change those bits. The judge cannot
  bind them without the sender's eseed. The verdict is unique; a file's
  bytes or hash are not an identifier of the case.
- Evidence holds one opened share: the corrupt sender's (code 1), or an
  honest dealer's share at the corrupt complainer's x, which the
  complainer already holds (code 2). Give it to roster members and
  auditors only.

What it does and does not cover is under "What is and is not covered"
above.

**Costs (estimates from the NOVA primitive figures, not measurements).**
- Sender R1 at N = 255: +254 X25519_base (about 0.76 s), +254 HKDF and
  sleaf (about 0.1 s), +255 node hashes, +1 signature: about +0.9 s per
  soul; about +40 ms at N = 10. The DH count is unchanged.
- Receiver: as v4-sa2 for good shares; +1 sleaf and +1 signature per
  complaint.
- Accused: per forwarded complaint a 32-byte compare, and one verify
  (about 8 ms) only on a match: at most 254 complaints, about 2 s.
- Coordinator: +0 crypto in an honest round; about 25 ms per judged pair;
  one root per code-1/4 sender, about 60–110 ms + 8 ms. Worst case at
  N = 255: 85 judged pairs, at most about 11 s; one bad sender about
  0.14 s. Complaint storage at most |U2'| (|U2'| − 1) raw lines of at most
  249 bytes (about 16 MB at N = 255).
- Traffic: SHARE +65 bytes (routed shares per soul at N = 255 about
  210 KB, from 193 KB); SHSIG 169 bytes and SET 5 94 bytes per soul.
- Time: seven collecting phases × `CE_SECAGG_V4_PHASE_MS` (30 s) plus the
  60 s join is 270 s, so the chat default `CE_SECAGG_V4_SOUL_MS` is now
  360 s (was 300 s).

**Tests.**
- Unit (NOVA; checks per test): `test_sa4_wire` (249), `test_sa_crypto`
  (80: `sac_eph_key` K1/K2/K9), `test_sa4_commit` (157), new
  `test_sa4_blame_kat` (145: the five low-order points, canonical
  encodings, share root K4), new `test_sa4_soul_check` (334: one complaint
  per content kind, structural refusals, OPEN gate against forged
  complaints, ACCUSE / final SET 2 refusals incl. a validly signed
  complaint from a soul in U1 \ U2', wipes), new
  `test_sa4_coord_blame` (176, N = 5 and 10: codes 1–5 with exact whys, a
  valid OPEN without END 5 → code 3 with no evidence, early stop,
  counters, evidence; rounds K / L with U1 ≠ U2' whose evidence must equal
  the F / G vectors), `test_sa4_coord5` (19: one bad share now gives the
  sender code 1 and the round completes), `test_sa4_attack` (80: forged
  complaints, privacy, A1 → 4 with the complaint re-signed and → 3 with
  only the ADV swapped by a network attacker, A2 → 5, A3 → liar code 2),
  `test_sa4_wipe_hash` (39: no raw copy of eseed or any e_uv), and the
  updated soul / coordinator refusal tests (`test_sa4_coord_refuse`, now
  206: the 8.4 receipt rules, the check close forwarding nothing from a
  complainer or about an accused left out before it, sa4c_keep /
  sa4c_expect in state 9 with left-out souls).
- Mutation checks: 28 weakened checks in NOVA and 28 in the Python
  reference (accused lh and signature checks, H1 in both transcripts,
  (e_pk, ct) in sleaf, the judge's X25519_base(e) = e_pk, the
  coordinator's lh and signature checks, the verdict order, early stop,
  epk_ok, U2 ∩ CMPL, U2 ⊆ U2', eseed as the last draw, the wipes, each
  low-order entry, ...) each made a test fail. An adversarial review then
  found mutants no test killed; tests were added for each and each now
  fails a test (NOVA: an OPEN counted without END 5, the check close
  forwarding complaints of a left-out complainer or about a left-out
  accused, sa4c_keep in state 9 returning all of U2', evidence built over
  U2' instead of U1, ACCUSE accepted from a soul in U1 \ U2'; Python: the
  same evidence and ACCUSE mutants, the oracle's "complaint about a soul
  outside U2'" receipt rule removed, its forwarding of complaints about a
  left-out soul, and the judge without the `-` checks of code 2, without
  the code-1 complaint line or its signature, without the "nothing after
  `open`" check, or without the round check of the share or complaint
  line).
- Coordinator parity, NOVA vs the Python oracle (`Coord` /
  `coord_verdicts` in `scripts/sa4_ref.py`): compared only on whole rounds,
  F–J, P, K and L in `scenario_sa4_pyref.sh` (every soul line, blame codes,
  why texts, evidence bytes, final U2, verdict counters). That covers the
  shares close (including a soul in U1 \ U2'), the check close's
  forwarding, verdicts 1–5 and the evidence builder. The individual
  receipt rules of the shares, check and open states are written text for
  text on both sides but are tested on each side separately, not
  differentially: NOVA in `test_sa4_coord_refuse` / `_refuse2`, the oracle
  only for the rules its `--selftest` exercises (a complaint about a soul
  outside U2', complaints of or about a soul left out in the check phase
  not forwarded). There is no line-by-line coordinator differential like
  `sa4_cases.py` for souls. The oracle's ADV-state receipt is not mirrored
  at all: it checks only "bad ADV" (wrong phase, id or a second ADV) and
  the ADV signature; NOVA's "expected SA4_ADV", "second ADV",
  c_pk = s_pk and low-order key checks have no oracle counterpart, so the
  oracle is not a reference for ADV receipt.
- `scenario_sa4_pyref.sh` (150 checks): NOVA and Python byte-identical on
  rounds A–D, 21 refusal cases (6 new), and the v4-sa3 rounds F, G, H, I,
  J and P with the coordinator (every soul line, blame codes, why texts,
  evidence hashes, sums), plus K and L (F / G with a soul in U1 \ U2':
  the evidence covers U1 and equals F's / G's); the NOVA evidence of F,
  G, K and L is judged by `sa4_ref.py --judge`, tampered copies are
  refused (claimed code, one-time key, `path` / `shsig` of code 2 not
  exactly `-`, a trailing space on or an unsigned code-1 complaint line,
  an appended line); a 1112-case soul differential (56 complaints, 82
  openings; `bad_commit` no longer emitted).
- `scenario_u4_secagg.sh` (`--fault`): bad-share-open, bad-share-fields
  and bad-commit-share give the sender code 1 with the receiver kept and
  the sum published (evidence file 0644, judged); false-complaint gives
  the complainer code 2 (judged); bad-share-open with no-open, and
  foreign-e, give code 3; bad-shsig with a bad share gives code 4, alone it
  is harmless; low-epk leaves the sender out at receipt; silent-check and
  stop-after-shares are removed at the check; v4-sa (v1) and v4-sa2 hellos
  refused both ways.
- `scenario_u4_evil.sh` (`secagg_evil_coord.py`): tamper-ct / tamper-epk /
  tamper-share (receivers complain, every complaint forwarded, no OPEN
  from an honest soul, the first complainer judged code 5), low-epk and
  drop-share (`bad_share`, no complaint), forged complaints of five kinds
  (no OPEN), accuse-empty, accuse-self, u2-with-accused, u2-not-sub-u2p,
  ADV equivocation by a colluder (honest victim code 4 / 5, no evidence),
  open-harvest (every OPEN at the colluder's x, colluder code 2, no leak).

## Part 2 -- Legacy: v3n-sa (behind `CE_SECAGG_LEGACY=1`)

**Status.** v3n-sa (A1) was the default SecAgg protocol until A2.5. It now
runs only with `CE_SECAGG_ENABLED=1`, `CE_SECAGG_MODE=v3n-sa` **and**
`CE_SECAGG_LEGACY=1` on the coordinator and on every soul; without the
flag both sides refuse it. Both sides print the LEGACY banner line. Use
it only where a roster cannot be set up yet.

**Why it is weaker than v4.**
- No signed roster: the coordinator learns the peer set from the souls
  and relays their nonces, so it can add a soul or stand in for one
  (v4 pins every soul's Ed25519 key, A2.1).
- Pair secrets are pre-shared tokens that operators distribute out of
  band; a leaked token exposes all of that pair's masks. v4 uses fresh
  X25519 keys every round, authenticated by signed ADVs.
- No verifiable shares and no blame: there are no shares at all.
- No safe dropout handling: by default a dropout aborts the round; the
  opt-in reconciliation (`CE_SECAGG_ALLOW_RECON=1`) lets a coordinator
  that falsely declares a live soul dropped learn its value from the
  survivors' replies. v4 tolerates dropouts in the protocol (double
  masking) and is safe against that attack (`test_sa4_attack`).
- Its privacy is the (N-1) threshold of pairwise masking (if N-1 souls
  collude with the coordinator, the holdout is exposed, see "Security
  model" below) and it holds only for an honest-but-curious coordinator
  (the false-dropout attack). v4 states an explicit collusion bound
  against a malicious coordinator (Part 1).

**Modules.** `src/learning/secure_aggregation.nova` (masking, nonces,
reconciliation, the SECAGG_* line formatters and parsers),
`src/learning/federated_aggregator.nova` (the soul's v3n-sa mode, the
replay guard and the reconciliation emitter `fed_agg_emit_recon_masked`),
the SECAGG_* parser branches in `src/io/transducers/kg_sync.nova`,
`examples/crossengin_fed_coordinator.nova` (handshake, nonce relay,
dropout detection, abort or reconciliation) and
`examples/crossengin_chat.nova` (`/fed_join`).

**The v3n-sa properties (A1).**
- **Token-free wire.** `SECAGG_PEER <peer_id>` carries the id only;
  `CE_FED_TOKEN_<peer>` stays local. (Under v2-sa and v3-sa the tokens
  WERE on the wire; see "Corrections" in Part 3.)
- **Session nonces (the replay fix).** Every soul draws a fresh 16-byte
  nonce per session from `secure_random` (fails closed; never a clock) and
  sends `SECAGG_NONCE <soul_id> <32 hex>`; the coordinator relays every
  other soul's nonce and always ends the relay with `ACK 0`. The mask KDF
  is SHA-256(`"ce-secagg-v3n|"` + length-prefixed id_lo, id_hi, secret,
  nonce_lo, nonce_hi, round, source, dim)[0..4], nonces ordered with the
  ids. A coordinator that reuses a round id in a new session therefore
  gets different masks.
- **Fail closed.** Masking refuses (and the soul sends no stats for the
  round) with zero peers, an unset own nonce, or a peer without a nonce or
  token; there is no silent raw value or silent 0 mask. The soul's peer
  set is exactly `CE_SECAGG_PEERS` (no duplicates, not its own id); nonces
  are accepted only for those ids. The coordinator rejects a handshake
  with a parse error or unknown line (including the old 3-field
  SECAGG_PEER and, since A2.5, a `FED_DH_PUBLIC` line), a duplicate soul
  id, a missing nonce or no peers, and refuses a session with fewer than 2
  souls or mismatching peer sets.
- **Round ids** are a monotonic counter persisted by the coordinator in
  the run dir (`crossengin_fed_secagg_round`, 0600, written durably before
  each FED_ROUND, continued across processes; a corrupt, unreadable,
  symlinked or out-of-range file is fatal, as is failing to persist).
  Monotonic per run dir: a coordinator takes an exclusive flock on
  `crossengin_fed_secagg_round.lock` for its lifetime, so a second
  coordinator on the same run dir refuses to start. Deleting the counter
  file resets it; the per-session nonces are what prevent mask reuse. The
  soul keeps only its in-memory per-session replay guard (it refuses to
  mask a round id at or below one it already masked).
- **A soul that sends FED_LEAVE before ACK is a dropout**, even after
  sending masked stats (it is not a survivor, so its masks could not be
  stripped from a reconciled sum).
- **Reconciliation is off by default.** On a dropout the coordinator
  aborts the round (no FED_DROPOUT, logs ABORTED, publishes no sum, sends
  BYE, ends the session) and the soul refuses FED_DROPOUT, unless
  `CE_SECAGG_ALLOW_RECON=1` is set (coordinator and soul). With it, the
  reconciliation runs (FED_RECON_MASKED soul ids are checked against the
  sender; at least 2 survivors; the session ends after the round) and the
  false-dropout attack remains possible.
- The coordinator can write a wire log (`CE_FED_WIRE_LOG=<path>`, 0600)
  of every line it sends and receives; Scenario U uses it to assert that
  no token crosses the wire.
- **Remaining limits:** the privacy is COMPUTATIONAL (SHA-256 as a PRF
  over secrets that stay off the wire), not information-theoretic; a
  curious coordinator still sees every published aggregate; and dropout
  recovery is safe only against an honest coordinator. Full Bonawitz
  double masking, which closes that, is v4.

### What changed from P3.7

P3.7 shipped federated learning with **trusted coordinator + local DP**:
every soul locally adds Laplace noise to its rate (one
`dp_noisy_mean` call per stat per round) before sending FED\_STAT, and
the coordinator averages the noised values across N souls. The
coordinator never sees raw rates — but it does see each soul's
DP-noised contribution. A curious coordinator (or any traffic
inspector) learns the noised distribution per soul.

P3.8 adds a *computational* privacy layer on top (see "Security model"
below; an earlier version of this document wrongly called it
information-theoretic): **pairwise additive masking**. For every pair
of souls (A, B), the pair shares a deterministic mask `m_AB`. A adds `+m_AB` to its share; B adds
`-m_AB`. When the coordinator sums every soul's masked share, the
`+m_AB / -m_AB` pair cancels — so the coordinator recovers the sum of
raw values but cannot read any single soul's contribution.

### Security model

**Trust:** the coordinator + at least N-1 honest, non-colluding souls.

**Property:** given N souls with raw stats x₁, …, x_N, the
coordinator computes Σᵢ xᵢ but for any single soul i the
coordinator's view of soul i's contribution `masked_x_i = x_i +
Σ_{j>i} m_{ij} - Σ_{j<i} m_{ji}` (mod 2³²) is COMPUTATIONALLY
indistinguishable from a uniform draw over Z/2³² — because each mask
is the first 32 bits of SHA-256 over the pair secret, both souls'
per-session nonces, the round, the source and the dimension, and the
pair secret never leaves the souls (v3n-sa). The hiding holds only
while SHA-256 behaves as a PRF and the pair secrets (the tokens) stay
secret: it is *computational*, not information-theoretic — an adversary
who learns a pair secret (for example a token sent under v2-sa/v3-sa, or
the secret of a DH exchange the coordinator MITMed while the removed DH
modes existed) can recompute the masks. The coordinator still
learns every published sum.

**The collusion caveat.** If any (N-1) of N souls collude with the
coordinator, the holdout is unmasked: the colluders can subtract
their own (known) masks from the sum and recover the holdout's raw
value. This is the standard threshold for pairwise masking -- no
masking scheme over N parties hides the holdout once the other N-1
reveal their inputs, because the sum itself determines it. SecAgg-with-Shamir lifts this to a tunable
threshold k of n (the coordinator + N-k souls), but the MVP ships
the (N-1)-honest threshold.

**Passive eavesdropper on the wire.** A network observer who sees
every masked submission learns the same thing the coordinator does:
the sum, and nothing about per-soul values -- **from v3n-sa on**.
Before v3n-sa this paragraph claimed the pre-shared tokens were never
on the wire; that was FALSE: v2-sa/v3-sa sent `SECAGG_PEER <peer_id>
<token>` in plaintext, so the coordinator and any eavesdropper got every
pair secret. Rotate every `CE_FED_TOKEN_*` used with those versions.
v3n-sa sends only `SECAGG_PEER <peer_id>` and a random per-session
nonce (which is public by design: it adds freshness, not secrecy).

### What this MVP does not do

- **No verifiable secret sharing (Shamir).** Production SecAgg uses
  Shamir secret sharing of each soul's mask seeds so any k of n
  surviving peers can reconstruct a dropped soul's seed and
  algebraically remove its mask from the sum WITHOUT requiring the
  survivors to recompute their own submissions. The P3.8r path
  shipped here uses a simpler, equivalent-strength mechanism
  ("dropped soul advertised, every survivor subtracts the dropped
  peer's mask from its own submission"). Both routes recover
  Σ_{i ≠ dropped} x_i; Shamir is more bandwidth-efficient for
  multiple simultaneous dropouts but adds polynomial-field-
  arithmetic complexity that v3n-sa does not have. (SecAgg v4 has
  GF(256) Shamir since A2.0, so this gap is closed there, not in
  v3n-sa.)

- **No key agreement.** v3n-sa relies on pre-shared tokens
  distributed via `CE_FED_TOKEN_<peer>` env vars. This means: (1)
  operators have to bootstrap the pairwise secrets out of band, and
  (2) if a token leaks, all of that pair's past and future masks are
  recoverable. The DH modes added for this in P3.9 were relayed by
  the coordinator without authentication and were removed in A2.5
  (Part 3); authenticated key agreement (X25519 keys in signed ADVs
  under a pinned roster) is SecAgg v4.

- **No Byzantine robustness.** A malicious soul can submit a
  garbage masked value and the coordinator has no way to detect
  it; the sum is corrupted by the difference. Production
  SecAgg-Byzantine layers a zero-knowledge proof that the
  submission lies in the expected range. Out of scope for the
  MVP.

- **No authenticated channel.** The pre-shared token authenticates
  the pair to each other (they both derive the same mask seed),
  but the wire between each soul and the coordinator is
  un-authenticated (the v2-sa HELLO does not carry a per-soul
  identity proof). The brief's "trusted token distribution"
  assumption covers this; production SecAgg uses a TLS-style
  authenticated channel per soul-coord pair.

### Trusted-token distribution

The MVP assumes operators distribute pairwise tokens via
`CE_FED_TOKEN_<peer_id>` environment variables. Concretely, alice's
chat session runs with:
```
CE_SECAGG_ENABLED=1
CE_SECAGG_MODE=v3n-sa
CE_SECAGG_LEGACY=1
CE_SECAGG_PEERS="bob,carol"
CE_FED_TOKEN_bob="<shared with bob>"
CE_FED_TOKEN_carol="<shared with carol>"
```
and bob's session runs with the matching token for alice. Both
tokens of a pair MUST match for the mask to cancel — a mismatch
shows up as an additive noise term in the coordinator's sum (the
same failure mode as a dropout). The coordinator runs with
`CE_SECAGG_ENABLED=1 CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=1` too. For
production, use SecAgg v4, which needs no pair tokens.

### Demo (the brief's 2-soul example, verified by `test_secure_aggregation.nova`)

Two souls A (alice) and B (bob) with raw stats `x_A=100`, `x_B=200`
share a token `"secret"`. At round 1 the KDF-derived mask is, for
the dim-0 stat, `m_AB`. Then:

- alice computes `masked_A = 100 + m_AB` (alice < bob lex, so alice
  ADDS the mask)
- bob computes `masked_B = 200 - m_AB` (bob > alice, so bob
  SUBTRACTS the mask)
- coordinator sums: `masked_A + masked_B = 300 = x_A + x_B`

The masked values `masked_A` and `masked_B` are NOT equal to the
raw values (asserted by
`test_secagg_two_soul_sum_demo`). The coordinator's accumulator
stores the sum, never the raws (asserted by
`test_secagg_coord_never_sees_raw`).

### Wire-protocol additions

The SecAgg layer is an additive extension of the P3.7 federated
protocol — the v1 lines are unchanged. New lines:

| Line | Direction | Meaning |
|---|---|---|
| `SECAGG_HELLO ce-fed v3n-sa` | client → server | opt-in to SecAgg mode (exact match; older versions rejected) |
| `OK ce-fed v3n-sa protocol accepted` | server → client | accept (the soul requires this exact line) |
| `SECAGG_PEER <peer_id>` | client → server | declare one peer (id only; **no token** -- v2-sa/v3-sa's `SECAGG_PEER <peer_id> <token>` is rejected) |
| `SECAGG_NONCE <soul_id> <32 hex>` | client → server | this soul's fresh per-session nonce (before `ACK 0`) |
| `ACK 0` | client → server | end of the soul's setup lines |
| `SECAGG_NONCE <peer_id> <32 hex>` | server → client | relay of every OTHER soul's nonce |
| `ACK 0` | server → client | always ends the relay phase |
| `FED_ROUND <round> <deadline>` | server → client | round id from the persisted counter |
| `FED_STAT_MASKED <round> <tag> <mp> <ma>` | client → server | masked stats |
| `FED_AGGREGATE_SUM <round> <tag> <sp> <sa> <n>` | server → client | coord sum |
| `FED_DROPOUT <round> <dropped_soul_id>` | server → client | a soul vanished; survivors reconcile (**P3.8r**; only with `CE_SECAGG_ALLOW_RECON=1` -- by default the round is aborted with `BYE` and no sum) |
| `FED_RECON_MASKED <round> <soul_id> <tag> <ap> <aa>` | client → server | reconciled stat (dropped peer's mask removed) (**P3.8r**; only with `CE_SECAGG_ALLOW_RECON=1` on the soul; soul id must match the sender) |

The coordinator broadcasts the **sum** (not the average) so the
audit-readable contract is clean: the coordinator only ever computes
sums. The soul divides by `n_participants` on its own end to recover
the average if it wants one (helper: `sa_sum_to_avg`).

### Shipped: dropout resilience (P3.8r / v2-sa-r)

**Status:** shipped, **off by default since v3n-sa (A1)**: it only runs
when the coordinator and the souls set `CE_SECAGG_ALLOW_RECON=1`;
otherwise a dropout aborts the round (no FED_DROPOUT, no sum, BYE). The
opt-in keeps the false-dropout attack (a coordinator declaring a live
soul dropped learns its value from the survivors' replies); SecAgg v4's
double masking closes it.
**Verified by:** `test_secagg_three_soul_dropout_demo` in
`tests/unit/test_secure_aggregation.nova` (the 3-soul A/B/C round
where B drops; A + C reconcile by removing m_AB and m_BC from their
masked submissions; the coordinator's sum equals x_A + x_C exactly),
and `tests/integration/scenario_u_secagg.sh` "scenario U.r" (a real
2-soul TCP round-trip where a Python soul-helper acts as the dropout
peer -- handshake then close -- and, with `CE_SECAGG_ALLOW_RECON=1`,
the coordinator's FED_AGGREGATE_SUM line carries the sum of the two
survivors, n_part=2; U.r0 / U.r1 assert the default abort and the
soul-side refusal).

#### Protocol flow (extension of v2-sa)

1. Round begins with N expected souls and a list of their ids
   (collected at JOIN time via the token-free SECAGG_PEER
   announcements; the coordinator checks that every soul's declared
   peer set is exactly the other joined souls).
2. Each soul computes `masked_x_i` as in P3.8 and sends
   `FED_STAT_MASKED <round> <tag> <mp> <ma>`.
3. If soul k disconnects mid-round (the coord's `recv_line` returns 0
   before any FED_STAT_MASKED arrives, OR the FED_ROUND broadcast
   `_send_all` failed for that soul), the coordinator broadcasts
   `FED_DROPOUT <round> <k>` to every surviving soul.
4. Each surviving soul recomputes its mask vector EXCLUDING k:
   - if i < k -> i had ADDED +m_ik, so it subtracts m_ik from its
     already-sent masked_x_i (the helper `sa_recompute_without`
     returns +m_ik, and `sa_reconcile_for_dropped` does
     `adj = masked - delta`).
   - if i > k -> i had SUBTRACTED -m_ki, so it adds m_ki back (the
     helper returns -m_ki, the same subtraction undoes it).
   The soul emits one `FED_RECON_MASKED <round> <i> <tag>
   <adj_promo> <adj_atr>` per tag.
5. The coordinator's reconciliation pass sums the FED_RECON_MASKED
   submissions and broadcasts the FED_AGGREGATE_SUM. Mask
   cancellation holds across the SHRUNK survivor set because every
   surviving pair (i, j) still has its +m_ij / -m_ji symmetry and
   the dropped peer's now-uncancelled contributions were just
   removed.

#### Determinism contract

The reconciliation step depends critically on the soul deriving the
EXACT SAME mask that it used during the original masked-stat emit. The
mask KDF is purely deterministic over its inputs (the pair ids, the
token, both nonces, the round id, the source and the dimension; the LCG
of P3.8 before audit F-09) -- a re-call of `sa_mask_for_peer` with the
same inputs returns bit-identical output. This is asserted by `test_sa_mask_deterministic_same_inputs`
(P3.8) and re-asserted by `test_sa_recompute_without_determinism`
(P3.8r). The round_id stays bound to the SA state from the
`fed_agg_emit_masked_stats` call through `fed_agg_emit_recon_masked`
(both call `sa_round_set(sa, f[FED_ROUND_ID])` before the per-peer
loop), so the round id never drifts between emit and reconcile.

#### Threshold

The P3.8r flow tolerates **any number of simultaneous dropouts up to
N-1**: as long as ≥1 soul survives, the coordinator can drive a clean
reconciliation pass per dropped peer. With ≥2 dropouts in a single
round, the coordinator broadcasts FED_DROPOUT once per dropped id
(serially) and the survivors apply each adjustment in turn. Each
reconciliation step caches the new "current submission" on the soul,
so the SECOND reconciliation correctly subtracts against the
FIRST-RECONCILED value (the `fed_agg_emit_recon_masked` helper
overwrites `FED_LAST_EMIT_LIST` with the adjusted rows). The (N-1)
collusion caveat from P3.8 still applies: if the coordinator colludes
with N-1 of the survivors, the holdout is unmasked -- the survivor
threshold for sum-recovery is identical to the original SecAgg MVP.

#### Tuning the round deadline

`CE_FED_ROUND_DEADLINE_MS` (default 5000 ms, capped at 60_000 ms,
floored at 100 ms) sets the nominal per-round receive deadline. In the
NOVA single-thread blocking-IO model an explicit sub-recv timeout
isn't available, so the coordinator's dropout signal is the
conventional one: a peer-closed fd. The deadline value is reported in
the coord's boot banner (`round-deadline-ms=5000`) so an operator can
audit the tuning, but is not currently enforced against `nanotime()`
inside the recv loop (a future revision could add `O_NONBLOCK` + a
poll-based wait to honor the deadline literally; for now the
peer-closed-fd signal is the production failure mode that matters).

### How this composes with P3.7's DP

In SecAgg mode the soul does NOT apply DP noise to its raw stats —
the pairwise mask provides computational privacy for the individual
values (the sum itself is published). The DP budget is left untouched (and so a v2-sa session can
afford strictly more `/dp_query` operations than a v1 session of the
same length). A future round may add DP-noise-on-top-of-SecAgg
("local DP plus secure aggregation") for the stricter regime where
the coordinator is curious AND the sum itself is sensitive; that's
the layered defense Google's SecAgg paper recommends for "the
strictest threat model". For CrossEngin's threat model
(soul-vs-coordinator with at-least-one honest soul), SecAgg alone
gives the headline property.

### Tests (v3n-sa)

- `tests/unit/test_secure_aggregation.nova` (200 checks since A2.5):
  masking, the KDF vector shared with `scripts/secagg_smoke_soul.py`,
  nonces, refusals, the line formatters and parsers, reconciliation, and
  that a `FED_DH_PUBLIC` line no longer parses.
- `tests/unit/test_federated_aggregator.nova` and
  `tests/unit/test_kg_sync.nova`: the soul's v3n-sa mode (replay guard,
  reconciliation off by default) and the coordinator-side parsers.
- `tests/integration/scenario_u_secagg.sh` (in CI, strict; 157 checks at
  A2.5): `start_coord` and `start_chat` (stages U through U.peerset) run
  with `CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=1`; U.select and U.v4default
  (Part 1) do not. Stages U (two chat souls,
  wire log, both LEGACY banners), U.parity, U.round, U.replay, U.r0, U.r1,
  U.r, U.leave, U.peerset (a `FED_DH_PUBLIC` line is rejected as a removed
  mode), plus the A2.5 stages U.select and U.v4default listed in Part 1.
  The DH stages U.dh and U.dh2048 were removed with the DH modes.
- `scripts/secagg_smoke_soul.py` is the Python v3n-sa soul used there
  (`--selftest`, `--print-mask`, the fault modes).

## Part 3 -- History

### Timeline

| Step | Protocol | What it did | Status |
|---|---|---|---|
| P3.7 | ce-fed v1 | Federated learning with a trusted coordinator and local DP (`FEDERATED_AUDIT.md`). | Current when `CE_SECAGG_ENABLED` is unset. |
| P3.8 (ADR-0055) | v2-sa | Pairwise additive masking with pre-shared tokens. | Superseded. |
| P3.8r | v2-sa-r | Dropout reconciliation (FED_DROPOUT / FED_RECON_MASKED). | Kept in v3n-sa, off by default. |
| P3.9 | v2-sa-dh | DH key agreement on a 256-bit group, relayed by the coordinator. | **Removed in A2.5.** |
| P3.9 cont. | v2-sa-dh-2048 | The same on RFC 7919 Group 14 (`bignum_2048.nova`). | **Removed in A2.5.** |
| audit F-09 | v3-sa | 32-bit SHA-256 masks, per source, mod 2^32; CSPRNG keys; KDF over ordered pair ids; replay guard; reconciliation limits. | Kept in v3n-sa. |
| A1 | v3n-sa | Token-free wire, session nonces, persisted round ids, abort on dropout, weak-DH gate. | Legacy since A2.5 (Part 2). |
| A2.0-A2.3c | v4-sa | SecAgg v4: primitives, roster, wire and soul, coordinator, Python reference, network integration (`CE_SECAGG_MODE=v4`). | Superseded by v4-sa2 / v4-sa3. |
| A2.4a | v4-sa | Malicious-coordinator test harness and hardening. | Current. |
| A2.4b | v4-sa2 | Verifiable shares. | Superseded by v4-sa3 (wire). |
| A2.4c | v4-sa3 | Complaint round with verifiable blame. | Current. |
| A2.5 | v4-sa3 | v4 is the default; v3n-sa behind `CE_SECAGG_LEGACY=1`; the DH modes deleted; this document rewritten. | Current. |

### Corrections

**Correction (2026-11-17, A1: protocol v3n-sa).** **The pairwise tokens
WERE on the wire.** Under v2-sa and v3-sa every soul sent
`SECAGG_PEER <peer_id> <token>` to the coordinator, so the coordinator
(and any passive observer of the plaintext link) received every pair secret
and could recompute every mask and unmask every soul. The earlier statement
in this document that the tokens were "NEVER on the wire" was false. From
v3n-sa on, `SECAGG_PEER <peer_id>` carries the id only and
`CE_FED_TOKEN_<peer>` stays local. **Operators must rotate every
`CE_FED_TOKEN_*` value that was used with v2-sa or v3-sa.** The other A1
changes are listed under "The v3n-sa properties (A1)" in Part 2. A1 also
made every DH mode require `CE_SECAGG_ALLOW_WEAK_DH=1` on both sides, with
a banner that DH via the coordinator was UNAUTHENTICATED; A2.5 removed the
DH modes instead.

**Correction (2026-11-16, audit F-09).** The masking described in the
original P3.8 text gave no privacy in practice, and it was rewritten:
- Masks were 15-bit (hash + LCG) and reused for every source in a round,
  so subtracting two rows revealed the difference of two stats. Masks are
  now 32 bits -- the first four bytes of SHA-256 over a length-prefixed
  KDF input (today "ce-secagg-v3n|" id_lo, id_hi, secret, nonce_lo,
  nonce_hi, round, source, dim) -- with the source tag in the key, and all
  masked arithmetic (shares, accumulator, dropout reconciliation) is
  modulo 2^32, folded back to a signed sum at the end.
- DH private keys were `nanotime() & 32767` stretched by the LCG (32768
  possible keys, for both the 256-bit and 2048-bit groups); F-09 moved them
  to `secure_random`. (The DH modes are gone since A2.5.)
- An adversarial review of that rewrite found more, fixed in v3-sa: the
  mask KDF includes the ordered pair ids, length-prefixed (one token
  shared by several pairs used to leave the middle soul unmasked); a soul
  refuses to mask a round id at or below one it already masked (a
  coordinator replaying FED_ROUND could subtract two shares); and dropout
  reconciliation refuses duplicates, unknown peers, and any dropout that
  would leave the soul's value with no remaining mask (a 2-soul dropout
  used to publish the survivor's raw value). The handshake became
  "SECAGG_HELLO ce-fed v3-sa", so older souls were rejected.
- Token mode reused masks across /fed_join sessions for the same round id,
  because the token was the only secret; fixed in v3n-sa (A1) by the
  per-session nonces. Still open in v3n-sa: a malicious coordinator that
  falsely declares a live peer dropped can learn that peer's value from
  the survivors' reconciliations; v4's double masking is the protection.

### Why pairwise additive masking was the MVP (P3.8)

Real secure aggregation as defined by Google's 2017 paper (Bonawitz et
al., *Practical Secure Aggregation for Federated Learning on
User-Held Data*) layers four primitives:

1. **Pairwise additive masks** — the cancellation primitive itself.
   This is what we ship.
2. **Diffie-Hellman key agreement** — pairs derive their shared mask
   seed from a fresh per-round DH exchange instead of a pre-shared
   token. Defers the need to distribute long-term secrets.
3. **Shamir secret sharing of the masks** — each soul `shamir`-shares
   its individual mask among k of n peers so that if a soul drops
   out mid-round, the remaining peers can reconstruct its mask and
   subtract it from the sum. Closes the dropout-induced
   "uncancelled mask" failure mode.
4. **Authenticated key exchange + signatures** — defends against
   active adversaries (peers that pretend to be other peers to
   poison the masks).

The MVP ships **primitive 1** only — and that primitive alone is
enough to demonstrate the security property the brief asks for:
**the coordinator sees only the sum, never per-soul contributions.**
The DH, Shamir, and authentication layers are **4-6 weeks of pure
crypto** per the reference implementation: bignum arithmetic for DH,
polynomial interpolation for Shamir, an authenticated channel for
each pair. CrossEngin's NOVA toolchain had no bignum, no polynomial
math, and no authenticated channel primitive at P3.8; adding any one
of those is its own multi-week project before we'd get to compose
them. The MVP picks the layer that ships the headline property
(`coord_sees_only_sum == TRUE`) with the smallest possible new
primitive surface: originally a 15-bit LCG + a string-hash (replaced
by the 32-bit SHA-256 KDF in audit F-09, plus per-session nonces in
v3n-sa) and an additive sum accumulator.

Since A2.0-A2.4c all four layers exist in SecAgg v4 (X25519 key agreement
under a pinned roster instead of the removed relayed DH, Shamir shares of
b_u and s_u^SK, signed transcripts), so v3n-sa remains only as the legacy
path.

### The removed DH modes (P3.9 v2-sa-dh, P3.9 cont. v2-sa-dh-2048)

**What they were.** With `CE_SECAGG_DH=1` (256-bit) or
`CE_SECAGG_DH_2048=1` (2048-bit, RFC 7919 Group 14) a v3n-sa soul did not
load `CE_FED_TOKEN_<peer>`; instead it generated a DH key pair, sent
`FED_DH_PUBLIC <soul_id> <pubkey_hex>` during the handshake, received every
other soul's public key through the coordinator's relay (each followed by
that soul's `SECAGG_NONCE`, the relay ended by `ACK 0`), registered them
with `sa_register_peer_dh`, and used the DH shared secret
`P_j^d_i mod p` in place of the pre-shared token in the mask KDF. The
256-bit mode used `p = 2^255 - 19` (the Curve25519 field prime) and
`g = 2`; the 2048-bit mode used the RFC 7919 Group 14 safe prime with
g = 2 and a 512-char hex public key on the same `FED_DH_PUBLIC` line. Both
used constant-time modular exponentiation (`bn256_modpow_ct` since R7B,
`bn2048_modpow_ct`), and since audit F-09 private keys from
`secure_random`. Since A1 every DH mode needed
`CE_SECAGG_ALLOW_WEAK_DH=1` on the chat and the coordinator.

**Why they were removed (A2.5).**
- **Unauthenticated relay.** The public keys were relayed by the
  coordinator without authentication, so the coordinator -- the very
  party SecAgg hides values from -- could substitute its own keys and
  learn every pair secret (MITM). Nothing in v3n-sa could fix that
  without signed identities, which is what v4's roster is.
- **The 256-bit group was breakable.** A 256-bit DH group is recoverable
  via index-calculus on commodity hardware, and `p_25519` is a field
  prime, not a safe DH prime (`p = 2q + 1` with a generator of the
  order-q subgroup). The 2048-bit group closed this caveat but not the
  MITM.
- **Cost.** One full-width `bn2048_modpow_ct` costs about 1.2 s
  (post-R4D Montgomery REDC; about 15-18 s before), and an N-soul round
  scales as N + N(N-1) modpow calls.

**What A2.5 deleted.** In `secure_aggregation.nova`: the DH state slots
(mode, private key, public key, group size) and the per-peer public key,
`sa_dh_generate_keys` / `sa_dh_shared_secret_for_peer` and their 2048-bit
variants, `sa_register_peer_dh`, `sa_pubkey_for_peer`,
`sa_dh_enabled_from_env`, `sa_dh_2048_enabled_from_env`,
`sa_weak_dh_allowed_from_env`, `sa_dh_permitted`, the `FED_DH_PUBLIC`
formatter and parser, and its bignum imports; the `FED_DH_PUBLIC` parser
in `kg_sync.nova`; the DH paths of the chat and the coordinator (key
generation, the key relay, the weak-DH banners); the DH unit tests and the
U.dh / U.dh2048 integration stages. The coordinator now rejects a
`FED_DH_PUBLIC` line in the v3n-sa handshake with `FED_DH_PUBLIC refused:
the DH key-agreement mode was removed (A2.5)`, and both sides refuse
`CE_SECAGG_DH`, `CE_SECAGG_DH_2048` and `CE_SECAGG_ALLOW_WEAK_DH`. The
bignum modules stay: `bignum_2048.nova` is used by `rsa.nova` and
`noise_xk.nova`, `bignum_256.nova` by the P-256 and Ed25519 code; X25519
for v4 is `src/learning/sa_crypto.nova` (on `src/safety/x25519.nova`).

**Facts kept from the DH work.**

#### Constant-time `bn_modpow_ct` (P3.9 prerequisite)

**Status:** shipped (this session). The square-and-multiply
`bn_modpow` shipped in R2D leaked the exponent's Hamming weight
via timing (the `if (bit set)` branch only ran the multiply on
1-bits). For DH this would have leaked the soul's private key to
a passive eavesdropper measuring round-trip wall-clock.

`bn_modpow_ct` replaces this with the textbook **Montgomery ladder**:

```
R0 = 1, R1 = base mod m
for i = bit_len - 1 DOWN TO 0:
  b = exp.bit(i)
  if b == 0:
    R1 = R0 * R1 mod m
    R0 = R0 * R0 mod m
  else:
    R0 = R0 * R1 mod m
    R1 = R1 * R1 mod m
return R0
```

Both branches execute exactly one modmul + one square per bit, so
the per-bit wall-clock is exponent-bit-independent. The outer loop
walks all 256 bits (no leading-zero skip -- that would itself leak
the position of the most-significant set bit), so the function's
total runtime is exponent-Hamming-weight-INDEPENDENT.

`bn_modpow` remains in the public API for OFFLINE self-tests and
public-exponent verification (the documentation marks it "fast,
side-channel-unsafe; use only for offline self-tests"). Both
`sa_dh_generate_keys` (the `g^private mod p` keygen) and
`sa_dh_shared_secret_for_peer` (the `peer_pubkey^private mod p`
derivation) called `bn_modpow_ct` exclusively (R7B moved them to
`bn256_modpow_ct`; both were removed with the DH modes in A2.5).

**Cost.** `bn_modpow_ct` is ~2x slower than `bn_modpow` per
bit-loop iteration on uniformly random exponents (square-and-multiply
averages 1.5 modmuls per bit; the ladder always does 2). For a
short exponent like `2^255 - 19 mod 1009` (1-byte exp, 8 set bits)
the dev sandbox measures ~20 ms for `bn_modpow` and ~40 ms for
`bn_modpow_ct` -- a ~1.88x ratio that matches the analytic
prediction. For full 256-bit private exponents (~128 set bits on
average) the ratio narrows to ~4/3x because `bn_modpow` runs the
multiply on roughly half the bits already.

**Equivalence.** `tests/unit/test_bignum.nova` asserts
`bn_modpow == bn_modpow_ct` on a 100-vector deterministic sweep
(72 textbook-fixed vectors + 28 pseudo-random LCG-seeded vectors)
plus the Curve25519 `2^255 mod p = 19` vector. The two functions
are observably interchangeable on the test surface.

#### Bignum_2048 correctness fix vs the 256-bit reference

The 256-bit `bn_mod` in `bignum.nova` IGNORED the carry-out of the
in-place shift-left-by-one, because Curve25519's prime
(p = 2^255 - 19) has bit 255 CLEAR. The shift therefore never
overflowed the 256-bit container in any reachable test case. For
RFC 7919 Group 14 (top hex digit `ffffffff`, bit 2047 set) the
shift DOES overflow when the running remainder is close to m, and
silently dropping the top bit makes the reduction return 0 instead
of the correct value. The 2048-bit `_bn2048_shl1_inplace` returns
the carry-out bit, and `bn2048_mod` / `_bn2048_mod4096` force a
subtract of m whenever the shift overflows (the post-subtract value
correctly reflects the underlying mathematical operation via the
borrow-chain wraparound — see the inline comment in `bn2048_mod`).
This is the only algorithmic difference between the two modules
beyond limb-count scaling.

### The upgrade path, as it went

The reference Google SecAgg (~4-6 weeks per the published prototype)
adds four layers to pairwise masking:

1. **DH key agreement** -- shipped in P3.9 (v2-sa-dh) and P3.9 cont.
   (v2-sa-dh-2048), then **removed in A2.5** (relayed without
   authentication). v4 does key agreement with X25519 key pairs
   advertised in signed ADVs under a pinned roster.
2. **Shamir secret sharing of mask seeds** -- **shipped in v4**
   (A2.0-A2.3c): GF(256) Shamir shares of each soul's self-mask seed b_u
   and pairwise key s_u^SK, double masking; the default since A2.5.
3. **Dropout handling** -- shipped in P3.8r for v2-sa ("dropped soul
   advertised, every survivor subtracts the dropped peer's mask from its
   own submission"; off by default since A1), and safe against a lying
   coordinator in v4.
4. **Authenticated channel** -- **souls are authenticated in v4**: a
   pinned Ed25519 roster, signed ADV and SIG3 transcripts, and shares
   encrypted per pair with ChaCha20-Poly1305; since v4-sa3 (A2.4c) a
   complaint round gives verifiable blame for bad shares (codes 1 / 2
   with evidence). Still open: signed results (`FED_AGGREGATE_SUM` is
   unsigned), blame for ADV equivocation and for faults after the final
   U2 (A2.4d), and TLS on the coordinator connection.

### What "bignum landed" means concretely

`src/safety/bignum.nova` is now a leaf primitive alongside `chacha20.nova`
and `poly1305.nova` -- no cross-safety imports, pure builtins (`int_add`,
`int_sub`, `int_mul`, `int_and`, `int_or`, `int_shl`, `int_shr`, list
ops). Public surface:

| Function | Returns | Description |
|---|---|---|
| `bn_new()` | bn | 256-bit zero |
| `bn_from_int(n)` | bn | small int -> bn (handles up to 2^64-1 via two-limb split) |
| `bn_from_hex(hex)` | bn | hex string (lower or upper case, 1..64 chars) -> bn |
| `bn_to_hex(bn)` | string | canonical 64-char lowercase hex |
| `bn_zero(bn)` | int (0 or 1) | 1 iff all limbs zero |
| `bn_eq(a, b)` | int (0 or 1) | structural equality |
| `bn_cmp(a, b)` | int (-1, 0, 1) | comparator |
| `bn_add(a, b)` | bn | (a + b) mod 2^256 (drops carry past bit 255) |
| `bn_sub(a, b)` | bn | (a - b) mod 2^256 (two's-complement wrap on underflow) |
| `bn_mul(a, b)` | [hi, lo] | full 512-bit product (no truncation) |
| `bn_mod(a, m)` | bn | a mod m (bit-by-bit long division) |
| `bn_modmul(a, b, m)` | bn | (a * b) mod m, via the full 512-bit product |
| `bn_modpow(b, e, m)` | bn | b^e mod m, right-to-left square-and-multiply (FAST, SIDE-CHANNEL-UNSAFE; offline tests only) |
| `bn_modpow_ct(b, e, m)` | bn | b^e mod m via Montgomery ladder (CRYPTO-SAFE; constant-time per bit; use for DH/ECDH/RSA private exponents) |

Test coverage lives in `tests/unit/test_bignum.nova` -- 66 assertions
across `bn_to_hex` / `bn_from_hex` round-trip on the all-zeros, all-ones,
short, and case-mixed inputs; 32-bit carry propagation in `bn_add`;
underflow wrap in `bn_sub`; small + 2^128-squared + max-squared products
in `bn_mul`; small modulus + a < m in `bn_mod`; `(5*6) mod 7 = 2` in
`bn_modmul`; the textbook `2^10 mod 1000 = 24` and the Curve25519
`2^255 mod (2^255-19) = 19` in both `bn_modpow` and `bn_modpow_ct`; and
the equivalence sweep `bn_modpow == bn_modpow_ct` on 100 deterministic
vectors (72 textbook + 28 pseudo-random). The smallest measurable
op (a single `bn_add` call, no loop) clocks ~800 ns via `nanotime()`
on the dev container; a single `bn_modpow_ct` call at 256-bit modulus
on an 8-bit exponent clocks ~40 ms (vs. ~20 ms for `bn_modpow` -- the
~1.88x ratio matches the ladder always doing both ops vs.
square-and-multiply skipping the multiply on 0-bits).

### What "bignum_2048 landed" means concretely

`src/safety/bignum_2048.nova` (NEW) is a 64-limb (32-bit-per-limb)
pure-NOVA 2048-bit unsigned bignum library, parallel to the 256-bit
`bignum.nova`. Same shape, just wider. Public surface:

| Function | Returns | Description |
|---|---|---|
| `bn2048_new()` | bn2048 | 2048-bit zero |
| `bn2048_from_int(n)` | bn2048 | small int -> bn2048 (two-limb split) |
| `bn2048_from_hex(hex)` | bn2048 | hex string (1..512 chars) -> bn2048 |
| `bn2048_to_hex(bn)` | string | canonical 512-char lowercase hex |
| `bn2048_zero(bn)` | int (0/1) | 1 iff all limbs zero |
| `bn2048_eq(a, b)` | int (0/1) | structural equality |
| `bn2048_cmp(a, b)` | int (-1/0/1) | comparator |
| `bn2048_add(a, b)` | bn2048 | (a + b) mod 2^2048 |
| `bn2048_sub(a, b)` | bn2048 | (a - b) mod 2^2048 (two's-complement wrap) |
| `bn2048_mul(a, b)` | [hi, lo] | full 4096-bit product |
| `bn2048_mod(a, m)` | bn2048 | a mod m (bit-by-bit long division) |
| `bn2048_modmul(a, b, m)` | bn2048 | (a * b) mod m, via the full 4096-bit product |
| `bn2048_modpow_ct(b, e, m)` | bn2048 | b^e mod m via Montgomery ladder + Montgomery REDC under the hood (CRYPTO-SAFE; the ONLY exposed modpow variant) |
| `bn2048_mont_ctx_new(N)` | mont_ctx | precomputed Montgomery context (`n_prime0`, `r2_mod_n`, `N`, `N_LIMBS`) for a fixed odd modulus N — amortizes the one-time precompute across many ops |
| `bn2048_to_mont(x, ctx)` | bn2048 | enter Montgomery form: `x_mont = x * R mod N` |
| `bn2048_from_mont(x_mont, ctx)` | bn2048 | leave Montgomery form: `x = x_mont * R^-1 mod N` |
| `bn2048_montmul(a, b, ctx)` | bn2048 | (a * b * R^-1) mod N via CIOS (the Montgomery REDC hot path) |
| `bn2048_modpow_ct_mont(b, e, ctx)` | bn2048 | b^e mod N via Montgomery REDC (caller-managed ctx; same shape as `bn2048_modpow_ct` but skips the per-call ctx allocation when the caller has it already) |
| `rfc7919_group14_p()` | bn2048 | the RFC 7919 Group 14 / RFC 3526 §3 2048-bit MODP safe prime |
| `rfc7919_group14_g()` | bn2048 | the RFC 7919 Group 14 generator g = 2 |

**INTENTIONAL OMISSION:** there is NO `bn2048_modpow` (non-CT
square-and-multiply variant). For 2048-bit DH, only the CT path is
safe to expose to any remote-callable code path; a passive timing
observer of a non-CT 2048-bit modpow could recover the soul's
private exponent from per-bit timing variance.

Test coverage in `tests/unit/test_bignum_2048.nova` (extended in the
R4D Montgomery upgrade) -- **65 assertions**, including:
- The **headline check** Fermat's little theorem on the safe prime:
  `bn2048_modpow_ct(2, p-1, p) == 1` -- now passes in ~**1.2 seconds**
  wall-clock on the dev container (was ~15-18 seconds pre-Mont).
- A Montgomery context round-trip on small N (`(5*6) mod 1009 = 30`
  via the explicit `bn2048_to_mont` / `bn2048_montmul` /
  `bn2048_from_mont` chain).
- A 2-vector pseudo-random equivalence sweep
  (`bn2048_modpow_ct == _bn2048_modpow_ct_legacy` on small N=1009).
- The headline speedup-ratio measurement: ONE legacy modpow_ct vs
  ONE Montgomery modpow_ct on the RFC 7919 Group 14 prime with a
  short non-trivial exponent (`0xDEADBEEFDEADBEEF`). Observed median
  on this dev container: **~10x** (Mont ~1.2 s, Legacy ~12.8 s).
  The test prints the ratio and asserts a conservative >=2x band
  to keep CI stable under sandbox-load variance.

Until A2.5 removed the DH modes, the 2-soul DH-2048 round landed in
~**8.7 seconds** wall-clock
(was ~60-90 s pre-Mont; per `test_secure_aggregation.nova`'s
`test_sa_dh_two_soul_2048_pair_mask_matches`). The integration
scenario `scenario_u_secagg.sh` (U.dh2048 stage) completes the full
2-soul DH-2048 SecAgg round in ~**19 seconds** end-to-end (was
~141 s pre-Mont; the 180s scenario deadline still holds for slow-
sandbox headroom).

### What "bignum_256 landed" means concretely (R6B Montgomery REDC mirror)

`src/safety/bignum_256.nova` (NEW in R6B) is an 8-limb (32-bit-per-limb)
pure-NOVA 256-bit unsigned bignum library, parallel to the existing
`bignum.nova` (the `bn_*` prefix) and `bignum_2048.nova` (the `bn2048_*`
prefix). It mirrors R4D's Montgomery REDC upgrade for the 256-bit case:
the bit-by-bit reducer behind every modmul is replaced by CIOS-form
Montgomery REDC, dropping `bn256_modpow_ct` on the Curve25519 prime
from ~45 ms (legacy) to ~3.1 ms (Montgomery) wall-clock -- a **~14x
speedup** measured end-to-end on this dev container with the full
254-bit `p-1` exponent.

The new `bn256_*` prefix is shipped alongside the existing `bn_*`
prefix from `bignum.nova` rather than replacing it. Existing callers
(Curve25519 ECDH emulation paths, ChaCha20-Poly1305 field math, and at
the time the `secure_aggregation.nova` DH-256 path, which R7B migrated
and A2.5 removed) continue to import `bignum.nova` with byte-identical
semantics during the transition;
the upgrade is opt-in via the `bn256_*` prefix and a future patch
can migrate consumers when convenient.

Public surface mirrors `bignum_2048.nova`:
`bn256_new` / `bn256_from_int` / `bn256_from_hex` / `bn256_to_hex` /
`bn256_zero` / `bn256_eq` / `bn256_cmp` / `bn256_add` / `bn256_sub` /
`bn256_mul` / `bn256_mod` / `bn256_modmul` / `bn256_modpow_ct` /
`bn256_mont_ctx_new` / `bn256_to_mont` / `bn256_from_mont` /
`bn256_montmul` / `bn256_modpow_ct_mont`; plus `bn256_curve25519_p()`
for the Curve25519 field prime `p = 2^255 - 19`.

**INTENTIONAL OMISSION (mirror of bignum_2048.nova):** there is NO
`bn256_modpow` (non-CT square-and-multiply variant) in this module.
The legacy non-CT path lives in `bignum.nova` as `bn_modpow` for
offline test vectors only. For 256-bit DH / ECDH, only the CT path
is safe to expose to any remote-callable code path.

#### CIOS implementation note (same anti-pattern as bn2048)

The inner-loop 32x32 -> 64-bit multiplies are INLINED (split into
16-bit halves directly) rather than calling a helper that returns a
`[lo, hi]` pair. The helper form would allocate ~512k short-lived
2-element lists per modpow at 256 bits; the 2048-bit module's
experience was the same anti-pattern allocating ~32M pairs per
modpow ballooning the heap to 14GB+ before the inline fix. The
inline form allocates ZERO per-iter lists past the one-shot 9-limb
accumulator, and the modpow runs cleanly inside the sandbox budget.

#### Test coverage

`tests/unit/test_bignum_256.nova` (NEW in R6B) -- **70 assertions**
across 27 test functions covering: hex round-trip / carry chains /
underflow wrap / mul small + carry-into-hi + max-squared / mod /
modmul / modpow_ct textbook + edges + Curve25519 2^255 sanity;
Montgomery context round-trip on N=1009; mont == legacy equivalence
on 2 pseudo-random vectors at small N + 1 cross-check on the
Curve25519 prime with `0xDEADBEEFDEADBEEF`; the **headline check**
Fermat's little theorem on the Curve25519 prime
(`bn256_modpow_ct(2, p-1, p) == 1` -- passes in ~**3.1 ms** wall-
clock); speedup-ratio measurement on the Curve25519 prime with the
full 254-bit `p-1` exponent. Observed median on this dev container:
**~14x** (Mont ~3.1 ms, Legacy ~45 ms). Both paths produce the
Fermat identity value (1) -- the speedup ratio is over the identical
computation, not a shortcut. The test prints the ratio and asserts
a conservative >=2x band to keep CI stable under sandbox-load
variance.

#### Existing `bignum.nova` (the `bn_*` prefix) is unchanged

The existing `bn_modpow_ct` continues to use the bit-by-bit reducer
and remains the primitive in use by Curve25519 ECDH emulation and the
ChaCha20-Poly1305 field math (the `secure_aggregation.nova` DH-256
path moved to `bn256_*` in R7B and was removed in A2.5). Migrating those callers to `bn256_modpow_ct` for
the per-op ~14x speedup is a follow-up patch (the new prefix is
ship-able without touching any in-use call site).

### R7B production migration: DH-256 (`bn_modpow_ct` -> `bn256_modpow_ct`; the DH code was removed in A2.5)

R7B realized the per-op ~14x speedup from R6B's bignum_256 in the only
production caller of `bn_modpow_ct` (the legacy 256-bit
`bn_modpow_ct`): the v2-sa-dh path in
`src/learning/secure_aggregation.nova`. Two call sites:

  * `sa_dh_generate_keys` (one `g^priv mod p` per soul per round);
  * `sa_dh_shared_secret_for_peer` (one `peer_pub^my_priv mod p` per
    peer per round).

Both run on the Curve25519 prime `p = 2^255 - 19` (loaded from the
existing `_SA_DH_P_HEX` constant), which is odd, so Montgomery REDC
applies. Both were swapped from `bn_*` to `bn256_*` end-to-end
(`bn_from_hex` -> `bn256_from_hex`, `bn_mod` -> `bn256_mod`,
`bn_modpow_ct` -> `bn256_modpow_ct`, `bn_to_hex` -> `bn256_to_hex`).
The on-disk hex representation is byte-identical between `bn_*` and
`bn256_*` (both encode as 64 lowercase hex chars MSB-first; both
internal layouts are 8 x 32-bit little-endian limbs), so registered
peer pubkeys parse cleanly via either module and the wire format is
unchanged.

#### Measured speedup (R7B, this dev container)

Microbenchmark: 10 iterations of a 2-soul-pair DH round
(2 keygens + 2 shared-secret derivations = **4 `bn_modpow_ct` calls
per iter**).

  * **BEFORE** (legacy bit-by-bit reducer): 260 ms / iter avg,
    ~65 ms per `bn_modpow_ct` call.
  * **AFTER** (Montgomery REDC via `bn256_modpow_ct`): 12.9 ms / iter
    avg, ~3.2 ms per `bn256_modpow_ct` call.
  * **Speedup: ~20x per call** (per-iter total 260 ms -> 12.9 ms).
    Slightly above R6B's headline 14x microbenchmark on
    `test_bn256_modpow_mont_speedup_ratio`; the difference is within
    sandbox-load variance.

#### Correctness verification

  * `tests/unit/test_bignum_256.nova` passes 70 checks, including the
    Mont-vs-legacy equivalence sweep on the Curve25519 prime which
    proves `bn256_modpow_ct == bn_modpow_ct` on the production
    modulus.
  * `tests/unit/test_secure_aggregation.nova` passes 170 checks --
    notably the DH commutativity test
    `test_sa_dh_two_soul_pair_mask_matches` (alice's
    `peer_pub^my_priv` equals bob's `peer_pub^my_priv` after the
    migration) and `test_secagg_two_soul_dh_sum_demo` (full end-to-
    end masked-sum cancellation with DH-derived shared secrets).
  * `tests/integration/scenario_u_secagg.sh` passes 48/48 across
    SecAgg, dropout-resilience, DH-256, and DH-2048 sub-scenarios.
  * `tests/integration/scenario_v_secure_channel.sh` passes 6/6 (PSK
    secure channel; verifies the migration does not regress the
    chacha20/poly1305 leaves it depends on transitively).

#### What stays on `bn_*`

  * `tests/unit/test_bignum.nova` (and, until A2.5,
    `tests/unit/test_secure_aggregation.nova`) still call `bn_from_hex`/`bn_zero`/`bn_modpow`/`bn_modpow_ct`
    directly to exercise the legacy primitive surface -- those tests
    are unchanged. The legacy `bn_*` API in `bignum.nova` remains
    in-tree as the equivalence anchor for `bn256_*` and as the public-
    exponent (offline) `bn_modpow` test path.
  * `src/safety/chacha20.nova` and `src/safety/poly1305.nova` do not
    use `bn_modpow_ct` (Poly1305's 130-bit prime is a separate field
    arithmetic, NOT 256-bit; the `bn256_*` 256-bit fixed width does
    not apply).
  * `src/io/transducers/noise_xk.nova` -- the Noise XK 256-bit DH was
    the other in-tree caller. That migration is **R7C's scope** and
    targets `bn2048_modpow_ct` (RFC 7919 Group 14, strength upgrade
    in addition to perf), so this audit does not touch noise_xk.

### R9F appendix — Byzantine-resilient federated aggregation (P3.10 / ADR-0056)

#### What R9F adds

A new leaf module `src/learning/byzantine_aggregation.nova` plus a
Byzantine-aware accumulator path in `federated_aggregator.nova`. The
module ships two coordinate-wise robust aggregation rules:

  * **Trimmed mean** (`byz_trimmed_mean(updates, trim_k)`):
    sort each coordinate across participants, drop the top-k and
    bottom-k extreme values, mean of the remainder. Tolerates `k`
    Byzantine participants per coordinate. Fast (O(n^2) insertion
    sort dominates; n is small in practice).
  * **Coordinate-wise median** (`byz_coordinate_median(updates)`):
    median per coordinate. Tolerates up to ~n/2 Byzantine in the
    worst case. Same per-coord cost as trimmed mean; no `trim_k`
    knob to tune.

Both algorithms work on lists of integer-vector "updates" so the same
module can serve federated rate-of-promotion aggregation today and
generic D-dim model deltas in a future round.

A `byz_aggregate(updates, strategy, trim_k)` dispatcher routes the
caller's `BYZ_NONE | BYZ_TRIMMED_MEAN | BYZ_MEDIAN` choice. The
existing `federated_aggregator.nova` gains a parallel accumulator
(`fed_acc_byz_*`) that keeps per-participant rows rather than
collapsing to a sum, and a `fed_acc_byz_aggregate(acc, strategy,
trim_k)` reducer that returns the same shape as `fed_acc_averages`.

#### The SecAgg vs Byzantine trade-off (deliberate)

SecAgg's privacy guarantee is that the coordinator sees ONLY the SUM
of all souls' contributions: per-soul values are hidden via pairwise
additive masks that cancel in aggregate. A coordinator following the
protocol literally cannot inspect a single soul's masked submission.

Byzantine-resilient aggregation does the OPPOSITE: to filter
adversarial outliers, the aggregator MUST inspect each soul's
contribution individually. The two are FUNDAMENTALLY in tension at
this layer. Two naive composition options exist:

  * **SecAgg-then-Byzantine** -- coordinator decrypts to per-soul
    values, then trims. This DEFEATS SecAgg's privacy property:
    inspecting per-soul values to filter outliers is exactly the
    capability SecAgg withholds from the coordinator.
  * **Byzantine-then-SecAgg** -- each soul filters its OWN update
    before masking. Trivially circumventable: a Byzantine soul
    simply skips the filter and masks its poisoned update directly.
    The masks cancel as designed; the poisoned value contributes to
    the sum without any defense.

R9F therefore makes Byzantine resilience a SEPARATE PRIVACY POSTURE
from SecAgg, not a layer over it. Operators pick ONE per round:

  * **SecAgg mode** (use `sa_acc_*`): privacy guarantee, no Byzantine
    defense beyond a per-soul range clamp (which an adversarial soul
    can defeat by submitting in-range but biased values).
  * **Byzantine mode** (use `fed_acc_byz_*`): per-soul plaintext
    visible to the coordinator, robust aggregation against an
    adaptive adversary up to f participants.

The advanced primitives that would close this gap — zero-knowledge
proofs of well-formedness on masked submissions, threshold-
homomorphic encryption with range proofs, or trimmed-mean computed
directly over secret shares — require months of crypto-protocol
engineering and are deliberately out of scope for P3.10. The trade-
off is surfaced here so operators choose the correct posture for
their threat model.

#### Env knobs

  * `CE_FL_BYZ_STRATEGY` -- `none` | `trimmed` | `median`. Default
    `none` (preserves P3.7's averaging behaviour). Recognised
    lowercase tokens only.
  * `CE_FL_BYZ_TRIM_K` -- integer; the number of extreme values to
    drop from EACH end per coordinate. Default `1`. A value of 0
    reduces trimmed mean to the plain mean. Excessively large values
    (`2 * trim_k >= n`) return zeros (degenerate config; caller
    should reduce `trim_k`).

#### Verification

  * `tests/unit/test_byzantine_aggregation.nova` -- 74 assertions
    covering the algorithm semantics on the canonical fixtures, the
    poisoning resilience (one 100x outlier among 5; both algorithms
    track the honest cluster), multi-dim per-coord aggregation,
    edge cases (empty / single-participant / 2-participant /
    degenerate `trim_k`), the env parsers, the dispatcher routing,
    and the `fed_acc_byz_*` integration with the federated
    accumulator.
  * `tests/integration/scenario_pp_byz_fl.sh` -- 15 assertions
    against a NOVA driver that simulates 5 souls (4 honest, 1
    Byzantine) submitting the same source rate. The bash side
    asserts that BYZ_NONE produces a poisoned aggregate
    (promo=2563, atr=2163 on a 9999-poisoned fixture where the
    honest mean is 705/205), BYZ_TRIMMED_MEAN matches the honest
    mean (promo=710, atr=210), and BYZ_MEDIAN matches the honest
    median (promo=710, atr=210). The poisoning-skew reduction is
    ~370x (NONE skew = 1858, trimmed skew = 5).
  * `tests/unit/test_secure_aggregation.nova` -- 170 assertions
    bit-identically green (the SecAgg path is untouched; the only
    edit to `secure_aggregation.nova` was a header-comment note on
    the trade-off).
  * `tests/unit/test_federated_aggregator.nova` -- 91 assertions
    bit-identically green (the FL aggregator gains the parallel
    `fed_acc_byz_*` block but the existing `fed_acc_*` path is
    unchanged).

#### Why R9F does NOT implement Krum / Bulyan

  * **Krum** -- O(n^2 * d) per round. Implementable in pure NOVA, but
    the n=5 federations CrossEngin currently runs are small enough
    that median already pins the result to the honest cluster.
    Trimmed mean is faster and gives most of the benefit at this
    scale; the additional 2x slowdown of Krum buys little.
  * **Bulyan** (Krum followed by trimmed mean) -- O(n^3) per round,
    requires n >= 4f + 3. The asymptotic robustness guarantees
    matter at the n=20+ scale; R9F's 5-soul fixture is too small
    for the guarantees to bind.

Both are tractable follow-ups when the federation scales. The current
`byz_aggregate` dispatcher is structured so a future Krum / Bulyan
addition is a one-case extension, not a re-architecture.

### R14F appendix — Ed25519 digital signatures (RFC 8032)

#### What R14F adds

The crypto stack prior to R14F covered confidentiality
(ChaCha20-Poly1305 AEAD), key agreement (Curve25519 DH-256 + RFC 7919
G14 DH-2048), authenticated channels (Noise XK mutual auth), and
Byzantine-resilient federated aggregation (SecAgg). What was missing:
a DIGITAL SIGNATURE primitive. R14F closes that gap by shipping a
pure-NOVA RFC 8032 Ed25519 implementation at
`src/safety/ed25519.nova`.

Ed25519 is the modern standard signing scheme: 32-byte private seeds,
32-byte public keys, 64-byte signatures, deterministic signing (no
per-signature nonce randomness needed), and well-analyzed. Use cases
inside CrossEngin:

  * **Snapshot attestation** — sign the snapshot hash with the
    operator's key so a future load can verify provenance.
  * **KG provenance signatures** — federation peers can sign delta
    lines so the consumer knows which peer authored them.
  * **Federation peer auth tokens** — a peer presents a signed
    challenge proving knowledge of its private key without revealing
    it (similar to JWT-style tokens but without the LLM-shaped JSON
    ceremony).

#### Algorithm shape (RFC 8032 PureEdDSA / Ed25519)

Field: p = 2^255 - 19 (same prime as Curve25519). Subgroup order: L
= 2^252 + 27742317777372353535851937790883648493. Curve: twisted
Edwards `-x^2 + y^2 = 1 + d * x^2 * y^2` with d = -121665/121666 mod
p. Base point B with known (Bx, By).

  * **Key generation** — sample 32 random seed bytes via
    `secure_random` (with the noise_xk-style nanotime+LCG fallback if
    the OS CSPRNG is unavailable); SHA-512 the seed to derive a 256-
    bit private scalar `a` (with RFC 8032 5.1.5 bit-clamping) and a
    32-byte `prefix`. Public key A = encode(a * B).
  * **Sign(message m)** —
    r = SHA-512(prefix || m) mod L;
    R = encode(r * B);
    k = SHA-512(R || A || m) mod L;
    s = (r + k * a) mod L;
    return R || s (64 bytes).
  * **Verify(message m, signature, A)** — parse R, s; recover R_pt
    and A_pt; recompute k = SHA-512(R || A || m) mod L; check
    s * B == R_pt + k * A_pt on the curve.

#### What R14F implements

A self-contained 1100-line module that ships:

  1. **SHA-512 (FIPS 180-4)** — not previously available in
     CrossEngin (noise_xk has SHA-256 but not SHA-512). 64-bit words
     are represented as `[lo32, hi32]` limb pairs to dodge NOVA's
     arithmetic right-shift on negative values (a raw 64-bit int with
     the high bit set would corrupt the FIPS-mandated unsigned
     `SHR64`/`ROTR64` operations). Two NIST KATs verified
     (SHA-512("") and SHA-512("abc")) plus a long-message KAT
     (104-byte ASCII string) and a dual-block-padding KAT (114
     bytes, forces `rem >= 112` so the second compression block
     fires).
  2. **Field arithmetic over p_25519** — originally bn256 wrappers
     (`_fe_mul` via `bn256_modmul`, a bit-serial reduction, ~90 µs and
     ~4 KB per multiply). Since A2.3a: `src/safety/field25519.nova`
     (ten limbs, in place, no allocation, ~0.6 µs per multiply), the
     same field code x25519 uses.
  3. **Edwards point arithmetic** — extended projective form
     (X:Y:Z:T) per RFC 8032 5.1.4 + Hisil et al. 2008 formulas for
     twisted Edwards a = -1. Since A2.3a `_ed_pt_add_into` and
     `_ed_pt_dbl` work in place on module scratch, and `_ed_scalar_mult`
     is a Montgomery ladder with a conditional swap (256 iterations, no
     branch on key bits). One inversion per encoding; point equality
     cross-multiplies instead of inverting.
  4. **Scalar arithmetic mod L** — `_l_mod_512` (reduce a 512-bit
     SHA-512 output mod L) and `_l_addmul` (compute `(r + k*a) mod
     L`). Uses a precomputed `2^256 mod L` constant to fold the
     high half of a 512-bit dividend into the 256-bit modular form.
  5. **Point encoding / decoding** — RFC 8032 5.1.2 / 5.1.3.
     Encoded form: 32 little-endian bytes of `y`, with the sign of
     `x` packed into the top bit of byte 31. Decoding recovers `x`
     via the standard `x = u * v^3 * (uv^7)^((p-5)/8)` sqrt trick
     (with the `sqrt(-1)` rescue branch), rejecting non-curve
     points.
  6. **Public API** — `ed25519_keygen()`, `ed25519_sign(message,
     seed, pk)`, `ed25519_verify(message, signature, pk)`, plus
     `sha512_bytes()` (exposed for caller convenience and the KAT
     verifier) and `ed25519_hex_to_bytes` / `ed25519_bytes_to_hex`
     helpers.

#### Measured performance (R14F, this dev container)

  * `ed25519_sign` on a 32-byte message: ~390-410 ms.
  * `ed25519_verify` on the canonical triple: ~750-800 ms.
  * SHA-512 of a 32-byte input: ~0.1 ms (single compression block).

  A2.3a update: sign ~4 ms / ~45 KB of heap, verify ~8 ms / ~30 KB,
  SHA-512 ~20-30 µs per block, ~3 KB per call (the padded tail and the
  output) and nothing per block (it was ~490 KB per block: a two-element
  list per 64-bit operation). Outputs are unchanged:
  `tests/unit/test_ed25519_equiv.nova` checks SHA-512, keys, signatures,
  verify results and decode / `pk_check` decisions on vectors from an
  independent Python implementation that the old code also matched.

The dominant cost is the Edwards `_ed_scalar_mult` (1 in sign, 2 in
verify); each scalar_mult does 256 doublings + ~128 adds (Mont ladder
loop body is bit-INDEPENDENT). Per-scalar_mult ~= 1920 modular mults.
Caching the Mont context for p_25519 amortizes the ~1-2 ms ctx build
across every fe_mul in the session.

The brief's expected sign latency was "~50-500 ms"; we land at ~400
ms which is the upper end of that range. Tuning headroom (a precomputed
B-table for the base-point scalar mult; using one of the well-known
double-scalar-multiplication shortcuts for verify; a true 4-bit window
in scalar_mult) is documented as future work; it would not change the
public API.

#### Constant-time / side-channel disclaimer

  * `_ed_scalar_mult` uses the Montgomery ladder (one add + one
    double per bit). Since A2.3a the ladder swaps with `fe_cswap`
    masks instead of branching on the key bit.
  * Since A2.3a the field operations are field25519's branch-free
    limb code (before: `bn256_*`, whose inner compare / subtract
    branches on operand bits). Scalars mod L still use `bn256_*`, so
    that caveat remains for `_l_mod_512` / `_l_addmul` in signing.
  * The hash-then-reduce path inside sign uses SHA-512 (data-
    dependent inner control flow over the message; this is fine —
    the message is public input to the signer) and `_l_mod_512`
    (data-dependent over the hash output, but the hash output is
    treated as the actual secret material that we're committing
    to; this is the standard RFC 8032 shape).

#### Verification

  * `tests/unit/test_ed25519.nova` — 46 assertions covering:
    SHA-512 NIST KATs (empty, "abc", 104-byte ASCII, 114-byte
    dual-block), hex codec round-trips + edge cases, RFC 8032 test
    vector #1 (empty message), RFC 8032 test vector #2 (1-byte
    message), RFC 8032 test vector #3 (2-byte message), random
    keypair generation + sign/verify round-trip, tamper detection
    on all three paths (different message, flipped signature bit,
    wrong pubkey), malformed signature/pubkey rejection, Edwards
    point edges (0 * B == identity, 1 * B == B), and sign latency
    reporting with a 30 s ceiling assertion.
  * `tests/integration/scenario_iii_ed25519.sh` — 12 assertions
    against a NOVA driver that exercises every public-API entrypoint:
    keypair generation (32-byte seed + 32-byte pubkey shape
    assertions), 64-byte signature shape, canonical verify returns
    1, three tamper-detection paths (message / signature bit /
    pubkey), and RFC 8032 TEST 1 reproduction (pubkey hex,
    signature hex, verify all match the published values). Also
    reports + asserts sign latency under 30 s.
  * All existing crypto suites pass bit-identically:
    `test_bignum_256` (70), `test_chacha20` (26), `test_poly1305`
    (9), `test_secure_aggregation` (170).

#### What R14F does NOT add

  * Ed25519ph (HashEdDSA pre-hash mode) — same primitives, trivial
    follow-up (call SHA-512 over the message first, sign the digest
    with a domain-separator prefix per RFC 8032 5.1.6). Documented as
    out of scope here; the public API is structured so an Ed25519ph
    extension is a one-function addition, not a re-architecture.
  * Ed448 / SHAKE256 — the larger curve (448 bits, ~224-bit security)
    requires `bn512_*` (not present in CrossEngin) and a SHAKE256
    Keccak primitive (also not present). Same shape; tractable
    follow-up when the federation scales beyond Ed25519's ~128-bit
    security comfort zone.
  * Batch verification — modern Ed25519 libraries amortize verify
    across N signatures via the single multi-scalar product trick
    (s_total * B == sum(R_i) + sum(k_i * A_i)); each per-sig verify
    costs ~50 ms instead of ~750 ms in the batch case. CrossEngin's
    current signing call sites verify one signature at a time, so
    the optimization buys nothing concrete right now.

