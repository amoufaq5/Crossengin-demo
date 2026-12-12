#!/usr/bin/env bash
# Scenario U -- secure aggregation (SecAgg) protocol v3n-sa (P3.8 / ADR-0055,
# A1 interim fixes), the LEGACY protocol since A2.5, plus the A2.5 protocol
# selection (SecAgg v4 is the default when CE_SECAGG_ENABLED=1).
#
# Since A2.5 v3n-sa runs only with CE_SECAGG_MODE=v3n-sa AND
# CE_SECAGG_LEGACY=1; start_coord and start_chat set both, and both sides
# print a one-line LEGACY banner. The DH key-agreement modes (CE_SECAGG_DH,
# CE_SECAGG_DH_2048, CE_SECAGG_ALLOW_WEAK_DH; the old U.dh / U.dh2048
# stages) were removed.
#
# Souls join a SecAgg-mode federated coordinator, mask their stats with
# pairwise masks and the coordinator publishes only the SUM. v3n-sa:
#   - SECAGG_PEER carries the peer id only; the pair token stays local.
#   - every soul sends a fresh SECAGG_NONCE that enters the mask KDF; the
#     coordinator relays the other souls' nonces and always ends with ACK 0.
#   - the coordinator persists its SecAgg round counter in the run dir.
#   - reconciliation is off by default: a dropout aborts the round.
#
# Sub-scenarios (each with its own fresh CE_RUN_DIR under one mktemp dir):
#   U         two chat souls, token mode; coordinator wire log
#             (CE_FED_WIRE_LOG) shows no token anywhere, token-free
#             SECAGG_PEER, nonces sent + relayed, ACK 0; sums cancel;
#             the LEGACY banner on both sides.
#   U.select  A2.5 selection, chat and coordinator: v3n-sa without
#             CE_SECAGG_LEGACY=1 is refused (legacy, weaker), as is
#             CE_SECAGG_LEGACY=1 without v3n-sa and an unknown mode; each
#             removed DH variable is refused (also with the legacy flags);
#             CE_SECAGG_ENABLED=1 with no mode and no v4 setup is refused
#             naming CE_SECAGG_ROSTER / CE_SECAGG_ID_KEY / CE_SECAGG_V4_TAGS
#             and scripts/secagg_keygen.sh -- never a v3n-sa or v1 fallback.
#   U.parity  scripts/secagg_smoke_soul.py --selftest / --print-mask match
#             the fixed KDF vector pinned in test_secure_aggregation.nova.
#   U.leave   FED_LEAVE after a masked stat counts as a dropout (correct
#             reconciled sum with a second dropout).
#   U.round   the round counter persists: a second coordinator run in the
#             same run dir opens round 2; a corrupt, overflowing or
#             symlinked counter is fatal; a second coordinator on the same
#             run dir is refused (flock).
#   U.replay  two sessions with the same round id, tokens and values:
#             nonces and FED_STAT_MASKED shares differ, both sums correct.
#   U.r0      dropout with default env -> round ABORTED, no FED_DROPOUT,
#             no sum.
#   U.r1      coordinator allows recon but the survivors do not -> they
#             refuse, nothing reconciled, no sum.
#   U.r       dropout with CE_SECAGG_ALLOW_RECON=1 everywhere -> reconciled
#             sum of the survivors.
#   U.peerset handshake refusals: old HELLO, 3-field SECAGG_PEER, no nonce,
#             no peers, a FED_DH_PUBLIC line (DH mode removed), duplicate
#             soul id, CE_FED_SOULS=1.
#   U.v4default  CE_SECAGG_ENABLED=1 with CE_SECAGG_MODE unset and a roster
#             (scripts/secagg_keygen.sh): the coordinator and two chat souls
#             run SecAgg v4 (protocol v4-sa3) with a Python soul
#             (scripts/sa4_ref.py) and the round completes.
#
# Env: CE_IT_STRICT=1 (CI) turns every environment SKIP (socket bind
# denied, python3 or openssl missing) into a FAIL, so a broken environment
# cannot report green.
#
# KNOWN LIMITATIONS: accept_conn is blocking; every stage has a hard
# deadline and force-kills stragglers.

. "$(dirname "$0")/_lib.sh"

PASS=0; FAIL=0
STRICT="${CE_IT_STRICT:-0}"

it_section "scenario U: secure aggregation v3n-sa, legacy (ADR-0055 / A1 / A2.5)"

COORD_BIN="$REPO_ROOT/bin/crossengin-fed-coordinator"
CHAT_BIN="$REPO_ROOT/bin/crossengin-chat"
SOUL_HELPER="$REPO_ROOT/scripts/secagg_smoke_soul.py"
REF="$REPO_ROOT/scripts/sa4_ref.py"
KG="$REPO_ROOT/scripts/secagg_keygen.sh"

if [ ! -x "$COORD_BIN" ] || [ ! -x "$CHAT_BIN" ]; then
    printf "  ${C_RED}ERROR${C_RST}: %s or %s missing. Run: make install\n" \
        "$COORD_BIN" "$CHAT_BIN" >&2
    FAIL=$((FAIL+1))
    summary "scenario_u_secagg"
    exit $?
fi

SCEN_TMP="$(mktemp -d)"
chmod 700 "$SCEN_TMP"
PIDS=()
cleanup() {
    local p
    for p in "${PIDS[@]}"; do pkill -9 -P "$p" 2>/dev/null; kill -9 "$p" 2>/dev/null; done
    rm -rf "$SCEN_TMP"
}
trap cleanup EXIT

# An environment SKIP: never a PASS; a FAIL under CE_IT_STRICT=1.
skip() {
    if [ "$STRICT" = "1" ]; then
        FAIL=$((FAIL+1))
        printf "  ${C_RED}FAIL${C_RST}  (strict) SKIP not allowed: %s\n" "$1"
    else
        printf "  ${C_YEL}SKIP${C_RST}  %s\n" "$1"
    fi
}

finish() { summary "scenario_u_secagg"; exit $?; }

# wait_all <deadline_s> <pid>... ; force-kills on deadline, returns 1 then.
wait_all() {
    local deadline="$1"; shift
    local elapsed=0 alive p
    while [ "$elapsed" -lt "$deadline" ]; do
        alive=0
        for p in "$@"; do kill -0 "$p" 2>/dev/null && alive=1; done
        [ "$alive" -eq 0 ] && break
        sleep 1
        elapsed=$((elapsed + 1))
    done
    local rc=0
    if [ "$elapsed" -ge "$deadline" ]; then
        # A hang is a failure (a coordinator or soul that never exits must
        # not pass just because its earlier output looked right).
        FAIL=$((FAIL+1))
        printf "  ${C_RED}FAIL${C_RST}  process(es) hung past %ss, force-killed\n" "$deadline"
        for p in "$@"; do kill -9 "$p" 2>/dev/null; done
        rc=1
    fi
    for p in "$@"; do wait "$p" 2>/dev/null; done
    return $rc
}

