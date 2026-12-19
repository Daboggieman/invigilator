#!/usr/bin/env bash
# core-notify.sh — GLOBAL outbound mail channel for Claude Code (sender: CORE).
# Built 2026-12-18 from the Kairo REVIEW_AND_AUDIT channel, promoted to a
# machine-wide capability so ANY project or conversation can raise a mail.
#
# Sources everything from ~/.kairo-mailrc (chmod 600, never committed):
#   RESEND_API_KEY, MAIL_FROM_NAME, MAIL_FROM_ADDR, MAIL_LABEL, GMAIL_USER (default recipient)
#
# Usage:
#   core-notify.sh "subject" "body" [recipient]
#   core-notify.sh --body-file /tmp/msg.txt "subject" [recipient]
#   core-notify.sh --code <routing-tag> "subject" "body"   # stamps [CC-<tag>] on the subject
#
# The key is read from ~/.kairo-mailrc at call time and NEVER printed. The send is
# one POST to api.resend.com/emails; only Resend's response JSON is printed.
set -euo pipefail

RC="$HOME/.kairo-mailrc"
BODY=""
SUBJECT=""
RECIPIENT=""
CODE=""
FROM_NAME=""
FROM_ADDR=""

# -- read config -------------------------------------------------------------
cfg() { grep -E "^$1=" "$RC" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '\r'; }
RESEND_KEY="$(cfg RESEND_API_KEY)"
FROM_NAME="$(cfg MAIL_FROM_NAME)"; FROM_NAME="${FROM_NAME:-CORE}"
FROM_ADDR="$(cfg MAIL_FROM_ADDR)"; FROM_ADDR="${FROM_ADDR:-onboarding@resend.dev}"
RECIPIENT="$(cfg GMAIL_USER)"
if [[ -z "$RECIPIENT" || -z "$RESEND_KEY" ]]; then
  echo "error: RESEND_API_KEY / GMAIL_USER missing in $RC" >&2
  exit 2
fi

# -- args --------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --body-file)
      BODY="$(cat "$2")"
      shift 2
      ;;
    --code)
      CODE="$2"
      shift 2
      ;;
    --from-addr)
      FROM_ADDR="$2"
      shift 2
      ;;
    --from-name)
      FROM_NAME="$2"
      shift 2
      ;;
    *)
      if [[ -z "$SUBJECT" ]]; then SUBJECT="$1"; else BODY="${BODY:-}$1"; fi
      shift
      ;;
  esac
done

if [[ -n "$CODE" ]]; then
  SUBJECT="[CC-$CODE] $SUBJECT"
fi

if [[ -z "$SUBJECT" || -z "$BODY" ]]; then
  echo "usage: core-notify.sh <subject> <body> [recipient] | --body-file <f> <subject> | --code <tag>" >&2
  exit 2
fi

# -- send --------------------------------------------------------------------
FROM="$FROM_NAME <$FROM_ADDR>"
PAYLOAD="$(python3 - "$FROM" "$RECIPIENT" "$SUBJECT" "$BODY" <<'PY'
import json, sys
from_addr, to, subject, body = sys.argv[1:5]
print(json.dumps({
    "from": from_addr,
    "to": [to],
    "subject": subject,
    "text": body,
    "reply_to": [to],
}))
PY
)"

RESPONSE="$(curl -fsSL --max-time 20 -X POST "https://api.resend.com/emails" \
  -H "Authorization: Bearer ${RESEND_KEY}" \
  -H "Content-Type: application/json" \
  -d "$PAYLOAD" 2>&1)" || {
  echo "send failed: $RESPONSE" >&2
  exit 1
}

echo "sent from $FROM to $RECIPIENT (subject: $SUBJECT)"
echo "$RESPONSE"
