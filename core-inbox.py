#!/usr/bin/env python3
r"""core-inbox.py — GLOBAL inbound reader for the CORE mail channel.

Promoted 2026-12-18 from Kairo's scripts/check_inbox.py to a machine-wide
capability. Reads ALL mail in the configured Gmail label and prints one JSON
object per message on stdout; the supervisor routes replies back to the right
conversation (dedup is by message-ID in its inbox-seen.json, not by IMAP seen
flags — the owner's own replies arrive with \Seen already set), and anything
else can read this channel too.

Config: ~/.kairo-mailrc (chmod 600):
    GMAIL_USER, GMAIL_APP_PASSWORD, MAIL_LABEL (default "Kairo")

Flags:
    --no-seen   do NOT mark fetched messages as seen (dry-run safety)
    --json      emit one JSON object per message, one per line

Exit codes: 0 = polled fine (zero or more messages), 1 = conn/auth error,
2 = no credentials configured.
"""

import argparse
import imaplib
import json
import os
import re
import sys
from email import message_from_bytes
from email.header import decode_header

RC = os.path.expanduser("~/.kairo-mailrc")


def load_config():
    cfg = {}
    user = os.environ.get("GMAIL_USER") or ""
    password = os.environ.get("GMAIL_APP_PASSWORD") or ""
    if user:
        cfg["user"] = user
    if password:
        cfg["password"] = password
    if os.path.exists(RC):
        for line in open(RC, encoding="utf-8"):
            line = line.strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k] = v
    return cfg


def decode(value):
    """Decode RFC2047-encoded header text to a plain str."""
    if not value:
        return ""
    parts = decode_header(value)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            try:
                enc = enc or "utf-8"
                out.append(text.decode(enc, errors="replace"))
            except (LookupError, TypeError):
                out.append(text.decode("utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out).strip()


def decode_bytes(payload, charset):
    """Body payload (bytes) -> str, honoring the declared charset."""
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except (LookupError, TypeError):
        return payload.decode("utf-8", errors="replace")


def body_text(msg):
    """Plain-text body, best-effort, truncated — never a full dump."""
    if msg.is_multipart():
        for part in msg.walk():
            if (part.get_content_type() == "text/plain"
                    and not part.get_content_disposition() == "attachment"):
                payload = part.get_payload(decode=True)
                if payload:
                    return decode_bytes(payload, part.get_content_charset()).strip()[:2000]
        return ""
    payload = msg.get_payload(decode=True)
    if payload:
        return decode_bytes(payload, msg.get_content_charset()).strip()[:2000]
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-seen", action="store_true", help="don't mark messages seen")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    cfg = load_config()
    user = cfg.get("user") or cfg.get("GMAIL_USER", "")
    password = cfg.get("password") or cfg.get("GMAIL_APP_PASSWORD", "")
    label = cfg.get("MAIL_LABEL", "CORE")
    if not user or not password:
        print('{"error":"no credentials in %s"}' % RC)
        return 2

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        mail.login(user, password)
    except imaplib.IMAP4.error as exc:
        print(json.dumps({"error": "auth failed: %s" % exc}))
        return 1

    try:
        folders = []
        for f in mail.list()[1]:
            parts = f.rsplit(b'"', 2)
            if len(parts) == 3:
                folders.append(parts[1].decode())
        label_found = any(label in f for f in folders)
        if not label_found:
            # Mandatory label: never read the personal INBOX. The label is what
            # signals "this mail is for Claude" — without it, read nothing.
            print(json.dumps({"type": "meta", "folder": "(no label)", "label_found": False,
                              "count": 0}))
            return 0
        target = label
        mail.select(target)

        status, data = mail.search(None, "ALL")
        ids = data[0].split()
        print(json.dumps({"type": "meta", "folder": target, "label_found": True,
                          "count": len(ids)}))
        for num in ids:
            status, msgdata = mail.fetch(num, "(RFC822)")
            if status != "OK":
                continue
            msg = message_from_bytes(msgdata[0][1])
            from_lower = (decode(msg.get("From")) or "").lower()
            if "resend.dev" in from_lower:
                continue  # our own outbound pages/digests — never treat as replies
            record = {
                "id": num.decode(),
                "from": decode(msg.get("From")),
                "subject": decode(msg.get("Subject")),
                "date": msg.get("Date", ""),
                "body": body_text(msg)[:2000],
                "folder": target,
            }
            print(json.dumps(record))
            # Safety invariant: NEVER mark personal INBOX mail seen. Only mail in
            # the dedicated label is CLI-authored and may be consumed.
            if not args.no_seen and label_found:
                mail.store(num, "+FLAGS", "\\Seen")

        # Owner replies live as sent copies in their own mailbox, and Gmail does
        # not always stamp the label onto the sent copy (replies stay "inside
        # the same mail"). So also read Sent — ONLY mail addressed to our CORE
        # sender, never personal mail. ids are prefixed "S:" to dedupe cleanly.
        sent_folder = next((f for f in folders if "sent" in f.lower()), None)
        if sent_folder:
            try:
                mail.select('"' + sent_folder + '"')  # quote: "[Gmail]/Sent Mail"
                # Replies carry the [cc-XXXXX] routing tag in their subject even
                # when the client addresses them back to the owner's own mailbox,
                # so match by tag, not recipient.
                st, sdata = mail.search(None, "SUBJECT", "cc-")
                for num in (sdata[0].split() if sdata and sdata[0] else []):
                    try:
                        st2, mdata = mail.fetch(num, "(RFC822)")
                        if st2 != "OK":
                            continue
                        msg = message_from_bytes(mdata[0][1])
                        subj = decode(msg.get("Subject"))
                        if not re.search(r"\[cc-[0-9a-f]{4,6}\]", subj, re.IGNORECASE):
                            continue
                        print(json.dumps({
                            "id": "S:" + num.decode(),
                            "from": decode(msg.get("From")),
                            "subject": subj,
                            "date": msg.get("Date", ""),
                            "body": body_text(msg)[:2000],
                            "folder": "sent",
                        }))
                    except Exception:
                        continue
            except imaplib.IMAP4.error:
                pass  # Sent search unsupported here — label-only stays authoritative
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