# Per-stage files: $SCEN_TMP/<stage>/{run,coord.out,wire.log,...}
stage_dir() { mkdir -p "$SCEN_TMP/$1/run"; chmod 700 "$SCEN_TMP/$1" "$SCEN_TMP/$1/run"; echo "$SCEN_TMP/$1"; }

# start_coord <stage_dir> <port> <souls> [ENV=VAL ...] -> sets COORD_PID.
# The run dir (round counter) is <stage_dir>/run unless RUN_DIR overrides.
start_coord() {
    local d="$1" port="$2" souls="$3"; shift 3
    local run="${RUN_DIR:-$d/run}"
    (
        export CE_RUN_DIR="$run"
        export CE_FED_PORT="$port"
        export CE_FED_BIND="127.0.0.1"
        export CE_FED_SOULS="$souls"
        export CE_FED_MAX_ROUNDS=1
        export CE_SECAGG_ENABLED=1 CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=1
        export CE_FED_WIRE_LOG="$d/wire.log"
        for kv in "$@"; do export "$kv"; done
        "$COORD_BIN" >>"$d/coord.out" 2>&1
        echo "coord-exit=$?" >>"$d/coord.out"
    ) &
    COORD_PID=$!
    PIDS+=("$COORD_PID")
}

# Returns 1 (and SKIPs) when the coordinator could not bind.
bind_ok() {
    local d="$1" what="$2"
    local i=0
    while [ $i -lt 20 ]; do
        grep -q "fed-coord: listening\|ERROR cannot bind\|FATAL" "$d/coord.out" 2>/dev/null && break
        sleep 0.25; i=$((i+1))
    done
    if grep -q "ERROR cannot bind / listen" "$d/coord.out" 2>/dev/null; then
        skip "socket bind denied by sandbox -- $what skipped"
        return 1
    fi
    return 0
}

# py_soul <outfile> [args...] -> sets PY_PID (python soul in background).
py_soul() {
    local out="$1"; shift
    python3 -I "$SOUL_HELPER" --host 127.0.0.1 "$@" >"$out" 2>&1 &
    PY_PID=$!
    PIDS+=("$PY_PID")
}

sums_plausible() {
    echo "$1" | grep -oE "sum_promo=-?[0-9]+ sum_atr=-?[0-9]+" \
        | awk -F'[= ]' '{ if ($2 < 0 || $2 > 2000 || $4 < 0 || $4 > 2000) print }' | wc -l
}

SHARED_TOKEN="ce-secagg-shared-token-u1"
SHARED_TOKEN2="ce-secagg-shared-token-u2"
PORT_BASE=$(( 32000 + (RANDOM % 900) * 4 ))
NEXT_PORT=$PORT_BASE
# Call as a plain command (not in $(...)), then read $NEXT_PORT.
next_port() { NEXT_PORT=$((NEXT_PORT + 1)); }

# chat_input <port> <second-topic>
chat_input() {
    printf '/teach widget\n/teach %s\n/cap grant network_send\n/fed_join 127.0.0.1:%s\n/fed_leave\n/quit\n' "$2" "$1"
}

# start_chat <stage_dir> <soul> <peer> <port> <topic> [ENV=VAL ...] -> CHAT_PID
start_chat() {
    local d="$1" soul="$2" peer="$3" port="$4" topic="$5"; shift 5
    local input; input="$(chat_input "$port" "$topic")"
    (
        export CE_RUN_DIR="$d/run_$soul"
        mkdir -p "$CE_RUN_DIR"; chmod 700 "$CE_RUN_DIR"
        export CE_SECAGG_ENABLED=1 CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=1
        export CE_SECAGG_PEERS="$peer"
        export CE_SESSION_ID="$soul"
        export CE_FED_SOUL_ID="$soul"
        export CE_SNAP_PATH="$d/$soul.snap"
        export CE_DLOG_PATH="$d/$soul.dlog"
        for kv in "$@"; do export "$kv"; done
        echo "$input" | "$CHAT_BIN" >"$d/chat_$soul.out" 2>&1
    ) &
    CHAT_PID=$!
    PIDS+=("$CHAT_PID")
}

HAVE_PY=1
if [ ! -x "$SOUL_HELPER" ] || ! command -v python3 >/dev/null 2>&1; then HAVE_PY=0; fi

