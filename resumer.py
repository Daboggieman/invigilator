#!/usr/bin/env python3
"""resumer.py — resume a stalled Claude Code conversation, cross-platform (Linux + Windows).

Pure-stdlib port of resume-with-compact.sh:
  * runs `claude --resume <uuid> --permission-mode <mode> -p <msg>`
  * if the provider rejects the transcript as too large -> run `/compact` once,
    then continue with the original message
  * transient provider errors (500/502/503/429, timeouts, connection drops) are
    retried a bounded number of times with a backoff (a single gateway blip must
    not swallow an owner reply)
  * resolves the claude binary per-OS (claude[.exe]) via PATH or CLAUDE_BIN

Usage: resumer.py <session-uuid> <permission-mode> <cwd> [message]
Env:  CLAUDE_BIN            explicit claude binary (default: PATH lookup)
      INVIGILATOR_RETRIES   extra transient attempts after the first (default 2)
      INVIGILATOR_BACKOFF   seconds between attempts (default 15)
      INVIGILATOR_TIMEOUT   seconds before a single attempt is considered hung (default 1200)
      FORCE_COMPACT=1       always take the compact branch (used by tests)
Exit: 0 on final success, non-zero otherwise (matching resume-with-compact.sh semantics).
"""

import os
import re
import shutil
import subprocess
import sys
import time

TOO_LARGE = re.compile(
    r"Request is too large|larger prompts do not complete|does not complete within|"
    r"too many tokens|maximum context",
    re.IGNORECASE,
)
# Provider-side transient failures worth retrying through (gateway blips).
# Deliberately NOT matching "context window": the CLI prints a benign
# "...assumes a context window of 200k tokens" warning on every run here.
TRANSIENT = re.compile(
    r"API Error: 429|API Error: 5|temporarily unavailable|Request timed out|"
    r"Connection error|ECONNREFUSED|overloaded",
    re.IGNORECASE,
)


def resolve_claude():
    override = os.environ.get("CLAUDE_BIN")
    if override:
        return override
    for name in ("claude", "claude.exe"):
        found = shutil.which(name)
        if found:
            return found
    return "claude"  # let the child fail with a clear message if absent


def run_once(claude, uuid, mode, args, timeout):
    cmd = [claude, "--resume", uuid, "--permission-mode", mode] + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, f"[resumer] TIMEOUT after {timeout}s — treated as transient"
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out


def step(msg):
    print(f"[resumer] {time.strftime('%H:%M:%S')} ===== {msg} =====", flush=True)


def main():
    args = sys.argv[1:]
    if len(args) < 3:
        print("usage: resumer.py <session-uuid> <permission-mode> <cwd> [message]", file=sys.stderr)
        return 2
    uuid, mode, cwd = args[0], args[1], args[2]
    msg = " ".join(args[3:]) or "continue"
    if not os.path.isdir(cwd):
        print(f"[resumer] cwd missing: {cwd}", file=sys.stderr)
        return 2
    os.chdir(cwd)

    claude = resolve_claude()
    retries = int(os.environ.get("INVIGILATOR_RETRIES", "2"))
    backoff = int(os.environ.get("INVIGILATOR_BACKOFF", "15"))
    timeout = int(os.environ.get("INVIGILATOR_TIMEOUT", "1200"))
    force_compact = os.environ.get("FORCE_COMPACT", "0") == "1"

    last_out = ""

    def run_resume(cls_args, label):
        nonlocal last_out
        n = 0
        while True:
            n += 1
            step(f"{label} attempt {n} (-p {msg[:60] if '-p' not in cls_args else cls_args[1][:60]}...)"
                 if False else f"{label} attempt {n}")
            rc, out = run_once(claude, uuid, mode, cls_args, timeout)
            last_out = out
            print(out, flush=True)
            if rc == 0:
                return 0
            if n <= retries and TRANSIENT.search(out):
                print(f"[resumer] transient provider error (rc={rc}) -> retry in {backoff}s", flush=True)
                time.sleep(backoff)
            else:
                return rc

    step(f"resume (msg={msg[:60]}...)")
    rc = run_resume(["-p", msg], "resume")
    if force_compact or TOO_LARGE.search(last_out):
        print(f"[resumer] too-large detected (rc {rc}, forced={force_compact}) -> compact", flush=True)
        step("compact")
        crc = run_resume(["-p", "/compact"], "compact")
        if crc == 0 and not TOO_LARGE.search(last_out):
            print("[resumer] compact finished rc=0 -> continuing with the original message", flush=True)
            step("continue")
            ccrc = run_resume(["-p", msg], "continue")
            print(f"[resumer] continue rc={ccrc}", flush=True)
            return ccrc
        print("[resumer] compact NOT effective (rc=%s, too-large still) — left to the owner, no auto-continue" % crc, flush=True)
        return crc or 1
    print(f"[resumer] resume rc={rc} — no too-large marker, done", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
