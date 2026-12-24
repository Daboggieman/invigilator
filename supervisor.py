#!/usr/bin/env python3
"""claude-supervisor — global guard for Claude Code conversations (CORE mail channel).

Built 2026-12-18 for the user (VS Code extension only, never CLI). One machine-wide
process that watches ALL open conversations across every workspace and:

  * CLASSIFIES each: active / resuming / stalled (provider cut off) / awaiting-you / finished
  * RESUMES stalled ones by driving `claude --resume <id>` with the session's own
    permission mode (auto/acceptEdits), retrying every check with NO cap (user chose).
  * PAGES the owner by email (CORE identity) the first time a conversation is flagged,
    and again inside the periodic digest afterwards.
  * ROUTES emailed replies back to the RIGHT conversation via a routing code in the
    subject ([CC-xxxxx]), injected as a user turn into that exact session.
  * MAILS a digest of all supervised conversations every digest_interval_s.

Dry-run mode (config "dry_run": true) classifies and logs but takes NO action.

Stdlib only. Config: config.json in this repo dir. Creds: ~/.kairo-mailrc.
State/logs live in this repo dir: ./state and ./log (self-contained).

Usage: supervisor.py --once | --loop | --status | --test-resume <uuid> [msg]
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))  # self-contained: state/log live in the repo, never a shared install dir
CONFIG = os.path.join(BASE, "config.json")
LOG = os.path.join(BASE, "log", "supervisor.log")
STATE_DIR = os.path.join(BASE, "state")
SESSIONS_STATE = os.path.join(STATE_DIR, "sessions.json")
SEEN_STATE = os.path.join(STATE_DIR, "inbox-seen.json")
TAGS_STATE = os.path.join(STATE_DIR, "tags.json")

# Ensure our own working dirs exist on first run (works on any machine/OS).
for _d in (STATE_DIR, os.path.dirname(LOG)):
    try:
        os.makedirs(_d, exist_ok=True)
    except Exception:
        pass

_WARNED = set()  # one-shot warnings per process run

CLAUDE_BIN = os.path.expanduser("~/.local/bin/claude")  # legacy fallback; resumer.py resolves per-OS
# Resume driver (cross-platform, pure stdlib): retries transient provider errors
# and auto-compacts (/compact) when the provider rejects an oversized transcript.
RESUMER = os.path.join(BASE, "resumer.py")
MAILER = os.path.join(BASE, "mailer.py")
# Legacy Linux shell helpers (still shipped + functional; the Python paths above
# are the cross-platform defaults).
WRAPPER = os.path.join(BASE, "resume-with-compact.sh")

def _permission_modes_dir():
    r"""VS Code session-permission-mode files, per OS:
    Linux ~/.config/Code/User/globalStorage/anthropic.claude-code/...
    Windows %APPDATA%\Code\User\globalStorage\anthropic.claude-code\..."""
    gs = "Code/User/globalStorage/anthropic.claude-code/session-permission-modes"
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, *gs.split("/"))
    return os.path.expanduser(os.path.join("~/.config", *gs.split("/")))

PERM_DIR = _permission_modes_dir()
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
SESSIONS_DIR = os.path.expanduser("~/.claude/sessions")
PYBIN = sys.executable or "python3"

DEFAULTS = {
    "check_interval_s": 300,
    "stuck_min_s": 900,
    "stall_window_s": 86400,
    "digest_interval_s": 4500,
    "nudge_cap": 0,
    "dry_run": True,
    "mail_label": "CORE",
    "resume_prompt": "continue",
    "watch_mode": ["auto", "acceptEdits"],
    "stall_markers": ["429", "502", "503", "Request timed out.", "Connection error.", "ECONNREFUSED", "overloaded"],
}


# --------------------------------------------------------------------------
# config, logging, tiny state store
# --------------------------------------------------------------------------

def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as fh:
                cfg.update(json.load(fh))
        except Exception as exc:
            log(f"config load failed ({exc}) — using defaults", warn=True)
    return cfg


def log(msg, warn=False, dry=False):
    tag = "WARN" if warn else ("DRY" if dry else "INFO")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    line = f"{stamp} [{tag}] {msg}"
    try:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    print(line)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# open-conversation discovery
# --------------------------------------------------------------------------

def _open_in_extension():
    """sessionIds of conversations open in a currently-running VS Code window:
    descriptors in ~/.claude/sessions/<pid>.json whose owning pid is alive AND
    whose descriptor entrypoint is the extension itself. A closed window's pid
    dies and sdk-cli clones (spawned by this broker's own resume) are excluded —
    the guard never supervises archived, unopened, or clone-only conversations."""
    live = set()
    for f in glob.glob(os.path.join(SESSIONS_DIR, "[0-9]*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        sid = d.get("sessionId")
        pid = d.get("pid")
        if sid and pid and _pid_alive(pid) and d.get("entrypoint") == "claude-vscode":
            live.add(sid)
    return live


def open_sessions():
    """uuid -> {"mode": mode, "jsonl": path, "cwd": str|None} for supervised
    conversations — restricted to conversations currently open in VS Code."""
    found = {}
    for perm_file in glob.glob(os.path.join(PERM_DIR, "*.json")):
        uuid = os.path.basename(perm_file)[:-5]
        try:
            with open(perm_file, encoding="utf-8") as fh:
                mode = json.load(fh).get("mode", "")
        except Exception:
            continue
        jsonl = _find_jsonl(uuid)
        if jsonl and os.path.exists(jsonl):
            found[uuid] = {"mode": mode, "jsonl": jsonl, "cwd": _transcript_cwd(jsonl)}
    live = _open_in_extension()
    found = {u: v for u, v in found.items() if u in live} if live else {}
    # Also register brand-new tabs: a live extension descriptor exists before the
    # permission-mode file flushes. "auto" is the safe resume default then.
    for sid in live:
        if sid not in found:
            jsonl = _find_jsonl(sid)
            if jsonl and os.path.exists(jsonl):
                found[sid] = {"mode": "auto", "jsonl": jsonl,
                              "cwd": _transcript_cwd(jsonl)}
    return found


def _find_jsonl(uuid):
    for path in glob.glob(os.path.join(PROJECTS_DIR, "*", "*.jsonl")):
        if os.path.basename(path) == uuid + ".jsonl":
            return path
    return None


def _transcript_cwd(jsonl):
    """Best-effort: the most recent entry that carries a cwd field."""
    try:
        with open(jsonl, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 200_000))
            tail = fh.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("cwd"):
                return obj["cwd"]
            msg = obj.get("message") or {}
            if isinstance(msg, dict) and msg.get("cwd"):
                return msg["cwd"]
    except Exception:
        pass
    return None


def _tail_entries(jsonl, max_bytes=80_000):
    try:
        with open(jsonl, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            tail = fh.read().decode("utf-8", errors="replace")
    except Exception:
        return []
    entries = []
    for line in tail.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                entries.append(json.loads(line))
            except Exception:
                continue
    return entries


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------

def _raw_tail(jsonl, max_bytes=40_000):
    try:
        with open(jsonl, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _final_assistant_text(entries):
    """Text of the most recent assistant turn (skipping trailing tool_use)."""
    for ent in reversed(entries):
        msg = ent.get("message") or {}
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        text = "".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
        if text:
            return text
        if any(isinstance(p, dict) and p.get("type") == "tool_use" for p in content):
            return ""
    return ""


def _in_flight(entries):
    """True if the conversation is mid tool-call (a call was started, its result never landed)."""
    started = None
    for ent in reversed(entries):
        if ent.get("type") == "call-started":
            started = ent
            break
        if ent.get("type") == "call-ended":
            return False
        msg = ent.get("message") or {}
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") == "tool_result" for p in content
            ):
                return False
    return started is not None


def _pending_tool(entries):
    """(name, input_json) of the last assistant tool_use that no tool_result
    answered — the signature of a permission prompt waiting on Allow/Deny.
    Returns None when the tail is a completed exchange instead."""
    for ent in reversed(entries):
        msg = ent.get("message") or {}
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        has_result = any(isinstance(p, dict) and p.get("type") == "tool_result" for p in content)
        if has_result:
            return None  # a completed step sits later in time -> nothing pending
        has_use = any(isinstance(p, dict) and p.get("type") == "tool_use" for p in content)
        if has_use:
            tool = next(p for p in content if isinstance(p, dict) and p.get("type") == "tool_use")
            try:
                inp = json.dumps(tool.get("input", {}), ensure_ascii=False)
            except Exception:
                inp = str(tool.get("input", ""))
            return tool.get("name", "tool"), inp[:160]
    return None


_OPT_LINE = re.compile(r"^(?:\d+[.)]\s|[-•]\s|\([a-z]\)|[a-z][.)]\s)", re.IGNORECASE)
_OPT_NAMED = re.compile(r"^option\s+[a-z\d]+\b", re.IGNORECASE)


def _question_info(text):
    """Split a waiting-for-you text into (question, [options]).  Numbered, bulleted,
    (a)-style and 'Option X:' lines near the end are treated as answer options;
    everything else is the question itself."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    options, keep = [], []
    for ln in lines:
        if _OPT_LINE.match(ln) or _OPT_NAMED.match(ln):
            options.append(ln)
        else:
            keep.append(ln)
    question = "\n".join(keep).strip() or text.strip()
    return question[:600], options[:8]


def _last_user_prompt(entries):
    for ent in reversed(entries):
        msg = ent.get("message") or {}
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        text = "".join(
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        ).strip()
        if text:
            return text[:120]
    return ""


def _session_title(uuid, jsonl):
    """The conversation title the extension shows: the `name` in its live session
    descriptor (~/.claude/sessions/<pid>.json, matched by sessionId). Falls back
    to the first user message when no descriptor exists (e.g. CLI-resumed)."""
    if uuid:
        for f in glob.glob(os.path.join(os.path.expanduser("~/.claude/sessions"),
                                        "[0-9]*.json")):
            try:
                with open(f, encoding="utf-8") as fh:
                    ent = json.load(fh)
            except Exception:
                continue
            if ent.get("sessionId") == uuid:
                name = (ent.get("name") or "").strip()
                if name:
                    return name[:80] + ("…" if len(name) > 80 else "")
    try:
        f = open(jsonl, "r", encoding="utf-8", errors="replace")
    except OSError:
        return ""
    try:
        for i, line in enumerate(f):
            if i >= 2000:  # the title lives in the first lines of the file
                break
            if '"type": "user"' not in line and '"type":"user"' not in line:
                continue
            try:
                ent = json.loads(line)
            except ValueError:
                continue
            if ent.get("type") != "user" or ent.get("isMeta"):
                continue
            msg = ent.get("message") or {}
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = msg.get("content")
            text = ""
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(
                    p.get("text", "") for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ).strip()
            elif isinstance(content, dict) and isinstance(content.get("text"), str):
                text = content["text"]
            title = re.sub(r"\s+", " ", text).strip()
            if title:
                return title[:80] + ("…" if len(title) > 80 else "")
        return ""
    finally:
        f.close()


def _error_text(entries):
    """Every piece of genuinely error-bearing text in the tail: structured
    `error` fields (dict/string) on entries, error-flavored tool results and
    error-carrying assistant/user content. Metadata-only records (api-request,
    api-request-blob) are deliberately NOT scanned: their UUIDs, token counts
    and model names routinely embed substrings like 429/502/503, so matching
    the raw JSON blob false-positives every idle conversation into a stall."""
    parts = []
    for ent in entries:
        err = ent.get("error")
        if isinstance(err, dict):
            for k in ("message", "formatted", "reason"):
                v = err.get(k)
                if isinstance(v, str) and v:
                    parts.append(v)
        elif isinstance(err, str) and err:
            parts.append(err)
        msg = ent.get("message") or {}
        if isinstance(msg, dict):
            if isinstance(msg.get("error"), str) and msg["error"]:
                parts.append(msg["error"])
            content = msg.get("content")
            if isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "tool_result" and p.get("is_error"):
                        c = p.get("content")
                        if isinstance(c, str) and c:
                            parts.append(c)
                    elif isinstance(p.get("text"), str) and p.get(
                        "type") in ("text", "thinking") and p.get("is_error"):
                        parts.append(p["text"])
    return "\n".join(parts)


def classify(uuid, meta, cfg, running):
    """Return (status, detail). status in active|resuming|stalled|awaiting|finished."""
    jsonl = meta["jsonl"]
    try:
        age = time.time() - os.path.getmtime(jsonl)
    except Exception:
        return "finished", "no transcript mtime"

    if age < cfg.get("stuck_min_s", 900):
        return "active", f"writing {int(age)}s ago"

    if uuid in running and running[uuid]:
        return "resuming", "supervisor resume process running"

    mode = meta.get("mode", "")
    if mode not in cfg.get("watch_mode", []):
        return "finished", f"mode {mode} not watched"

    if age > cfg.get("stall_window_s", 86400):
        return "finished", f"abandoned (last write {int(age // 3600)}h ago)"

    entries = _tail_entries(jsonl)
    markers = cfg.get("stall_markers", [])
    hit = [m for m in markers if m in _error_text(entries)]

    final_text = _final_assistant_text(entries)
    in_flight = _in_flight(entries)
    pending = _pending_tool(entries)

    if hit:
        detail = ("stall markers " + ",".join(hit)) if hit else "in-flight tool call"
        return "stalled", detail

    # A permission prompt: the assistant issued a tool_use that never got its
    # result — the tab is showing Allow/Deny (or waiting on the gate). That is
    # a YOU decision, not a hard stall, so it must page as a question.
    # (Marker lines beat this: a provider 500 emitted alongside a pending call
    # is a gateway outage, not a choice for the owner.)
    if pending:
        return "awaiting", f"wants to run: {pending[0]} {pending[1]!r} ::allow::"

    if in_flight:
        return "stalled", "in-flight tool call (provider cut mid-call)"

    looks_waiting = bool(final_text) and (
        "?" in final_text
        or any(w in final_text.lower() for w in ("please", " i need ", "confirm", "approve", "choose", "select", " which "))
    )
    if looks_waiting:
        q, opts = _question_info(final_text)
        if opts:
            return "awaiting", f"{q} ::options:: {' || '.join(opts)}"
        return "awaiting", q[:400]
    return "finished", f"last text: {final_text[:80] or '(none)'}"


# --------------------------------------------------------------------------
# resume / mail
# --------------------------------------------------------------------------

def _pid_alive(pid):
    """True if the process is running. os.kill(pid, 0) is the portable probe
    (works on Windows and Linux); on Linux we additionally skip zombie states,
    which os.kill would happily report as alive."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True      # exists, owned by someone else
    except ProcessLookupError:
        return False     # no such process
    except Exception:
        return False
    if os.name != "nt":
        try:
            out = subprocess.run(
                ["ps", "-p", str(pid), "-o", "stat="],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
            if out.startswith("Z"):
                return False
        except Exception:
            pass
    return True


def routing_code(uuid, tags_state):
    short = (uuid.replace("-", "") or uuid)[:5].lower()
    code = "cc-" + short
    tags_state.setdefault(code, uuid)
    return code


def resume_spawn(uuid, meta, cfg, msg):
    mode = meta.get("mode", "auto")
    cwd = meta.get("cwd") or ""
    if not cwd or not os.path.isdir(cwd):
        log(f"resume skipped for {uuid[:8]}: cwd not a real dir ({cwd!r})", warn=True)
        return None
    if cfg.get("dry_run", True):
        log(f"[DRY] would launch resume driver: {RESUMER} {uuid[:8]} "
            f"{mode} {cwd} {msg[:60]!r}", dry=True)
        return None
    cmd = [PYBIN, RESUMER, uuid, mode, cwd, msg]
    out_path = os.path.join(BASE, "log", f"resume-{uuid[:8]}.log")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=open(out_path, "ab"),
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        log(f"resume launch FAILED for {uuid}: {exc}", warn=True)
        return None
    # Reap on exit so finished resumes don't linger as zombies.
    threading.Thread(target=proc.wait, daemon=True).start()
    log(f"resume launched for {uuid} (mode {mode}, cwd {cwd}, pid {proc.pid}) "
        f"-> {out_path}")
    return proc.pid


def send_mail(cfg, subject, body, code=None):
    """Route through mailer.py (cross-platform). Dry-run logs instead of sending."""
    if cfg.get("dry_run", True):
        log(f"[DRY] mail WOULD send: subject={subject!r} body={body[:60]!r} code={code}", dry=True)
        return True
    args = [PYBIN, MAILER, "--body-file"]
    tmp = os.path.join(STATE_DIR, "mail-body.txt")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(body)
    args.append(tmp)
    if code:
        args += ["--code", code]
    args.append(subject)
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            log(f"mail sent (subject={subject[:40]!r}, code={code})")
            return True
        log(f"mail send reported failure (rc={r.returncode}): {r.stdout[-200:] or r.stderr[-200:]}", warn=True)
        return False
    except Exception as exc:
        log(f"mail send failed: {exc}", warn=True)
        return False


# --------------------------------------------------------------------------
# per-tick actions
# --------------------------------------------------------------------------

def page_for(uuid, meta, status, detail, code, cfg, sstate):
    cwd = meta.get("cwd") or "?"
    title = _session_title(uuid, meta.get("jsonl", ""))
    routing = (
        f"Reply to this mail and your answer will be sent back to exactly this\n"
        f"conversation (the {code} tag routes it)."
    )
    hdr = (
        f"Conversation: {title or '(no title)'}\n"
        f"Session: {uuid}\n"
        f"Workspace: {cwd}\n"
        f"Mode: {meta.get('mode')}\n\n"
    )
    if detail.endswith("::allow::"):
        want = detail[: -len(" ::allow::")]
        body = (
            f"{hdr}This conversation is waiting for your approval to run:\n\n"
            f"    {want}\n\n"
            f"Reply one of:\n"
            f"  Allow — let it run\n"
            f"  Deny — refuse (the conversation is told you denied)\n"
            f"  or paste a corrected command — it is sent back as your instruction.\n\n"
            f"{routing}"
        )
    elif " ::options:: " in detail:
        question, _, optlines = detail.partition(" ::options:: ")
        body = (
            f"{hdr}This conversation is asking you a question:\n\n"
            f"    {question}\n\n"
            f"Reply with the number/letter of your choice, or your own words:\n"
            f"{optlines.replace(' || ', chr(10))}\n\n"
            f"{routing}"
        )
    else:
        body = (
            f"{hdr}This conversation needs your reply:\n\n"
            f"    {detail}\n\n"
            f"{routing}"
        )
    subject = f"CORE: {title[:60]}{'…' if len(title) > 60 else ''} needs you" if title else "CORE: one of your conversations needs you"
    ok = send_mail(cfg, subject, body, code=code[3:] if code.startswith("cc-") else code)
    if not ok:
        log(f"page NOT stamped for {uuid[:8]} — will retry on a later tick", warn=True)
        return False
    st = sstate.setdefault(uuid, {})
    st["page_sent_at"] = time.time()
    st["page_subject"] = subject
    return True


def route_inbox(cfg, sessions, sstate, tags):
    seen = load_json(SEEN_STATE, [])
    spawned_this_tick = set()  # one injection per conversation per tick
    have_label = False
    argv = [sys.executable, os.path.join(BASE, "core-inbox.py"), "--json"]
    if cfg.get("dry_run", True):
        argv.append("--no-seen")  # never consume mail while dry
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=90)
    except Exception as exc:
        log(f"inbox poll failed: {exc}", warn=True)
        return
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("type") == "meta":
            have_label = bool(msg.get("label_found"))
            if not have_label and "no-label" not in _WARNED:
                _WARNED.add("no-label")
                log(f"mail label {cfg.get('mail_label', 'Kairo')!r} does not exist yet in "
                    f"Gmail — create it, then reply-routing activates", warn=True)
            continue
        mid = msg.get("id")
        if not mid:
            continue  # error/meta lines carry no id — never junk the seen list
        if mid in seen:
            continue
        subj = msg.get("subject", "")
        m = re.search(r"\[(cc-[0-9a-f]{4,6})\]", subj, re.IGNORECASE)
        routed = None
        if m:
            code = m.group(1).lower()
            routed = tags.get(code)
        if not routed:
            # Untagged mail is only ever interpreted as an instruction when it
            # carries OUR label (the owner deliberately labelled it for Claude).
            # Runtime code-less mail from the whole INBOX must not be injected.
            if have_label:
                awaiting = [u for u, st in sstate.items() if st.get("status") == "awaiting"]
                if len(awaiting) == 1:
                    routed = awaiting[0]
                    log(f"untagged mail -> sole awaiting session {routed[:8]}")
                else:
                    log(f"unrouted mail (no code; awaiting={len(awaiting)}): {subj[:80]}", warn=True)
            else:
                log(f"unrouted mail (no code, label not set up): {subj[:80]}")
        if not routed or routed not in sessions:
            log(f"unrouted mail, no live session for {routed or '?'}: {subj[:60]}")
            seen.append(mid)
            continue
        body = msg.get("body", "")[:1500]
        reply = f"Owner reply (routing {m.group(1) if m else 'untagged'}): {body}"
        meta = sessions[routed]
        if routed in spawned_this_tick:
            # One injection per conversation per tick protects against spawning a
            # storm of resume processes. But a second/third reply that arrives in
            # the same window is a REAL owner message — it must NOT be marked seen
            # and dropped. Leave it unconsumed: core-inbox re-emits it next poll,
            # spawned_this_tick resets each tick, so it routes then (chronological
            # order, one per tick, nothing lost).
            log(f"routed mail {mid} -> {routed[:8]} DEFERRED (one injection/tick; next poll)")
            continue
        pid = resume_spawn(routed, meta, cfg, reply)
        spawned_this_tick.add(routed)
        log(f"routed mail {mid} -> {routed[:8]} (pid {pid})" + (" [DRY]" if cfg.get("dry_run") else ""))
        seen.append(mid)
    save_json(SEEN_STATE, seen)


def send_digest(cfg, sessions, sstate, tags):
    digest_path = os.path.join(STATE_DIR, "digest.json")
    last = load_json(digest_path, {"at": 0}).get("at", 0)
    if time.time() - last < cfg.get("digest_interval_s", 4500):
        return
    lines = [f"Claude Code supervisor digest — {time.strftime('%Y-%m-%d %H:%M')}", ""]
    for uuid, meta in sorted(sessions.items()):
        st = sstate.get(uuid, {})
        code = routing_code(uuid, tags)
        status = st.get("status", "?")
        age = "?"
        try:
            age = f"{int(time.time() - os.path.getmtime(meta['jsonl']))}s"
        except Exception:
            pass
        prompt = _last_user_prompt(_tail_entries(meta["jsonl"]))
        title = _session_title(uuid, meta.get("jsonl", ""))
        lines.append(f"- {code} | {title or '(no title)'} | {meta.get('cwd') or '?'}"
                     f" | {meta.get('mode')} | {status} | last write {age}")
        if status in ("stalled", "awaiting") and prompt:
            lines.append(f"    last task: {prompt}")
    lines += ["", "Reply to a conversation with its code in the subject to answer it."]
    send_mail(cfg, f"CORE digest {time.strftime('%H:%M')}", "\n".join(lines))
    save_json(digest_path, {"at": time.time()})


def tick(cfg):
    """Stall-handling + digest pass. MAIL is checked separately on inbox_interval_s
    (see _inbox_pass) so replies can be picked up faster than stall checks."""
    sessions = open_sessions()
    sstate = load_json(SESSIONS_STATE, {})
    tags = {}
    running = {}
    now = time.time()

    for uuid, meta in sessions.items():
        st = sstate.get(uuid, {})
        pid = st.get("resume_pid")
        running[uuid] = pid if (pid and _pid_alive(pid)) else None

    for uuid, meta in sessions.items():
        st = sstate.setdefault(uuid, {})
        status, detail = classify(uuid, meta, cfg, running)
        prev = st.get("status")
        if status != prev:
            st["status"] = status
            st["status_since"] = now
            log(f"{uuid[:8]} -> {status} ({detail})")
        code = routing_code(uuid, tags)

        if status == "stalled":
            if not running.get(uuid):
                pid = resume_spawn(uuid, meta, cfg, cfg.get("resume_prompt", "continue"))
                st["resume_pid"] = pid
                st["resume_launched_at"] = now
            if not st.get("page_sent_at"):  # page once per episode; classify() already gated on stuck_min
                page_for(uuid, meta, status, detail, code, cfg, sstate)
        elif status == "awaiting":
            if not st.get("page_sent_at"):
                page_for(uuid, meta, status, detail, code, cfg, sstate)
        else:
            if prev in ("stalled", "awaiting"):
                log(f"{uuid[:8]} recovered (now {status})")
            st["resume_pid"] = None       # clean the slot; no re-page
            st["page_sent_at"] = None     # so a later episode can page again

    save_json(SESSIONS_STATE, sstate)
    save_json(TAGS_STATE, tags)
    send_digest(cfg, sessions, sstate, tags)


def _inbox_pass(cfg):
    """One inbound-mail check: fresh session view + route any owner replies."""
    sessions = open_sessions()
    sstate = load_json(SESSIONS_STATE, {})
    tags = load_json(TAGS_STATE, {})
    route_inbox(cfg, sessions, sstate, tags)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_status(cfg):
    sessions = open_sessions()
    sstate = load_json(SESSIONS_STATE, {})
    print(f"{'SESSION':<10} {'MODE':<10} {'STATUS':<10} CWD")
    for uuid, meta in sorted(sessions.items()):
        st = sstate.get(uuid, {})
        status = st.get("status", classify(uuid, meta, cfg, {})[0])
        print(f"{uuid[:8]:<10} {meta.get('mode',''):<10} {status:<10} {meta.get('cwd') or '?'}")
    if not sessions:
        print("(no open conversations found)")


def cmd_loop(cfg):
    check_every = cfg.get("check_interval_s", 300)
    inbox_every = cfg.get("inbox_interval_s", 180)
    log(f"supervisor loop starting (dry_run={cfg.get('dry_run', True)}, "
        f"check {check_every}s, inbox {inbox_every}s, stuck {cfg.get('stuck_min_s', 900)}s, "
        f"digest {cfg.get('digest_interval_s', 4500)}s)")
    last_tick = 0.0
    last_inbox = 0.0
    while True:
        now = time.time()
        try:
            if now - last_tick >= check_every:
                tick(cfg)
                last_tick = now
            if now - last_inbox >= inbox_every:
                _inbox_pass(cfg)
                last_inbox = now
        except Exception as exc:
            log(f"loop error: {exc}", warn=True)
        time.sleep(min(check_every, inbox_every))


def main():
    ap = argparse.ArgumentParser(description="claude-supervisor")
    ap.add_argument("--once", action="store_true", help="run one pass and exit")
    ap.add_argument("--loop", action="store_true", help="run forever (service mode)")
    ap.add_argument("--status", action="store_true", help="print current supervision table")
    ap.add_argument("--test-resume", nargs="+", metavar="UUID [MSG]", help="resume a session with a message (validation)")
    args = ap.parse_args()
    cfg = load_config()

    if args.test_resume:
        if not os.path.exists(CLAUDE_BIN):
            print(f"claude binary not found at {CLAUDE_BIN}", file=sys.stderr)
            sys.exit(1)
        cfg = dict(cfg)
        cfg["dry_run"] = False  # explicit validation command acts for real
        uuid = args.test_resume[0]
        msg = " ".join(args.test_resume[1:]) or cfg.get("resume_prompt", "continue")
        jsonl = _find_jsonl(uuid)
        if not jsonl:
            print(f"session {uuid} not found under {PROJECTS_DIR}", file=sys.stderr)
            sys.exit(1)
        meta = {"mode": "auto", "jsonl": jsonl, "cwd": _transcript_cwd(jsonl) or os.path.expanduser("~")}
        pid = resume_spawn(uuid, meta, cfg, msg)
        print(f"resume launched pid={pid}")
        return
    if args.status:
        cmd_status(cfg)
        return
    if args.once:
        tick(cfg)
        _inbox_pass(cfg)
        return
    cmd_loop(cfg)


if __name__ == "__main__":
    main()



