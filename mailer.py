#!/usr/bin/env python3
"""mailer.py — outbound CORE mail sender (pure stdlib, Linux + Windows).

The cross-platform replacement for core-notify.sh: one HTTPS POST to
api.resend.com/emails via urllib. Reads credentials from ~/.kairo-mailrc
(or environment overrides). Never prints the key.

Payload mirrors the shell version exactly — crucially `reply_to` is set to the
recipient (the owner), so Gmail keeps replies inside the same thread and the
reader finds them in the owner's Sent folder.

Usage:
    python mailer.py "subject"                          (body piped on stdin)
    python mailer.py --body-file file.txt "subject"
    python mailer.py --code dd952 "subject"             (stamps [CC-dd952] on subject)
    python mailer.py --to other@example.com "subject"
    python mailer.py --dry-run "subject"                (print payload, don't send)

Returns 0 = sent, 2 = config error, 1 = send failed.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

RC = os.path.expanduser("~/.kairo-mailrc")


def load_config():
    cfg = {}
    if os.path.exists(RC):
        for line in open(RC, encoding="utf-8"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                cfg[k] = v
    key = cfg.get("RESEND_API_KEY")
    from_name = cfg.get("MAIL_FROM_NAME") or "CORE"
    from_addr = cfg.get("MAIL_FROM_ADDR") or "onboarding@resend.dev"
    recipient = cfg.get("GMAIL_USER", "")
    return key, from_name, from_addr, recipient


def send(subject, body, recipient, from_name, from_addr, key, code=None, dry_run=False):
    if code:
        subject = f"[CC-{code}] {subject}"
    payload = {
        "from": f"{from_name} <{from_addr}>",
        "to": [recipient],
        "subject": subject,
        "text": body,
        "reply_to": [recipient],
    }
    if dry_run:
        print("[dry-run] would send:", json.dumps(payload, ensure_ascii=False))
        return 0
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            # Cloudflare WAF on api.resend.com bans the default Python-urllib
            # signature (HTTP 403, "error code: 1010"). A real UA is required.
            "User-Agent": "CORE-mailer/1.0 (Claude Code supervisor)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        print(f"mail send failed ({exc.code}): {exc.read().decode('utf-8', 'replace')[:400]}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"mail send failed: {exc}", file=sys.stderr)
        return 1
    print(f"sent from {from_name} <{from_addr}> to {recipient} (subject: {subject})")
    print(body)
    return 0


def main():
    ap = argparse.ArgumentParser(description="internal CORE mail sender (cross-platform)")
    ap.add_argument("subject", nargs="?", help="subject line")
    ap.add_argument("--body-file", metavar="F", help="read body from file (default: stdin)")
    ap.add_argument("--code", metavar="TAG", help="stamp [CC-TAG] on the subject")
    ap.add_argument("--to", metavar="ADDR", help="recipient (default: GMAIL_USER)")
    ap.add_argument("--dry-run", action="store_true", help="print payload, don't send")
    args = ap.parse_args()

    subject = args.subject
    if args.body_file:
        body = open(args.body_file, encoding="utf-8").read()
    else:
        body = sys.stdin.read()
    if not subject or not body.strip():
        print("usage: mailer.py <subject> [--body-file f] [--code tag] [--to addr]", file=sys.stderr)
        return 2

    key, from_name, from_addr, default_to = load_config()
    recipient = args.to or default_to
    if not key or not recipient:
        print(f"error: RESEND_API_KEY / GMAIL_USER missing in {RC}", file=sys.stderr)
        return 2
    return send(subject, body, recipient, from_name, from_addr, key,
                code=args.code, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