# ===========================================================================
# U: two chat souls, token mode, coordinator wire log.
# ===========================================================================
D=$(stage_dir u)
next_port; PORT=$NEXT_PORT
start_coord "$D" "$PORT" 2
CP=$COORD_PID
if bind_ok "$D" "SecAgg scenario"; then
    start_chat "$D" alice bob "$PORT" gadget "CE_FED_TOKEN_bob=$SHARED_TOKEN"
    CA=$CHAT_PID
    sleep 1
    start_chat "$D" bob alice "$PORT" sprocket "CE_FED_TOKEN_alice=$SHARED_TOKEN"
    CB=$CHAT_PID
    wait_all 30 "$CP" "$CA" "$CB"
    COORD_TXT=$(cat "$D/coord.out" 2>/dev/null || true)
    CHAT_A_TXT=$(cat "$D/chat_alice.out" 2>/dev/null || true)
    CHAT_B_TXT=$(cat "$D/chat_bob.out" 2>/dev/null || true)
    WIRE=$(cat "$D/wire.log" 2>/dev/null || true)

    assert_match "$COORD_TXT" "mode=v3n-sa \\(SecAgg; recon=off\\)" \
        "coordinator started in SecAgg v3n-sa mode, reconciliation off by default"
    assert_match "$COORD_TXT" "round-deadline-ms=5000" \
        "coordinator reports default 5000 ms round deadline"
    assert_eq "$(grep -c '^fed-coord: \[SECAGG\] LEGACY protocol v3n-sa (CE_SECAGG_LEGACY=1): weaker than the default SecAgg v4' "$D/coord.out")" "1" \
        "coordinator printed the one-line legacy banner once"
    assert_match "$COORD_TXT" "fed-coord: SECAGG JOIN soul=alice peers=1" "coordinator joined alice"
    assert_match "$COORD_TXT" "fed-coord: SECAGG JOIN soul=bob peers=1" "coordinator joined bob"
    assert_match "$COORD_TXT" "relayed 2 SECAGG_NONCE line\\(s\\); ACK 0 sent to 2 soul" \
        "coordinator relayed both nonces and ended the relay with ACK 0"
    assert_match "$COORD_TXT" "round-counter=1 persisted" "coordinator persisted round 1 before opening it"
    assert_match "$COORD_TXT" "opening round 1" "coordinator opened round 1"
    assert_match "$COORD_TXT" "MASKED_STAT soul=.*masked-value-opaque" \
        "coordinator received masked stat lines"
    assert_match "$COORD_TXT" "\\[SECAGG\\] AGGREGATE_SUM round=1" \
        "coordinator broadcast a SUM aggregate (not avg)"
    assert_eq "$(sums_plausible "$COORD_TXT")" "0" "all SecAgg sums are plausible (masks cancelled)"
    assert_nomatch "$COORD_TXT" "fed-coord: STAT soul=.*promo=" \
        "coordinator did NOT log v1 raw-promo STAT lines"
    assert_nomatch "$COORD_TXT" "fed-coord: AGGREGATE round=1 tag=.*avg_promo=" \
        "coordinator did NOT log v1 AVG aggregate lines"
    # Wire log: what actually crossed the coordinator's sockets.
    assert_match "$WIRE" "C>S SECAGG_HELLO ce-fed v3n-sa$" "wire: souls sent the v3n-sa HELLO"
    assert_match "$WIRE" "S>C OK ce-fed v3n-sa protocol accepted$" "wire: exact v3n-sa OK reply"
    assert_match "$WIRE" "C>S SECAGG_PEER bob$" "wire: alice's SECAGG_PEER carries the id only"
    assert_match "$WIRE" "C>S SECAGG_PEER alice$" "wire: bob's SECAGG_PEER carries the id only"
    assert_nomatch "$WIRE" "SECAGG_PEER [^ ]+ [^ ]+" "wire: no 3-field (token-carrying) SECAGG_PEER"
    assert_nomatch "$WIRE" "$SHARED_TOKEN" "wire: the pair token never appears on the wire"
    assert_nomatch "$COORD_TXT$CHAT_A_TXT$CHAT_B_TXT" "$SHARED_TOKEN" \
        "the pair token appears in no coordinator or chat log"
    assert_match "$WIRE" "C>S SECAGG_NONCE alice [0-9a-f]{32}$" "wire: alice sent a 32-hex nonce"
    assert_match "$WIRE" "C>S SECAGG_NONCE bob [0-9a-f]{32}$" "wire: bob sent a 32-hex nonce"
    BOB_NONCE=$(echo "$WIRE" | sed -n 's/.*C>S SECAGG_NONCE bob \([0-9a-f]*\)$/\1/p' | head -1)
    assert_match "$WIRE" "S>C SECAGG_NONCE bob ${BOB_NONCE:-MISSING}$" \
        "wire: bob's nonce was relayed unchanged (to alice)"
    assert_eq "$(echo "$WIRE" | grep -c 'S>C ACK 0$')" "2" "wire: ACK 0 ended the relay for both souls"
    assert_match "$WIRE" "S>C FED_ROUND 1 " "wire: FED_ROUND 1 broadcast"
    if [ -f "$D/wire.log" ]; then
        assert_eq "$(stat -c %a "$D/wire.log")" "600" "wire log is mode 0600"
    else
        assert_eq "missing" "present" "wire log written"
    fi
    assert_eq "$(cat "$D/run/crossengin_fed_secagg_round" 2>/dev/null)" "1" "round counter file holds 1"
    assert_eq "$(stat -c %a "$D/run/crossengin_fed_secagg_round" 2>/dev/null)" "600" "round counter file is mode 0600"
    # Chat-side invariants.
    assert_match "$CHAT_A_TXT" "as soul=alice" "alice chat used soul id alice"
    assert_match "$CHAT_B_TXT" "as soul=bob" "bob chat used soul id bob"
    assert_match "$CHAT_A_TXT" "fed_join: \\[SECAGG\\] enabled .v3n-sa" "alice chat entered SecAgg v3n-sa mode"
    assert_match "$CHAT_A_TXT" "fed_join: \\[SECAGG\\] LEGACY protocol v3n-sa \\(CE_SECAGG_LEGACY=1\\): weaker than the default SecAgg v4" \
        "alice chat printed the legacy banner"
    assert_match "$CHAT_B_TXT" "fed_join: \\[SECAGG\\] LEGACY protocol v3n-sa \\(CE_SECAGG_LEGACY=1\\)" \
        "bob chat printed the legacy banner"
    assert_match "$CHAT_A_TXT" "HELLO ce-fed v3n-sa \\+ FED_JOIN exchange complete, peers=1 nonces=1 recon=0" \
        "alice chat completed the v3n-sa handshake with bob's nonce"
    assert_match "$CHAT_B_TXT" "HELLO ce-fed v3n-sa \\+ FED_JOIN exchange complete, peers=1 nonces=1 recon=0" \
        "bob chat completed the v3n-sa handshake with alice's nonce"
    assert_match "$CHAT_A_TXT" "fed: \\[SECAGG\\] round 1 complete" "alice chat completed round 1"
    assert_match "$CHAT_B_TXT" "fed: \\[SECAGG\\] round 1 complete" "bob chat completed round 1"
fi

