# invigilator — cross-OS guardian for Claude Code (CORE)

Built 2026-12-19 as the **portable** engine for the global guard ("CORE (Code Of Raph)").
Pure Python 3 stdlib — runs on Linux **and** Windows unchanged. One machine-wide process
that watches **every open Claude Code conversation across every workspace** (VS Code
extension) and:

1. **Classifies** each conversation: `active` / `resuming` / `stalled` (provider cut off:
   429/502/503/timeout/connection errors) / `awaiting` (stopped, waiting on you) /
   `finished`.
2. **Resumes stalled** ones via `resumer.py` (spawns `claude --resume <id> --permission-mode
   <mode> -p <msg>`), with transient-error retries (default 2) and automatic `/compact`
   on "prompt too large", retrying between the two — `nudge_cap` in config still applies.
3. **Pages the owner** by email (sender "CORE (Code Of Raph)") when a conversation needs
   them — richer bodies: which tool it wants to run (reply `Allow`/`Deny`), the question
   with its options, or a plain reply-request.
4. **Routes emailed replies** back to the RIGHT conversation: each conversation gets a
   routing code (`cc-xxxxx`) in the email subject; replying keeps the code, and the
   supervisor injects your words into exactly that conversation.
5. **Guardian** (`guardian.py`, opt-in): an overnight notifier-only loop. Watches
   conversations and the model gateway (127.0.0.1:3578) and mails you **once per event**
   — awaiting-you, pending-permission, a conversation that just finished, or the gateway
   going down/recovering. Never reads the inbox, never resumes, never writes outside its
   own state. Launch for a night: `guardian.py --real-mail --interval 300` (see SETUP.md).

## Layout

    invigilator/
      supervisor.py            the engine (loop / once / status / test-resume)
      resumer.py               resume driver (stdlib): retries + auto-/compact
      mailer.py                outbound mailer (stdlib; Resend or console dry-run)
      guardian.py              overnight notifier-only watcher (opt-in)
      core-inbox.py            Gmail label poller (never touches INBOX without the label)
      core-notify.sh           legacy Resend wrapper (supervisor falls back to it)
      config.json              rhythm & behaviour (see below; never commit — has secrets)
      config.example.json      committed template
      env.example              committed template for provider credentials
      systemd/                 Linux units: claude-supervisor (service+path), invigilator-guardian
      docs/SETUP.md            cross-OS deployment (systemd / Windows Task Scheduler)
      tests/test_classify.py   cross-OS classification harness (pure stdlib, 15 checks)
      log/                     supervisor.log + per-resume + guardian logs (ignored)
      state/                   sessions, seen mail, tags, digest timestamps (ignored)

Paths are all computed from the script's own directory (`BASE`), so the repo is
self-contained: state and logs land here, never under `~/.claude-supervisor`. The
**live** broker already running for the owner stays untouched at `~/.claude-supervisor`;
this repo is the portable superset — moving it from the repo dir is a separate decision.

## Config (`config.json`)

    check_interval_s    300   stall-handling pass every 5 min
    inbox_interval_s    180   mail/reply check every 3 min (owner, 2026-12-19)
    stuck_min_s         900   silence before a conversation counts as stuck
    stall_window_s      86400 only stalls within this window are acted on (old = abandoned)
    digest_interval_s   4500  summary mail cadence (you: every 75 min)
    nudge_cap           0     0 = no cap; retries every check
    dry_run             true  watch & log only; false = acting for real (committed example)
    resume_prompt       continue
    watch_mode          [auto, acceptEdits]
    stall_markers       [429, 502, 503, Request timed out., Connection error.,
                          ECONNREFUSED, overloaded, temporarily unavailable]

## Credentials

- `config.json` → Resend / provider creds (gitignored). `env` → provider environment
  captured from the extension host (gitignored). See `env.example` / `config.example.json`.
- All three Python engines are **pure stdlib** — no pip install anywhere, on any OS.

## Safety invariants built in

- The poller **never marks** personal INBOX mail seen and **never reads INBOX at all**
  until the configured Gmail label exists — the label is the only "this mail is for
  Claude" signal.
- A conversation is only resumed when its recorded workspace directory exists on this
  machine (never across a stale/Windows path into the wrong folder).
- Conversations untouched for > `stall_window_s` are treated as abandoned, never resurrected.
- `guardian.py` skips anything the live broker already paged within the last 2 hours, so
  the two never double-mail the same stall.

## Operate

    python3 supervisor.py --status      (table of live verdicts)
    python3 supervisor.py --once        (one pass; dry-run unless config says)
    python3 supervisor.py --loop        (the engine)
    python3 guardian.py --preview       (one preview pass — prints what it WOULD mail)
    python3 guardian.py --real-mail --interval 300   (overnight notifier, explicit only)
    python3 tests/test_classify.py      (cross-OS classification harness — 15 checks, exit 0 = green)
    python3 resumer.py <uuid> auto /path/to/ws "continue"   (single resume, for tests)

Linux auto-start: `systemd/` units → `systemctl --user enable claude-supervisor.path`
(and `invigilator-guardian.service` for the notifier). Windows: see SETUP.md.

Reply routing: a paged email's subject carries `[cc-xxxxx]`. Reply to it (any reply
text). Gmail keeps the reply inside the same thread, often addressed back to your own
mailbox, so the poller reads replies from the CORE label **and** from Sent, matching
the `[cc-…]` tag in the subject — and always ignores CORE's own outbound mail. The
injected reply lands as a user turn in exactly that conversation.
