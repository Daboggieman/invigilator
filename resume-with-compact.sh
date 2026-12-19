#!/usr/bin/env bash
# resume-with-compact.sh — resume a stalled conversation; if the provider
# rejects the transcript as too large (e.g. a 200k-token gateway cap), compact
# it once automatically, then continue. All output flows to stdout/stderr, which
# the supervisor redirects into the resume log.
#
# Transient provider errors (500/502/503/429, timeouts, connection drops) are
# retried a bounded number of times with a backoff, so a single gateway blip
# does not silently swallow an owner reply (the failure seen 2026-12-19).
#
# Usage: resume-with-compact.sh <session-uuid> <permission-mode> <cwd> [message]
# Env:   CLAUDE_BIN      path to the claude binary (default ~/.local/bin/claude)
#        FORCE_COMPACT=1 always take the compact branch (used by tests)
#        RESUME_RETRIES   extra transient-failure attempts after the first (default 2)
#        RESUME_BACKOFF   seconds to wait between attempts (default 15)
set -u
UUID="${1:?session uuid required}"
MODE="${2:?permission mode required}"
CWD="${3:?working directory required}"
MSG="${4:-continue}"
CLAUDE="${CLAUDE_BIN:-$HOME/.local/bin/claude}"
RETRIES="${RESUME_RETRIES:-2}"
BACKOFF="${RESUME_BACKOFF:-15}"

cd "$CWD" || { echo "[resume-with-compact] cwd missing: $CWD"; exit 2; }

step() { echo "[resume-with-compact] $(date '+%H:%M:%S') ===== $1 ====="; }

# Real gateway rejection observed 2026-12-18:
#   "Request is too large: approximately 394658 tokens (input plus max_tokens).
#    ... larger prompts do not complete within the network's response window."
# Deliberately NOT matching "context window": the CLI prints a benign
# "...assumes a context window of 200k tokens" warning on EVERY run here, which
# would false-positive the compact branch.
TOO_LARGE='Request is too large|larger prompts do not complete|does not complete within|too many tokens|maximum context'
# Provider-side transient failures worth retrying through (gateway blips).
TRANSIENT='API Error: 429|API Error: 5|temporarily unavailable|Request timed out|Connection error|ECONNREFUSED|overloaded'

# Run one claude resume invocation ($@ = args after --resume/--permission-mode),
# retrying on transient provider errors. Echoes every attempt's output; leaves the
# LAST attempt's combined output in LAST_OUT. Returns the final exit code.
run_resume() {
    local n=1 rc out
    while :; do
        step "attempt $n ($*)"
        out="$("$CLAUDE" --resume "$UUID" --permission-mode "$MODE" "$@" 2>&1)"
        rc=$?
        echo "$out"
        LAST_OUT="$out"
        if [ "$rc" -eq 0 ]; then
            return 0
        fi
        if [ "$n" -le "$RETRIES" ] && echo "$out" | grep -qiE "$TRANSIENT"; then
            echo "[resume-with-compact] transient provider error (rc=$rc) -> retry in ${BACKOFF}s"
            sleep "$BACKOFF"
            n=$((n + 1))
        else
            return "$rc"
        fi
    done
}

step "resume (msg=${MSG:0:60}...)"
run_resume -p "$MSG"
RC=$?

if [ "${FORCE_COMPACT:-0}" = "1" ] || echo "$LAST_OUT" | grep -qiE "$TOO_LARGE"; then
    echo "[resume-with-compact] too-large detected (rc ${RC}, forced=${FORCE_COMPACT:-0}) -> compact"
    step "compact"
    run_resume -p "/compact"
    CRC=$?
    if [ "$CRC" -eq 0 ] && ! echo "$LAST_OUT" | grep -qiE "$TOO_LARGE"; then
        echo "[resume-with-compact] compact finished rc=$CRC -> continuing with the original message"
        step "continue"
        run_resume -p "$MSG"
        echo "[resume-with-compact] continue rc=$?"
    else
        echo "[resume-with-compact] compact NOT effective (rc=$CRC, too-large still) — " \
             "left to the owner, no auto-continue"
    fi
else
    echo "[resume-with-compact] resume rc=$RC — no too-large marker, done"
fi