# ===========================================================================
# U.select: A2.5 protocol selection (no round; nothing may dial or listen).
# ===========================================================================
it_section "scenario U.select: v4 by default, v3n-sa only with CE_SECAGG_LEGACY=1, DH removed"
mkdir -p "$SCEN_TMP/sel"; chmod 700 "$SCEN_TMP/sel"
next_port; SEL_PORT=$NEXT_PORT
# sel_chat <name> [ENV=VAL ...] -> output of one /fed_join (no coordinator;
# CE_SECAGG_ENABLED=1 and a complete v3n-sa peer setup, no mode, no flag).
sel_chat() {
    local name="$1"; shift
    ( export CE_RUN_DIR="$SCEN_TMP/sel/run_$name"; mkdir -p "$CE_RUN_DIR"; chmod 700 "$CE_RUN_DIR"
      export CE_SECAGG_ENABLED=1 CE_SECAGG_PEERS=bob CE_FED_TOKEN_bob=tok CE_SESSION_ID=alice CE_FED_SOUL_ID=alice
      export CE_SNAP_PATH="$SCEN_TMP/sel/$name.snap" CE_DLOG_PATH="$SCEN_TMP/sel/$name.dlog"
      for kv in "$@"; do export "$kv"; done
      printf '/cap grant network_send\n/fed_join 127.0.0.1:%s\n/quit\n' "$SEL_PORT" | timeout 60 "$CHAT_BIN" 2>&1 )
}
# sel_coord [ENV=VAL ...] -> output of a coordinator start (CE_SECAGG_ENABLED=1,
# no mode, no flag); a coordinator that does not refuse is killed after 20 s.
sel_coord() {
    ( export CE_RUN_DIR="$SCEN_TMP/sel/run_coord" CE_FED_PORT="$SEL_PORT" CE_FED_BIND=127.0.0.1
      export CE_FED_SOULS=2 CE_FED_MAX_ROUNDS=1 CE_SECAGG_ENABLED=1
      mkdir -p "$CE_RUN_DIR"; chmod 700 "$CE_RUN_DIR"
      for kv in "$@"; do export "$kv"; done
      timeout 20 "$COORD_BIN" 2>&1; echo "coord-exit=$?" )
}
# (a) v3n-sa without the legacy flag is refused on both sides.
OUT=$(sel_chat a1 CE_SECAGG_MODE=v3n-sa)
assert_match "$OUT" "fed_join: \\[SECAGG\\] refusing: CE_SECAGG_MODE=v3n-sa is the legacy protocol, weaker than the default SecAgg v4" \
    "chat: v3n-sa without CE_SECAGG_LEGACY=1 refused (legacy, weaker)"
assert_match "$OUT" "set CE_SECAGG_LEGACY=1 to run it anyway" "chat: the refusal names the legacy flag"
assert_nomatch "$OUT" "dialing|enabled \\(" "chat: refused before dialing"
OUT=$(sel_chat a2 CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=yes)
assert_match "$OUT" "refusing: CE_SECAGG_MODE=v3n-sa is the legacy protocol" "chat: CE_SECAGG_LEGACY must be exactly 1"
OUT=$(sel_coord CE_SECAGG_MODE=v3n-sa)
assert_match "$OUT" "fed-coord: \\[SECAGG\\] REFUSE: CE_SECAGG_MODE=v3n-sa is the legacy protocol, weaker than the default SecAgg v4" \
    "coordinator: v3n-sa without CE_SECAGG_LEGACY=1 refused (legacy, weaker)"
assert_match "$OUT" "coord-exit=1" "coordinator: exits 1"
assert_nomatch "$OUT" "listening|starting on port" "coordinator: refused before listening"
OUT=$(sel_chat a3 CE_SECAGG_LEGACY=1)
assert_match "$OUT" "fed_join: \\[SECAGG\\] refusing: CE_SECAGG_LEGACY=1 applies only to CE_SECAGG_MODE=v3n-sa" \
    "chat: the legacy flag without CE_SECAGG_MODE=v3n-sa refused"
OUT=$(sel_coord CE_SECAGG_LEGACY=1)
assert_match "$OUT" "fed-coord: \\[SECAGG\\] REFUSE: CE_SECAGG_LEGACY=1 applies only to CE_SECAGG_MODE=v3n-sa" \
    "coordinator: the legacy flag without CE_SECAGG_MODE=v3n-sa refused"
OUT=$(sel_coord CE_SECAGG_MODE=v2-sa-dh)
assert_match "$OUT" "REFUSE: CE_SECAGG_MODE must be v4 \\(the default\\) or v3n-sa \\(legacy, with CE_SECAGG_LEGACY=1\\)" \
    "coordinator: an unknown (or removed) mode name refused"
# (b) every variable of the removed DH modes is refused, with the legacy
# flags (where they used to work) and with the v4 default.
for v in CE_SECAGG_DH CE_SECAGG_DH_2048 CE_SECAGG_ALLOW_WEAK_DH; do
    OUT=$(sel_chat "b_$v" CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=1 "$v=1")
    assert_match "$OUT" "fed_join: \\[SECAGG\\] refusing: $v was removed \\(A2.5\\): the DH key-agreement modes are gone" \
        "chat (legacy flags): $v refused, the mode was removed"
    assert_nomatch "$OUT" "dialing|LEGACY protocol" "chat (legacy flags): $v refused before the banner and dialing"
    OUT=$(sel_chat "bv4_$v" "$v=1")
    assert_match "$OUT" "refusing: $v was removed \\(A2.5\\)" "chat (v4 default): $v refused"
    OUT=$(sel_coord CE_SECAGG_MODE=v3n-sa CE_SECAGG_LEGACY=1 "$v=1")
    assert_match "$OUT" "fed-coord: \\[SECAGG\\] REFUSE: $v was removed \\(A2.5\\): the DH key-agreement modes are gone" \
        "coordinator (legacy flags): $v refused, the mode was removed"
    assert_match "$OUT" "coord-exit=1" "coordinator (legacy flags): $v -> exit 1"
    OUT=$(sel_coord "$v=1")
    assert_match "$OUT" "REFUSE: $v was removed \\(A2.5\\)" "coordinator (v4 default): $v refused"
done
# (c) CE_SECAGG_ENABLED=1 and no mode selects v4: without a v4 setup it is
# refused by name (the v3n-sa peers and token set here are not used).
OUT=$(sel_chat c1)
assert_match "$OUT" "fed_join: \\[SA4\\] refusing: CE_SECAGG_ROSTER is not set, CE_SECAGG_ID_KEY is not set, CE_SECAGG_V4_TAGS is not set; SecAgg v4 is the default SecAgg protocol" \
    "chat: no mode -> v4, refused naming the unset roster, identity key and tags"
assert_match "$OUT" "scripts/secagg_keygen.sh" "chat: the refusal says how to make the keys"
assert_nomatch "$OUT" "dialing|enabled \\(|LEGACY" "chat: no fallback to v3n-sa or v1 (nothing dialed)"
OUT=$(sel_coord)
assert_match "$OUT" "fed-coord: \\[SA4\\] REFUSE: CE_SECAGG_ROSTER is not set, CE_SECAGG_V4_TAGS is not set; SecAgg v4 is the default SecAgg protocol" \
    "coordinator: no mode -> v4, refused naming the unset roster and tags"
