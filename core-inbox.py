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


def stable_id(msg):
    """A dedup key that never moves when mail arrives or is expunged.

    Sequence numbers (the old 'S:NNN' ids) shift as the folder changes —
    a fresh reply can silently collide with a stale phantom and be skipped.
    Key instead on the RFC2703 Message-ID when Gmail provides one (it normally
    does for replies), else a content hash derived from stable headers.
    Returned with a short tag so label and sent copies can never collide.
    """
    mid = (decode(msg.get("Message-ID")) or "").strip()
    if mid:
        return "m:" + mid
    # fallback: deterministic content key, not position-dependent
    import hashlib
    raw = (decode(msg.get("From") or "") + "|" + decode(msg.get("Subject") or "")
           + "|" + (msg.get("Date") or ""))
    return "h:" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


def recent_days(n):
    """IMAP SINCE string for the last n days (e.g. '20-Dec-2026')."""
    import datetime
    d = datetime.date.today() - datetime.timedelta(days=n)
    return d.strftime("%d-%b-%Y")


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

        status, data = mail.search(None, "SINCE", recent_days(10))
        ids = data[0].split()
        print(json.dumps({"type": "meta", "folder": target, "label_found": True,
                          "count": len(ids)}))
        # Batch header peek: fetch every message's headers in ONE IMAP command.
        # Per-message round-trips over a flaky link blew the broker's 90s budget
        # once the CORE label grew to hundreds of pages/digests; batching turns
        # N fetch calls + N body calls into 2 commands regardless of N.
        candidates = {}  # num -> header-only message (unbounded, full body later)
        try:
            comma = b",".join(ids)
            status, hdrs = mail.fetch(comma, "(BODY.PEEK[HEADER])")
        except Exception:
            status, hdrs = "ERR", None
        if status == "OK" and hdrs:
            for part in hdrs:
                if not isinstance(part, tuple) or not part or len(part) < 2:
                    continue  # skip b')' completion markers etc.
                num_b, hdr_bytes = part[0], part[1]
                hdr_msg = message_from_bytes(hdr_bytes if isinstance(hdr_bytes, bytes) else b"")
                from_lower = (decode(hdr_msg.get("From")) or "").lower()
                if "resend.dev" in from_lower:
                    continue  # our own outbound — never a reply
                candidates[num_b] = hdr_msg
        elif ids:
            # fallback: slow per-message path (rare), still bounded by the window
            for num in ids:
                try:
                    status, hdr = mail.fetch(num, "(BODY.PEEK[HEADER])")
                except Exception:
                    continue
                if status != "OK":
                    continue
                hdr_msg = message_from_bytes(hdr[0][1])
                from_lower = (decode(hdr_msg.get("From")) or "").lower()
                if "resend.dev" in from_lower:
                    continue
                candidates[num] = hdr_msg

        print(json.dumps({"type": "meta", "folder": target, "label_found": True,
                          "count": len(ids), "candidates": len(candidates)}))

        # Full bodies only for candidates, again batched.
        body_cache = {}
        if candidates:
            ccomma = b",".join(candidates)
            try:
                status, mdata = mail.fetch(ccomma, "(RFC822)")
            except Exception:
                status = "ERR"
            if status == "OK" and mdata:
                for part in mdata:
                    if isinstance(part, tuple) and part and len(part) >= 2:
                        body_cache[part[0]] = message_from_bytes(part[1])

        for num_b, hdr_msg in candidates.items():
            msg = body_cache.get(num_b, hdr_msg)
            record = {
                "id": stable_id(msg),
                "seq": num_b.decode(),
                "from": decode(msg.get("From")),
                "subject": decode(msg.get("Subject")),
                "date": msg.get("Date", ""),
                "body": body_text(msg)[:2000],
                "folder": target,
            }
            print(json.dumps(record))
            # Safety invariant: NEVER mark personal INBOX mail seen. Only mail in
            # the dedicated label is CLI-authored and may be consumed.
            if not args.no_seen and label_found and num_b in body_cache:
                mail.store(num_b, "+FLAGS", "\\Seen")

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
                st, sdata = mail.search(None, "SINCE", recent_days(10), "SUBJECT", "cc-")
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
                            "id": stable_id(msg),
                            "seq": "S:" + num.decode(),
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
