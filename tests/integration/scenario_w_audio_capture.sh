#!/usr/bin/env bash
# Scenario W -- P2.5 cont. real microphone capture end-to-end.
#
# Exercises the audio-input shim of the modality bridge:
# scripts/audio_capture.sh. Run it against /tmp/ce_scenario_w_capture.wav
# for 1 second and verify:
#   * the script exits 0 (silent fallback OR real capture)
#   * the produced file is a valid canonical RIFF/WAVE/PCM WAV
#     (magic bytes "RIFF" / "WAVE" / "fmt " / "data" in place)
#   * the WAV is 16-bit signed mono at 16 kHz
#   * the file size matches the 44-byte header + 1s * 16000 Hz
#     * 2 bytes/sample = 32044 bytes (silent fallback) OR is
#     plausibly close (real parecord/arecord may pad differently)
#
# The scenario used to have a PART 2 that drove
# src/io/transducers/stream_audio.nova (CE_AUDIO_CAPTURE_CMD=auto) from an
# inline NOVA driver. No shipped program used stream_audio, so it was
# archived with that part under audit F-10 (see ARCHIVE.md). The WAV parser
# (src/io/transducers/audio_capture.nova) keeps its unit test,
# tests/unit/test_audio_capture.nova.
#
# Sandbox shape: this CI/container has NO microphone hardware (no /dev/snd,
# no PulseAudio socket, no parecord/arecord/sox installed). The silent-WAV
# fallback path is therefore what runs. A real Linux desktop with PulseAudio
# would exercise the parecord branch and produce real captured audio --
# every assertion below still holds because the header layout is identical.
#
# Pre-conditions: bash; python3 for the numeric WAV-field checks (skipped
#                 without it). No NOVA toolchain needed.
# Side-effects: writes /tmp/ce_scenario_w_capture.wav (removed on exit).

. "$(dirname "$0")/_lib.sh"

PASS=0; FAIL=0

it_section "scenario W: P2.5 cont. microphone capture (audio_capture.sh shim)"

CAP_WAV="/tmp/ce_scenario_w_capture.wav"

trap 'rm -f "$CAP_WAV"' EXIT

# Detect what backend will actually run -- informational only, used in
# the summary line so a reader can see whether the silent fallback fired
# or a real microphone got captured.
DETECTED_BACKEND="silent-fallback"
if command -v parecord >/dev/null 2>&1 && [ -d /dev/snd -o -n "${PULSE_SERVER:-}" ]; then
    DETECTED_BACKEND="parecord"
elif command -v arecord >/dev/null 2>&1 && [ -d /dev/snd ]; then
    DETECTED_BACKEND="arecord"
elif command -v sox >/dev/null 2>&1 && [ -d /dev/snd ]; then
    DETECTED_BACKEND="sox"
fi
printf "  ${C_DIM}(detected capture backend: %s)${C_RST}\n" "$DETECTED_BACKEND"

# ===========================================================================
# PART 1 -- the bash shim alone
# ===========================================================================

# Clean any stale capture from a prior run.
rm -f "$CAP_WAV"

# Run the shim for 1 second of capture. ALWAYS exits 0 (silent fallback
# OR real capture).
SCRIPT_OUT=$(bash "$REPO_ROOT/scripts/audio_capture.sh" "$CAP_WAV" 1 2>&1)
SCRIPT_RC=$?

assert_eq "$SCRIPT_RC" "0" "audio_capture.sh exits 0 (silent fallback or real)"
assert_match "$SCRIPT_OUT" "$CAP_WAV" \
    "audio_capture.sh prints the destination path"
assert_file_exists "$CAP_WAV" "audio_capture.sh produced the WAV file"

# Header magic-byte checks. Use od + awk to grab the 4-byte chunks at
# offsets 0, 8, 12, 36 -- the four canonical PCM-WAV markers.
HDR_RIFF=$(dd if="$CAP_WAV" bs=1 count=4 status=none 2>/dev/null)
HDR_WAVE=$(dd if="$CAP_WAV" bs=1 count=4 skip=8 status=none 2>/dev/null)
HDR_FMT=$( dd if="$CAP_WAV" bs=1 count=4 skip=12 status=none 2>/dev/null)
HDR_DATA=$(dd if="$CAP_WAV" bs=1 count=4 skip=36 status=none 2>/dev/null)

assert_eq "$HDR_RIFF" "RIFF" "WAV header has 'RIFF' magic at offset 0"
assert_eq "$HDR_WAVE" "WAVE" "WAV header has 'WAVE' magic at offset 8"
assert_eq "$HDR_FMT"  "fmt " "WAV header has 'fmt ' chunk id at offset 12"
assert_eq "$HDR_DATA" "data" "WAV header has 'data' chunk id at offset 36"

# Sample-rate / format / channel checks via Python (one-shot, no
# per-byte shell loop). Skips Part-1 numeric checks if python3 is absent.
if command -v python3 >/dev/null 2>&1; then
    PYOUT=$(python3 - "$CAP_WAV" <<'PY'
import struct, sys
with open(sys.argv[1], 'rb') as f: d = f.read()
print("size=" + str(len(d)))
print("audio_format=" + str(struct.unpack('<H', d[20:22])[0]))
print("channels="     + str(struct.unpack('<H', d[22:24])[0]))
print("sample_rate="  + str(struct.unpack('<I', d[24:28])[0]))
print("bits="         + str(struct.unpack('<H', d[34:36])[0]))
print("data_size="    + str(struct.unpack('<I', d[40:44])[0]))
PY
)
    assert_match "$PYOUT" "audio_format=1" \
        "WAV audio_format = 1 (PCM)"
    assert_match "$PYOUT" "channels=1" \
        "WAV is mono (1 channel)"
    assert_match "$PYOUT" "sample_rate=16000" \
        "WAV sample_rate = 16000 Hz"
    assert_match "$PYOUT" "bits=16" \
        "WAV is 16-bit"

    # File-size sanity. Silent-fallback path produces exactly 44 +
    # 16000 * 2 = 32044 bytes. Real backends may pad differently; we
    # accept anything >= 1000 bytes (a tiny actual capture).
    SIZE_BYTES=$(stat -c %s "$CAP_WAV" 2>/dev/null || stat -f %z "$CAP_WAV" 2>/dev/null || echo 0)
    if [ "$SIZE_BYTES" -ge 1000 ]; then
        PASS=$((PASS+1))
        printf "  ${C_GRN}PASS${C_RST}  WAV size %d bytes (>= 1000 -- non-trivial capture)\n" "$SIZE_BYTES"
    else
        FAIL=$((FAIL+1))
        printf "  ${C_RED}FAIL${C_RST}  WAV is suspiciously small: %d bytes\n" "$SIZE_BYTES"
    fi
else
    printf "  ${C_YEL}SKIP${C_RST}  python3 not installed -- WAV numeric field checks skipped\n"
fi

summary "scenario_w_audio_capture"
