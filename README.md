# invigilator — cross-OS guardian for Claude Code

A machine-wide conversation supervisor for Claude Code, written in pure Python 3
**stdlib** — it runs on Linux **and** Windows unchanged, with no pip install, no build
step, and no dependencies beyond the `claude` CLI it drives.

One process watches **every open Claude Code conversation across every workspace** (the
VS Code extension) and:

1. **Classifies** each conversation: `active` / `resuming` / `stalled` (provider cut off:
   429/502/503/timeout/connection errors) / `awaiting` (stopped, waiting on you) /
   `finished`.
2. **Resumes stalled** ones by spawning `claude --resume <id> --permission-mode <mode>
   -p <msg>` through the `resumer.py` driver, which retries transient provider errors and
   runs an automatic `/compact` if the transcript is too large to resume.
3. **Pages the owner** by email when a conversation needs them — whether a tool is
   waiting for approval (reply `Allow`/`Deny`), a question is being asked, or a plain
   reply is requested.
4. **Routes emailed replies** back to the right conversation: each conversation earns a
   routing code (`cc-xxxxx`) stamped in the email subject, replying keeps the code, and
   the supervisor injects your words into exactly that conversation.
5. **Guardian** (`guardian.py`, opt-in): an overnight notifier-only loop that watches
   conversations and the model gateway and mails you **once per event** — awaiting-you,
   pending-permission, a finished conversation, or the gateway going down/recovering.
   It never reads the inbox, never resumes, and never writes outside its own state.

## Technology

- **Language:** Python 3.8+ stdlib only — `imaplib`, `email`, `urllib`, `json`, `subprocess`.
  No external packages on either OS.
- **Outbound mail:** Resend HTTP API (`api.resend.com/v1/emails`), sent by `mailer.py`
  with a real `User-Agent` (Resend's Cloudflare layer rejects the default `Python-urllib`
  signature). Sender identity: `CORE`.
- **Inbound mail:** Gmail via IMAP, read by `core-inbox.py`. It polls the configured
  Gmail **label** (never your INBOX) and the Sent folder, identifying replies by the
  `[cc-…]` tag in the subject. No Gmail API scope, read-only label access.
- **Resume driver:** `resumer.py` invokes the `claude` CLI found on PATH (or `CLAUDE_BIN`),
  passing through provider credentials from `env`.
- **Process/watch state:** JSON files under `state/` (sessions, seen mail, routing tags,
  guardian dedup) written atomically (temp file + rename); logs under `log/`.
- **Autostart:** Linux systemd user units (`claude-supervisor.service` + `.path`,
  `invigilator-guardian.service`); Windows Task Scheduler or a Startup-folder `.cmd`.

## Layout

    invigilator/
      supervisor.py            the engine (once / loop / status / test-resume)
      resumer.py               resume driver (stdlib): retries + auto-/compact
      mailer.py                outbound mailer (stdlib; Resend)
      guardian.py              overnight notifier-only watcher (opt-in)
      core-inbox.py            Gmail label poller (never touches INBOX without the label)
      core-notify.sh           legacy shell mail wrapper (same ~/.kairo-mailrc)
      resume-with-compact.sh   legacy resume wrapper (resumer.py is the active path)
      config.json              rhythm & behaviour (see Setup; gitignored)
      config.example.json      committed template
      env                      provider credentials for the resume driver (gitignored)
      env.example              committed template
      ~/.kairo-mailrc          mail credentials (see Setup; chmod 600)
      systemd/                 Linux units: claude-supervisor (service+path), invigilator-guardian
      docs/SETUP.md            full cross-OS setup guide (start here)
      tests/test_classify.py   cross-OS classification harness (pure stdlib, 16 checks)
      log/                     supervisor.log + per-resume + guardian logs (ignored)
      state/                   sessions, seen mail, tags, digest timestamps (ignored)

All paths derive from the script's own directory (`BASE`), so the repo is
self-contained: state and logs land in `log/` and `state/` here, never elsewhere.

## Setup

Full step-by-step for Linux and Windows — creating the Gmail label and App Password,
Resend keys, `~/.kairo-mailrc`, systemd units (with the exact lines to edit for your
repo path), Task Scheduler, and the verify-the-mail-loop walkthrough — is in
**`docs/SETUP.md`**.

Quick start (5 minutes):

1. Create a Gmail label named `CORE` (Settings → Labels → Create new label).
2. `cp config.example.json config.json` — leave `dry_run: true` to watch-and-log first.
3. Create `~/.kairo-mailrc` (chmod 600) with your mail credentials (see `docs/SETUP.md`
   for the exact format and how to make an App Password).
