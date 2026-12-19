# claude-supervisor — global guard for Claude Code (CORE)

Built 2026-12-18 for the owner. One machine-wide process that watches **every open
Claude Code conversation across every workspace** (VS Code extension) and:

1. **Classifies** each conversation: `active` / `resuming` / `stalled` (provider cut off:
   429/502/503/timeout/connection errors) / `awaiting` (stopped, waiting on you) / `finished`.
2. **Resumes stalled** ones via `claude --resume <id> --permission-mode <mode> -p continue`,
   retrying every check with **no cap** (owner's choice). Pages the owner once per episode.
3. **Pages the owner** by email (sender "CORE (Code Of Raph)") when a conversation
   needs them — only for conversations left running unattended (auto/acceptEdits).
4. **Routes emailed replies** back to the RIGHT conversation: each conversation gets a
   routing code (`cc-xxxxx`) in the email subject; replying keeps the code, and the
   supervisor injects your words into exactly that conversation.
5. **Digest** every 75 min: one email summarising every supervised conversation.

## Layout

    ~/.claude-supervisor/
      supervisor.py     the engine (loop / once / status / test-resume)
      core-inbox.py     Gmail label poller (never touches INBOX without the label)
      core-notify.sh    Resend outbound sender (CORE identity)
      config.json       rhythm & behaviour (see below)
      systemd/          service + path units (auto-start, restart-always)
      log/              supervisor.log + per-resume logs
      state/            sessions, seen mail, tags, digest timestamps

## Config (`config.json`)

    check_interval_s    300   stall-handling pass every 5 min
    inbox_interval_s    180   mail/reply check every 3 min (owner, 2026-12-19)
    stuck_min_s         900   silence before a conversation counts as stuck
    stall_window_s      86400 only stalls within this window are acted on (old = abandoned)
    digest_interval_s   4500  summary mail cadence (you: every 75 min)
    nudge_cap           0     0 = no cap; retries every check
    dry_run             false watch & log only; false = acting for real
    resume_prompt       continue
    watch_mode          [auto, acceptEdits]

## Credentials (`~/.kairo-mailrc`, chmod 600)

    GMAIL_USER / GMAIL_APP_PASSWORD   inbound (Gmail label poller)
    RESEND_API_KEY                     outbound (Resend)
    MAIL_FROM_NAME / MAIL_FROM_ADDR   sender identity
    MAIL_LABEL                         the Gmail label that gates inbound

Safety invariants built in:
- The poller **never marks** personal INBOX mail seen and **never reads INBOX at all**
  until the configured Gmail label exists — the label is the only "this mail is for
  Claude" signal.
- A conversation is only resumed when its recorded workspace directory exists on this
  machine (never across a stale/Windows path into the wrong folder).
- Conversations untouched for > `stall_window_s` are treated as abandoned, never resurrected.

## Operate

    systemctl --user status claude-supervisor        (auto-starts when a conversation opens)
    ~/.claude-supervisor/supervisor.py --status      (table of live verdicts)
    ~/.claude-supervisor/supervisor.py --once        (one pass; dry-run unless config says)
    tail -f ~/.claude-supervisor/log/supervisor.log

Reply routing: a paged email's subject carries `[cc-xxxxx]`. Reply to it (any reply
text). Gmail keeps the reply inside the same thread, often addressed back to your own
mailbox, so the poller reads replies from the CORE label **and** from Sent, matching
the `[cc-…]` tag in the subject — and always ignores CORE's own outbound mail. The
injected reply lands as a user turn in exactly that conversation.