assert_match "$OUT" "scripts/secagg_keygen.sh" "coordinator: the refusal says how to make the keys"
assert_match "$OUT" "coord-exit=1" "coordinator: exits 1"
assert_nomatch "$OUT" "listening|mode=v3n-sa|mode=v1" "coordinator: no fallback to v3n-sa or v1"
OUT=$(sel_coord CE_SECAGG_MODE=v4 CE_SECAGG_ROSTER="$SCEN_TMP/sel/none" CE_SECAGG_V4_TAGS=)
assert_match "$OUT" "REFUSE: CE_SECAGG_V4_TAGS is empty; SecAgg v4" "coordinator: explicit v4 with empty tags refused by name"
# CE_SECAGG_ENABLED unset: unchanged (plain v1 even with CE_SECAGG_MODE=v3n-sa).
OUT=$(sel_chat v1 CE_SECAGG_ENABLED= CE_SECAGG_MODE=v3n-sa)
assert_match "$OUT" "fed_join: dialing 127.0.0.1:$SEL_PORT as soul=alice" "chat: CE_SECAGG_ENABLED unset still joins plain v1"
assert_nomatch "$OUT" "SECAGG|SA4" "chat: CE_SECAGG_ENABLED unset prints no SecAgg line"

# ===========================================================================
# Python-soul stages.
# ===========================================================================
if [ "$HAVE_PY" -ne 1 ]; then
    skip "python3 or $SOUL_HELPER unavailable -- Python-soul stages skipped"
    finish
fi

it_section "scenario U.parity: Python mirror of the v3n-sa mask KDF"
PAR=$(python3 -I "$SOUL_HELPER" --selftest 2>&1)
assert_match "$PAR" "selftest parity .* OK$" "secagg_smoke_soul.py --selftest (fixed vector, symmetry, nonce sensitivity)"
PM=$(python3 -I "$SOUL_HELPER" --print-mask --soul-id alice --peer bob --token tok-ab \
    --nonce 00000000000000000000000000000001 --peer-nonce 00000000000000000000000000000002 \
    --round 1 --dim 0 --tag topic:test 2>&1)
assert_eq "$PM" "4135031036" "Python mask == the vector pinned in test_secure_aggregation.nova"

# py_pair_session <stage_dir> <port> -> alice(100,50) + bob(30,20)
py_pair_session() {
    local d="$1" port="$2"
    start_coord "$d" "$port" 2
    local cp=$COORD_PID
    bind_ok "$d" "Python pair session" || return 1
    py_soul "$d/alice.out" --soul-id alice --peer bob --token "$SHARED_TOKEN2" --port "$port" \
        --x-promo 100 --x-atr 50 --wire-log "$d/alice.wire"
    local pa=$PY_PID
    sleep 0.5
    py_soul "$d/bob.out" --soul-id bob --peer alice --token "$SHARED_TOKEN2" --port "$port" \
        --x-promo 30 --x-atr 20 --wire-log "$d/bob.wire"
    local pb=$PY_PID
    wait_all 25 "$cp" "$pa" "$pb"
    return 0
}

# ---------------------------------------------------------------------------
it_section "scenario U.round: persisted SecAgg round counter"
D=$(stage_dir round)
next_port
if RUN_DIR="$D/run" py_pair_session "$D" "$NEXT_PORT"; then
    T1=$(cat "$D/coord.out")
    assert_match "$T1" "opening round 1 " "first coordinator run opens round 1"
    assert_eq "$(cat "$D/run/crossengin_fed_secagg_round" 2>/dev/null)" "1" "counter holds 1 after the first run"
    : >"$D/coord.out"; : >"$D/wire.log"
    next_port
    RUN_DIR="$D/run" py_pair_session "$D" "$NEXT_PORT"
    T2=$(cat "$D/coord.out")
    W2=$(cat "$D/wire.log" 2>/dev/null || true)
    assert_match "$T2" "opening round 2 " "second coordinator process continues at round 2"
    assert_match "$W2" "S>C FED_ROUND 2 " "wire: FED_ROUND 2 broadcast"
    assert_match "$W2" "C>S FED_STAT_MASKED 2 topic:test " "Python soul parsed the round id from FED_ROUND"
    assert_match "$T2" "AGGREGATE_SUM round=2 tag=topic:test sum_promo=130 sum_atr=70 n_part=2" \
        "round-2 sum is correct"
    assert_eq "$(cat "$D/run/crossengin_fed_secagg_round" 2>/dev/null)" "2" "counter holds 2 after the second run"
    assert_nomatch "$W2" "$SHARED_TOKEN2" "wire: no token on the wire (Python souls)"
    # A corrupt counter is fatal (fail closed, never reset to round 1).
    printf 'garbage\n' >"$D/run/crossengin_fed_secagg_round"
    D3=$(stage_dir round_corrupt)
    next_port
    RUN_DIR="$D/run" start_coord "$D3" "$NEXT_PORT" 2
    wait_all 10 "$COORD_PID"
    TC=$(cat "$D3/coord.out")
    assert_match "$TC" "FATAL SecAgg round counter .* corrupt" "corrupt round counter is refused"
    assert_match "$TC" "coord-exit=70" "coordinator exits 70 on a corrupt counter"
    assert_nomatch "$TC" "opening round" "no round opened with a corrupt counter"
    # A counter too large for a NOVA int is fatal (it would wrap backwards).
    D4=$(stage_dir round_overflow)
    printf '9223372036854775807\n' >"$D4/run/crossengin_fed_secagg_round"
    next_port
    start_coord "$D4" "$NEXT_PORT" 2
    wait_all 10 "$COORD_PID"
    TO=$(cat "$D4/coord.out")
    assert_match "$TO" "FATAL SecAgg round counter .* out of range" "overflowing counter is refused"
    assert_match "$TO" "coord-exit=70" "coordinator exits 70 on an overflowing counter"
    # A symlink at the counter path is fatal, not "missing" (ELOOP), so the
    # counter cannot be silently reset to round 1.
    D5=$(stage_dir round_symlink)
    printf '5\n' >"$D5/target"
    ln -s "$D5/target" "$D5/run/crossengin_fed_secagg_round"
    next_port
    start_coord "$D5" "$NEXT_PORT" 2
    wait_all 10 "$COORD_PID"
    TS=$(cat "$D5/coord.out")
    assert_match "$TS" "FATAL cannot open SecAgg round counter .*errno 40" "symlinked counter is refused (ELOOP)"
    assert_match "$TS" "coord-exit=70" "coordinator exits 70 on a symlinked counter"
    # One coordinator per run dir: a second one on the same run dir refuses
    # to start while the first holds the lock.
    D6=$(stage_dir round_lock)
    next_port
    start_coord "$D6" "$NEXT_PORT" 2
    FIRST_PID=$COORD_PID
    sleep 1
    D7=$(stage_dir round_lock2)
    next_port
    RUN_DIR="$D6/run" start_coord "$D7" "$NEXT_PORT" 2
    wait_all 10 "$COORD_PID"
    TL=$(cat "$D7/coord.out")
    assert_match "$TL" "FATAL another coordinator is using this run dir" "second coordinator on one run dir is refused"
    assert_match "$TL" "coord-exit=70" "second coordinator exits 70"
    # FIRST_PID is the wrapper subshell; stop the coordinator it started too.
    pkill -P "$FIRST_PID" 2>/dev/null
    kill "$FIRST_PID" 2>/dev/null; wait "$FIRST_PID" 2>/dev/null
