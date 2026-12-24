#!/usr/bin/env python3
"""guardian.py - overnight overseer for invigilator (notifier-only, cross-platform).

Watches the conversations currently open in the VS Code extension and MAILS the
owner once per event:
  * awaiting-you        - a question with options, or a plain reply-request
  * pending-permission  - "wants to run: <tool> ..." -> owner replies Allow/Deny
  * completion          - a conversation that was working and just reached rest
  * gateway-down / up   - provider at 127.0.0.1:3578 unreachable, then recovered

Deliberately OUT of scope: the inbox. The live broker (supervisor.py) already
routes owner replies back into conversations using the same deterministic
cc-<uuid[:5]> tag, so guardian mails line up with its routing. Guardian never
reads the inbox, never resumes, never writes outside its own state.

Usage:
  python3 guardian.py --preview                 # print what it WOULD mail, send nothing
  python3 guardian.py --real-mail --interval 300   # actually send (explicit only)
State: <repo>/state/guardian.json  Log: <repo>/log/guardian.log
"""

import argparse
import json
import os
import socket
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import supervisor as S  # reuses open_sessions / classify / page_for / routing_code

STATE = os.path.join(S.STATE_DIR, "guardian.json")
LOG = os.path.join(S.BASE, "log", "guardian.log")
GATEWAY = ("127.0.0.1", 3578)


def glog(msg, warn=False):
    line = "%s [%s] %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), "WARN" if warn else "INFO", msg)
    try:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def load_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(st):
    os.makedirs(S.STATE_DIR, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, indent=2, sort_keys=True)
    os.replace(tmp, STATE)


def gateway_tcp_up():
    try:
        with socket.create_connection(GATEWAY, timeout=3):
            return True
    except Exception:
        return False


def classify_cfg():
    cfg = S.load_config()
    if "temporarily unavailable" not in cfg.get("stall_markers", []):
        cfg["stall_markers"] = list(cfg.get("stall_markers", [])) + ["temporarily unavailable"]
    return cfg


def mail(cfg, subject, body, code):
    send_cfg = dict(cfg)
    send_cfg["dry_run"] = False
    return S.send_mail(send_cfg, subject, body, code=code)


def run_pass(cfg, real_mail, dry_preview):
    st = load_state()
    events = st.get("events", {})
    prev = st.get("prev", {})
    gateway = st.get("gateway")
    sessions = S.open_sessions()
    tags = S.load_json(S.TAGS_STATE, {})
    now = time.time()

    # gateway watch
    up = gateway_tcp_up()
    if up and gateway is False:
        msg = ("Provider gateway is back (127.0.0.1:3578).\n"
               "Consecutive stalls should now clear as resumes land.")
        evkey = "gateway-recovered"
    elif not up and gateway is not False:
        msg = ("WARNING: the model gateway at 127.0.0.1:3578 is not answering.\n"
               "No conversation can get a model response while it is down - they "
               "will stay frozen regardless of resume attempts. I am keeping "
               "watch and will mail you when it returns.")
        evkey = "gateway-down"
    else:
        msg, evkey = None, None
    if msg and not events.get(evkey):
        events[evkey] = True
        if real_mail:
            mail(cfg, "CORE: provider gateway %s" % ("recovered" if up else "down"), msg, code=None)
            glog("mailed gateway event: %s" % evkey)
        else:
            glog("[preview would mail] gateway event: %s" % evkey)
    st["gateway"] = up

    # conversation watch
    for uuid, meta in sessions.items():
        try:
            status, detail = S.classify(uuid, meta, cfg, {})
        except Exception as exc:
            glog("classify %s failed: %s" % (uuid[:8], exc), warn=True)
            continue
        prev_status = prev.get(uuid)
        prev[uuid] = status
        code = S.routing_code(uuid, tags)

        # skip anything the live broker already paged within the last 2h —
        # the broker owns awaiting/stalled pages (and their reply routing), so
        # guardian must stay silent, NOT re-arm its own dedup for a second mail.
        try:
            with open(os.path.join(S.STATE_DIR, "sessions.json"), encoding="utf-8") as fh:
                live = json.load(fh)
        except Exception:
            live = {}
        stbl = live.get(uuid, {})
        last_page = stbl.get("page_sent_at") or 0
        if last_page and (now - last_page) < 7200:
            continue  # broker handled it; no duplicate page, keep events intact

        if status == "awaiting":
            kind = "perm" if detail.endswith("::allow::") else "awaiting"
            evkey = kind + ":" + uuid
            if events.get(evkey) != detail:
                events[evkey] = detail
                if real_mail:
                    ok = S.page_for(uuid, meta, status, detail, code, dict(cfg, dry_run=False), {})
                    glog("mailed %s %s -> %s" % (kind, uuid[:8], "ok" if ok else "FAIL"))
                else:
                    glog("[preview would mail] %s %s: %.120s" % (kind, uuid[:8], detail))
        elif status == "finished" and prev_status in ("active", "resuming", "stalled", "awaiting", None):
            final = S._final_assistant_text(S._tail_entries(meta["jsonl"])).strip()
            if final:
                evkey = "done:" + uuid
                if not events.get(evkey):
                    events[evkey] = final[:200]
                    if real_mail:
                        body = ("A conversation finished its task, and this was its final reply:\n\n"
                                "Session: %s\nWorkspace: %s\n\n"
                                "Final reply:\n%s\n\n"
                                "Reply to this mail and your answer is routed back to that "
                                "exact conversation — give it your next task, question or "
                                "change and it will continue from there." % (
                                    uuid, meta.get("cwd") or "?", final))
                        mail(cfg, "CORE: conversation done — final reply", body, code=code)
                        glog("mailed done %s" % uuid[:8])
                    else:
                        glog("[preview would mail] done %s: %.80s" % (uuid[:8], final))

    st["prev"] = prev
    st["events"] = events
    st["last_pass"] = now
    save_state(st)


def main():
    ap = argparse.ArgumentParser(description="invigilator overnight guardian (notifier only)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--preview", action="store_true", help="print what would be mailed, send nothing")
    g.add_argument("--real-mail", action="store_true", help="actually send mail (owner-authorized)")
    ap.add_argument("--interval", type=int, default=300, help="seconds between passes (default 300)")
    ap.add_argument("--once", action="store_true", help="single pass then exit")
    args = ap.parse_args()

    cfg = classify_cfg()
    os.makedirs(S.STATE_DIR, exist_ok=True)
    os.makedirs(os.path.join(S.BASE, "log"), exist_ok=True)
    glog("guardian starting (%s, interval %ss)" % ("real-mail" if args.real_mail else "preview", args.interval))

    while True:
        run_pass(cfg, real_mail=args.real_mail, dry_preview=args.preview)
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