4. `cp env.example env` — provider credentials for the resume driver.
5. Sanity-check and go:

   ```bash
   python3 supervisor.py --status     # table of live conversations + verdicts
   python3 guardian.py --preview      # what guardian WOULD mail, sends nothing
   python3 tests/test_classify.py     # 16 checks, exit 0 = green
   python3 supervisor.py --loop       # the engine (or set up systemd — docs/SETUP.md)
   ```

Secrets live in two gitignored files: `~/.kairo-mailrc` (mail channel — Gmail user/app
password, Resend key, label name) and `env` (provider credentials). `config.json` holds
**no secrets** — only rhythm, modes, and the mail label.

## Configure (`config.json`)

    check_interval_s    300   stall-handling pass every 5 min
    inbox_interval_s    180   mail/reply check every 3 min
    stuck_min_s         900   silence before a conversation counts as stuck
    stall_window_s      86400 only stalls newer than this are acted on (older = abandoned)
    digest_interval_s   4500  summary mail cadence (every 75 min)
    nudge_cap           0     0 = no cap; retries every check
    dry_run             true  watch & log only; false = acting for real
    mail_label          CORE  the Gmail label the inbox poller reads (must exist)
    resume_prompt       continue
    watch_mode          [auto, acceptEdits]
    stall_markers       [429, 502, 503, Request timed out., Connection error.,
                          ECONNREFUSED, overloaded, temporarily unavailable]

Missing keys fall back to these built-in defaults, so a minimal `config.json` is just
`{"dry_run": false}`.

## Operate

    python3 supervisor.py --status                    table of live verdicts
    python3 supervisor.py --once                      one pass (dry-run unless config says)
    python3 supervisor.py --loop                      the engine (service mode)
    python3 supervisor.py --test-resume <uuid> [msg]  validation resume (acts for real)
    python3 guardian.py --preview                     one preview pass — prints what it WOULD mail
    python3 guardian.py --real-mail --interval 300    overnight notifier (explicit only)
    python3 mailer.py "subject" --body-file msg.txt --code 16f15   send one stamped mail
    python3 tests/test_classify.py                    16 checks, exit 0 = green

Linux auto-start: `systemd/` units → `systemctl --user enable --now claude-supervisor.path`
(and `invigilator-guardian.service` for the notifier). Windows: see `docs/SETUP.md`.

## How the mail loop works

- A paged email's subject carries `[cc-xxxxx]`. Reply to it (any text) — Gmail keeps the
  reply inside the same thread, often addressed back to your own mailbox, so the poller
  reads replies from the CORE label and from Sent, matching the `[cc-…]` tag — and always
  ignores CORE's own outbound mail. The injected reply lands as a user turn in exactly
  that conversation.
- Replies are deduplicated by their RFC **Message-ID** (stable across moves and expunges),
  not by IMAP sequence numbers which shift as mail arrives.
- A trail of replies to one conversation is delivered **one per poll**: the first is
  injected immediately, the rest are held (logged `DEFERRED (one injection/tick; next
  poll)`) and routed in order on the following polls — nothing is dropped.
- The inbox reader batches its IMAP fetches (headers in one command, bodies in another)
  so a large label cannot blow its poll budget.
- The guardian records each event in its persisted dedup state, so it mails **once per
  event** and never repeats the same page on every interval.

Run **exactly one** guardian, ever — a second one shares `state/guardian.json` and can
blank the pages of the first. Never run `guardian.py --preview` next to a live
`--real-mail` guardian for the same reason.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `no credentials in ~/.kairo-mailrc` | Create the file with `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `RESEND_API_KEY` (chmod 600). See `docs/SETUP.md`. |
| `mail label 'CORE' does not exist` | Create the Gmail label matching `MAIL_LABEL` / `config.json -> mail_label`. No label → the poller reads nothing by design. |
| `mail send failed (403): cloudflare ... 1010` | `mailer.py` must send `User-Agent: CORE-mailer/1.0`; an older copy without it gets banned by Resend's Cloudflare layer. |
| `inbox poll failed` repeatedly | The label has grown past the reader's poll budget — the reader batches fetches; if it still fails, move old pages out of the label. |
| replies consumed but never routed | Check `state/inbox-seen.json` uses `m:<...>` Message-ID keys, and the reply's subject kept its `[cc-xxxxx]` tag. |
| guardian mails the same event every interval | Confirm `state/guardian.json` has an `events` key — current code persists it on every pass; an old guardian without it repeats pages. |
| two guardians running | Kill one down to the systemd-managed instance (one-guardian rule above). |
| resume launched but nothing happens | Check `log/resume-<uuid>.log` for provider errors; confirm `env` has valid credentials and `claude` is on PATH (`which claude`). |

More detail, including the full live-vs-dry walkthrough and every setup step: **`docs/SETUP.md`**.