fi

# ---------------------------------------------------------------------------
it_section "scenario U.replay: same round id in two sessions -> different shares"
DA=$(stage_dir replay_a)
DB=$(stage_dir replay_b)
next_port; PORT_A=$NEXT_PORT
next_port; PORT_B=$NEXT_PORT
if py_pair_session "$DA" "$PORT_A" && py_pair_session "$DB" "$PORT_B"; then
    TA=$(cat "$DA/coord.out"); TB=$(cat "$DB/coord.out")
    assert_match "$TA" "opening round 1 " "session A opened round 1 (fresh run dir)"
    assert_match "$TB" "opening round 1 " "session B opened round 1 too (counter reset: worst case)"
    NA=$(grep -oE "^> SECAGG_NONCE alice [0-9a-f]{32}" "$DA/alice.wire" | head -1)
    NB=$(grep -oE "^> SECAGG_NONCE alice [0-9a-f]{32}" "$DB/alice.wire" | head -1)
    SA=$(grep -oE "^> FED_STAT_MASKED 1 topic:test [0-9]+ [0-9]+" "$DA/alice.wire" | head -1)
    SB=$(grep -oE "^> FED_STAT_MASKED 1 topic:test [0-9]+ [0-9]+" "$DB/alice.wire" | head -1)
    assert_match "$SA" "FED_STAT_MASKED 1" "session A: alice's share captured"
    assert_match "$SB" "FED_STAT_MASKED 1" "session B: alice's share captured"
    if [ -n "$SA" ] && [ "$SA" != "$SB" ]; then R=differ; else R=same; fi
    assert_eq "$R" "differ" "replayed round id: alice's masked shares differ between sessions"
    if [ -n "$NA" ] && [ "$NA" != "$NB" ]; then R=differ; else R=same; fi
    assert_eq "$R" "differ" "each session used a fresh nonce"
    assert_match "$TA" "AGGREGATE_SUM round=1 tag=topic:test sum_promo=130 sum_atr=70 n_part=2" "session A sum correct"
    assert_match "$TB" "AGGREGATE_SUM round=1 tag=topic:test sum_promo=130 sum_atr=70 n_part=2" "session B sum correct"
fi

# py_dropout_session <stage_dir> <port> <soul-recon 0|1> [coord ENV=VAL ...]
# alice(100,50) + carol(30,20) survive; bob drops after the relay.
py_dropout_session() {
    local d="$1" port="$2" srecon="$3"; shift 3
    start_coord "$d" "$port" 3 "$@"
    local cp=$COORD_PID
    bind_ok "$d" "dropout session" || return 1
    local env_recon=""
    [ "$srecon" = "1" ] && env_recon="CE_SECAGG_ALLOW_RECON=1"
    env $env_recon python3 -I "$SOUL_HELPER" --host 127.0.0.1 --mode survivor --soul-id alice \
        --peer bob,carol --token "$SHARED_TOKEN2" --port "$port" --x-promo 100 --x-atr 50 \
        --wire-log "$d/alice.wire" >"$d/alice.out" 2>&1 &
    local pa=$!; PIDS+=("$pa")
    env $env_recon python3 -I "$SOUL_HELPER" --host 127.0.0.1 --mode survivor --soul-id carol \
        --peer alice,bob --token "$SHARED_TOKEN2" --port "$port" --x-promo 30 --x-atr 20 \
        --wire-log "$d/carol.wire" >"$d/carol.out" 2>&1 &
    local pc=$!; PIDS+=("$pc")
    sleep 1
    py_soul "$d/bob.out" --mode dropout --soul-id bob --peer alice,carol --token "$SHARED_TOKEN2" --port "$port"
    local pb=$PY_PID
    wait_all 25 "$cp" "$pa" "$pc" "$pb"
    return 0
}

# ---------------------------------------------------------------------------
it_section "scenario U.r0: dropout with default env -> round aborted"
D=$(stage_dir r0)
next_port
if py_dropout_session "$D" "$NEXT_PORT" 0; then
    T=$(cat "$D/coord.out"); W=$(cat "$D/wire.log" 2>/dev/null || true)
    assert_match "$T" "mode=v3n-sa \\(SecAgg; recon=off\\)" "coordinator: reconciliation off"
    assert_match "$T" "fed-coord: DROPOUT soul=bob" "coordinator detected bob's dropout"
    assert_match "$T" "round 1 ABORTED: dropped=bob; reconciliation disabled" "round aborted (no reconciliation)"
    assert_nomatch "$W" "FED_DROPOUT" "wire: no FED_DROPOUT sent"
    assert_nomatch "$W" "FED_AGGREGATE_SUM" "wire: no sum published"
    assert_nomatch "$T" "AGGREGATE_SUM" "coordinator log: no sum"
    assert_match "$W" "S>C BYE$" "wire: session ended with BYE"
    assert_match "$(cat "$D/alice.out" "$D/carol.out")" "BYE before FED_AGGREGATE_SUM: round aborted" \
        "survivors saw the abort"
fi

# ---------------------------------------------------------------------------
it_section "scenario U.r1: coordinator allows recon, survivors refuse it"
D=$(stage_dir r1)
next_port
if py_dropout_session "$D" "$NEXT_PORT" 0 CE_SECAGG_ALLOW_RECON=1; then
    T=$(cat "$D/coord.out"); W=$(cat "$D/wire.log" 2>/dev/null || true)
    assert_match "$T" "recon=on" "coordinator: reconciliation on"
    assert_match "$W" "S>C FED_DROPOUT 1 bob$" "wire: FED_DROPOUT broadcast"
    S=$(cat "$D/alice.out" "$D/carol.out")
    assert_eq "$(echo "$S" | grep -c 'refusing reconciliation (CE_SECAGG_ALLOW_RECON not set)')" "2" \
        "both survivors refused reconciliation"
    assert_nomatch "$W" "FED_RECON_MASKED" "wire: no FED_RECON_MASKED sent"
    assert_nomatch "$T" "AGGREGATE_SUM" "no sum published"
fi

# ---------------------------------------------------------------------------
it_section "scenario U.r: dropout with CE_SECAGG_ALLOW_RECON=1 -> reconciled sum"
D=$(stage_dir r)
next_port
if py_dropout_session "$D" "$NEXT_PORT" 1 CE_SECAGG_ALLOW_RECON=1; then
    T=$(cat "$D/coord.out"); W=$(cat "$D/wire.log" 2>/dev/null || true)
    assert_match "$T" "mode=v3n-sa \\(SecAgg; recon=on\\)" "coordinator boots with reconciliation on"
    assert_match "$T" "fed-coord: SECAGG JOIN soul=bob" "coordinator accepted bob"
    assert_match "$T" "fed-coord: DROPOUT soul=bob" "coordinator detected bob's dropout"
    assert_match "$T" "FED_DROPOUT round=1 dropped=bob broadcast to survivors" \
        "coordinator broadcast FED_DROPOUT to survivors"
    assert_match "$T" "RECON_MASKED soul=alice" "coordinator received alice's reconciled stat"
    assert_match "$W" "C>S FED_RECON_MASKED 1 carol topic:test " "wire: carol's reconciled stat (soul id = sender)"
    assert_match "$T" "round 1 reconciled" "coordinator round 1 reconciled (recon path)"
    # alice + carol: promo 100 + 30, atr 50 + 20, from two participants.
    assert_match "$T" "AGGREGATE_SUM round=1 tag=topic:test sum_promo=130 sum_atr=70 n_part=2" \
        "coordinator sum equals alice + carol after bob's dropout (masks cancel)"
    assert_match "$(cat "$D/alice.out")" "FED_DROPOUT" "alice survivor saw FED_DROPOUT"
    assert_nomatch "$W" "$SHARED_TOKEN2" "wire: no token on the wire"
fi

# ---------------------------------------------------------------------------
it_section "scenario U.leave: FED_LEAVE after a masked stat is a dropout"
# 4 souls with reconciliation opted in: carol sends her masked stat and then
# FED_LEAVE instead of ACK; bob drops after the relay. Both must be treated
# as dropped, so the reconciled sum is exactly alice + dave (100+30, 50+20).
# Before the fix carol's masks with the survivors were never stripped and
# the published sum was wrong.
D=$(stage_dir leave)
next_port
start_coord "$D" "$NEXT_PORT" 4 CE_SECAGG_ALLOW_RECON=1
CL=$COORD_PID
if bind_ok "$D" "leave session"; then
    for spec in "alice:100:50:bob,carol,dave" "dave:30:20:alice,bob,carol"; do
        IFS=: read -r sid xp xa peers <<<"$spec"
        CE_SECAGG_ALLOW_RECON=1 python3 -I "$SOUL_HELPER" --host 127.0.0.1 --mode survivor \
            --soul-id "$sid" --peer "$peers" --token "$SHARED_TOKEN2" --port "$NEXT_PORT" \
            --x-promo "$xp" --x-atr "$xa" --wire-log "$D/$sid.wire" >"$D/$sid.out" 2>&1 &
        PIDS+=("$!"); eval "P_$sid=$!"
    done
    python3 -I "$SOUL_HELPER" --host 127.0.0.1 --mode survivor --fault leave-after-stat \
        --soul-id carol --peer alice,bob,dave --token "$SHARED_TOKEN2" --port "$NEXT_PORT" \
        --x-promo 7 --x-atr 7 >"$D/carol.out" 2>&1 &
    PC=$!; PIDS+=("$PC")
    sleep 1
    py_soul "$D/bob.out" --mode dropout --soul-id bob --peer alice,carol,dave --token "$SHARED_TOKEN2" --port "$NEXT_PORT"
    PB=$PY_PID
    wait_all 30 "$CL" "$P_alice" "$P_dave" "$PC" "$PB"
    T=$(cat "$D/coord.out")
    assert_match "$T" "DROPOUT soul=carol round=1 \(FED_LEAVE before ACK\)" "FED_LEAVE after a stat counts as a dropout"
    assert_match "$T" "DROPOUT soul=bob" "bob's dropout detected"
    assert_match "$T" "AGGREGATE_SUM round=1 tag=topic:test sum_promo=130 sum_atr=70 n_part=2" \
        "reconciled sum is exactly the survivors' (alice + dave)"
fi

# ---------------------------------------------------------------------------
it_section "scenario U.peerset: handshake refusals"
D=$(stage_dir peerset)
next_port; PORT=$NEXT_PORT
start_coord "$D" "$PORT" 2
CP=$COORD_PID
if bind_ok "$D" "peer-set refusal scenario"; then
    for f in legacy-hello legacy-peer no-nonce no-peer dh-public; do
        python3 -I "$SOUL_HELPER" --host 127.0.0.1 --soul-id "f_$f" --peer alice --token tok \
            --port "$PORT" --fault "$f" --timeout 5 >"$D/fault_$f.out" 2>&1
        echo "exit=$?" >>"$D/fault_$f.out"
    done
    py_soul "$D/alice.out" --soul-id alice --peer bob --token tok --port "$PORT" --x-promo 1 --x-atr 1
    PA=$PY_PID
    sleep 1
    python3 -I "$SOUL_HELPER" --host 127.0.0.1 --soul-id alice --peer bob --token tok \
        --port "$PORT" --timeout 5 >"$D/dup.out" 2>&1
    echo "exit=$?" >>"$D/dup.out"
    py_soul "$D/bob.out" --soul-id bob --peer alice --token tok --port "$PORT" --x-promo 2 --x-atr 3
    PB=$PY_PID
    wait_all 25 "$CP" "$PA" "$PB"
    T=$(cat "$D/coord.out"); W=$(cat "$D/wire.log" 2>/dev/null || true)
    assert_match "$W" "S>C ERR expected SECAGG_HELLO ce-fed v3n-sa$" "old v3-sa HELLO rejected"
    assert_match "$W" "S>C ERR bad SecAgg setup line" "3-field (token-carrying) SECAGG_PEER rejected"
    assert_match "$W" "S>C ERR SECAGG_NONCE required$" "soul without SECAGG_NONCE rejected"
    assert_match "$W" "S>C ERR empty peer set" "soul without SECAGG_PEER rejected"
    assert_match "$W" "S>C ERR FED_DH_PUBLIC refused: the DH key-agreement mode was removed" "FED_DH_PUBLIC rejected (DH mode removed)"
    assert_match "$T" "REJECT handshake: FED_DH_PUBLIC refused" "coordinator logged the FED_DH_PUBLIC rejection"
    assert_match "$T" "REFUSE duplicate soul id alice" "duplicate soul id refused"
    assert_nomatch "$T" "SECAGG JOIN soul=f_" "no faulty soul was admitted"
    assert_match "$(cat "$D/fault_legacy-hello.out")" "server rejected HELLO" "legacy soul saw the HELLO rejection"
    assert_match "$T" "AGGREGATE_SUM round=1 tag=topic:test sum_promo=3 sum_atr=4 n_part=2" \
        "the valid pair still completed its round"
fi
D=$(stage_dir onesoul)
next_port; PORT=$NEXT_PORT
start_coord "$D" "$PORT" 1
CP=$COORD_PID
if bind_ok "$D" "single-soul refusal"; then
    py_soul "$D/alice.out" --soul-id alice --peer bob --token tok --port "$PORT" --timeout 5
    wait_all 15 "$CP" "$PY_PID"
    T=$(cat "$D/coord.out"); W=$(cat "$D/wire.log" 2>/dev/null || true)
    assert_match "$T" "REFUSE session: CE_FED_SOULS must be at least 2" "CE_FED_SOULS=1 refused in SecAgg mode"
    assert_nomatch "$W" "FED_ROUND" "single-soul session: no FED_ROUND"
    assert_nomatch "$W" "S>C SECAGG_NONCE" "single-soul session: nothing relayed"
fi

# ===========================================================================
it_section "scenario U.v4default: CE_SECAGG_ENABLED=1 with no CE_SECAGG_MODE runs SecAgg v4"
if ! command -v openssl >/dev/null 2>&1; then
    skip "openssl not on PATH -- U.v4default skipped"
else
    D=$(stage_dir v4default)
    : > "$D/lines"
    for k in 1 2 3; do
        bash "$KG" "$D/k$k" $((k * 10)) "soul$k" | sed -n 's/^roster line: //p' >> "$D/lines"
    done
    { echo "crossengin-secagg-roster v1"; cat "$D/lines"; } > "$D/roster"
    chmod 644 "$D/roster"
    V4TAGS="seed,user-teach"
    next_port; PORT=$NEXT_PORT
    ( export CE_RUN_DIR="$D/run" CE_FED_PORT="$PORT" CE_FED_BIND=127.0.0.1 CE_SECAGG_ENABLED=1
      export CE_SECAGG_ROSTER="$D/roster" CE_SECAGG_V4_TAGS="$V4TAGS"
      export CE_SECAGG_V4_JOIN_MS=20000 CE_SECAGG_V4_PHASE_MS=20000 CE_FED_WIRE_LOG="$D/wire.log"
      "$COORD_BIN" >>"$D/coord.out" 2>&1; echo "coord-exit=$?" >>"$D/coord.out" ) &
    CP=$!; PIDS+=("$CP")
    if bind_ok "$D" "U.v4default"; then
        V4P=()
        for k in 1 2; do
            ( export CE_RUN_DIR="$D/chatrun$k"; mkdir -p "$CE_RUN_DIR"; chmod 700 "$CE_RUN_DIR"
              export CE_SECAGG_ENABLED=1 CE_SECAGG_ROSTER="$D/roster" CE_SECAGG_ID_KEY="$D/k$k.priv"
              export CE_SECAGG_V4_TAGS="$V4TAGS" CE_SESSION_ID="soul$k"
              export CE_SNAP_PATH="$D/soul$k.snap" CE_DLOG_PATH="$D/soul$k.dlog"
              printf '/teach widget\n/teach gadget%s\n/cap grant network_send\n/fed_join 127.0.0.1:%s\n/fed_leave\n/quit\n' "$k" "$PORT" \
                  | "$CHAT_BIN" > "$D/chat$k.out" 2>&1 ) &
            V4P+=("$!"); PIDS+=("$!")
        done
        CE_SECAGG_ROSTER="$D/roster" CE_SECAGG_ID_KEY="$D/k3.priv" \
            python3 -I "$REF" --connect "127.0.0.1:$PORT" --tags "$V4TAGS" --x "seed=11:22,user-teach=33:44" \
            --state "$D/state_py3" --timeout 30 > "$D/py3.out" 2>&1 &
        V4P+=("$!"); PIDS+=("$!")
        wait_all 150 "$CP" "${V4P[@]}"
        T=$(cat "$D/coord.out"); A=$(cat "$D/chat1.out"); B=$(cat "$D/chat2.out")
        W=$(cat "$D/wire.log" 2>/dev/null || true)
        assert_match "$T" "mode=v4-sa3 \\(SecAgg double masking, verifiable shares and blame\\)" \
            "coordinator without CE_SECAGG_MODE runs SecAgg v4 (v4-sa3)"
        assert_nomatch "$T" "LEGACY|mode=v3n-sa" "coordinator: no legacy banner, not v3n-sa"
        assert_match "$T" "\\[SA4\\] JOIN id=10 " "soul 10 (chat) joined"
        assert_match "$T" "\\[SA4\\] JOIN id=20 " "soul 20 (chat) joined"
        assert_match "$T" "\\[SA4\\] JOIN id=30 " "soul 30 (Python) joined"
        assert_match "$T" "\\[SA4\\] round 1 done \\(2 tag\\(s\\) published\\)" "the v4 round completed and published both tags"
        assert_match "$T" "coord-exit=0" "coordinator exited 0"
        assert_match "$W" "C>S SECAGG_HELLO ce-fed v4-sa3$" "wire: the chat souls sent the v4-sa3 hello"
        assert_nomatch "$W" "SECAGG_HELLO ce-fed v3n-sa|SECAGG_NONCE|FED_STAT_MASKED" "wire: no v3n-sa line"
        for x in A B; do
            eval "O=\$$x"
            assert_match "$O" "fed_join: \\[SA4\\] enabled \\(v4-sa3 double masking" "chat $x without CE_SECAGG_MODE used v4"
            assert_match "$O" "fed: \\[SA4\\] round 1 complete \\(2 sum aggregate" "chat $x completed the v4 round"
            assert_nomatch "$O" "\\[SECAGG\\]" "chat $x printed no v3n-sa line"
        done
        assert_match "$(cat "$D/py3.out")" "BYE after 2 aggregate" "Python v4 soul completed the round"
    fi
fi

finish
