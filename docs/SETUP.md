# SETUP — run invigilator on a new machine (detailed guide)

Invigilator is a pure Python 3 **stdlib** supervisor for Claude Code: it watches every
open conversation, resumes stalls, emails you when you're needed, and routes your
emailed replies back into the right conversation. This guide takes a fresh machine from
zero to a fully automatic live install.

**What you need before you start:**

- Python 3.8+ (`python3 --version`); the Claude Code CLI + VS Code extension are what
  you're supervising, so have the extension installed and have entered at least one
  conversation.
- A **Gmail** account (for the mail channel and reply routing).
- A **Resend** account with a valid API key, and a verified "from" address — the system
  defaults to `onboarding@resend.dev`, which only works until Resend's shared-domain
  trial; the owner uses a personal verified domain. If you don't want to send real mail
  yet, `dry_run: true` means it will log everything and send nothing.
- The repo itself — copy it to the machine (`git clone` or scp the folder).

There is **no pip install and no build step** on any OS. Every path in the engine
derives from the script's own directory, so the repo runs from any folder.

---

## 1. Configure (both OS)

```bash
cd invigilator
cp config.example.json config.json      # rhythm & behaviour — edit, add secrets? no, see below
cp env.example env                      # provider credentials for the resume driver
```

Three files matter. Two are for secrets, one for behaviour:

### 1a. `~/.kairo-mailrc` — the mail channel (secrets)

Create it in your home directory with mode `600`. Format is one `KEY=value` per line:

```bash
cat > ~/.kairo-mailrc <<'EOF'
GMAIL_USER=you@gmail.com
GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx
RESEND_API_KEY=re_xxxxxxxxxxxxxxxxxxxx
MAIL_FROM_NAME=CORE
MAIL_FROM_ADDR=onboarding@resend.dev
MAIL_LABEL=CORE
EOF
chmod 600 ~/.kairo-mailrc
```

- `GMAIL_USER` — your Gmail address.
- `GMAIL_APP_PASSWORD` — **not** your Gmail password. Use a Gmail App Password:
  Google Account → Security → 2-Step Verification (must be ON) → App passwords →
  create one for "Mail". It's a 16-character token.
- `RESEND_API_KEY` — from Resend (Dashboard → API Keys).
- `MAIL_FROM_NAME` / `MAIL_FROM_ADDR` — the sender shown on pages. If you use
  `onboarding@resend.dev`, Resend's shared domain works without verification but mail
  may go to spam and the "from" is shared; for a personal address, verify a domain in
  Resend first.
- `MAIL_LABEL` — the Gmail label used as the "this mail is for Claude" signal. See 1c.

This file is read by `mailer.py`, `core-inbox.py`, and `core-notify.sh`. It is **never**
committed.

### 1b. `env` — provider credentials (secrets)

The resume driver passes these to the `claude` process it spawns:

```
AI_AGENT=
ANTHROPIC_BASE_URL=
ANTHROPIC_MODEL=
ANTHROPIC_AUTH_TOKEN=
```

Fill the same values the extension host already uses (this machine's Claude Code config /
gateway). On a normal single-machine install where the extension already has working
provider credentials, `env.example` keys can often share those values; the systemd unit
loads this file via `EnvironmentFile`. This file is gitignored.

### 1c. `config.json` — behaviour (no secrets)

`config.json` holds **no secrets** — only rhythm, modes and the label name. Copy the
template and adjust to taste:

```json
{
  "check_interval_s": 300,
  "inbox_interval_s": 180,
  "stuck_min_s": 900,
  "digest_interval_s": 4500,
  "nudge_cap": 0,
  "dry_run": true,
  "mail_label": "CORE",
  "resume_prompt": "continue",
  "watch_mode": ["auto", "acceptEdits"],
  "stall_markers": ["429", "502", "503", "Request timed out.", "Connection error.", "ECONNREFUSED", "overloaded", "temporarily unavailable"]
}
```

| Key | Default | Meaning |
|---|---|---|
| `check_interval_s` | 300 | stall-handling pass every 5 min |
| `inbox_interval_s` | 180 | mail/reply check every 3 min |
| `stuck_min_s` | 900 | silence before a conversation counts as stuck |
| `stall_window_s` | 86400 | only stalls newer than this are acted on (older = abandoned) |
| `digest_interval_s` | 4500 | summary mail cadence (every 75 min) |
| `nudge_cap` | 0 | max resume nudges per conversation; 0 = no cap |
| `dry_run` | true | **watch & log only** — flips to false when you want it to act |
| `mail_label` | CORE | Gmail label the poller reads (must exist — see 2) |
| `resume_prompt` | continue | the message sent to a resumed conversation |
| `watch_mode` | [auto, acceptEdits] | permission modes considered "live" |
| `stall_markers` | … | substrings that mark a conversation as stalled |

**The Gmail label must exist before reply routing works.** Create it in Gmail:
Settings → Labels → Create new label — name it exactly what you put in `MAIL_LABEL`
(default `CORE`). Mail you want to route to Claude lives under that label; the poller
**never reads your INBOX** and **never marks INBOX mail seen** — the label is the only
signal that "this mail is for Claude".

### 1d. First sanity run (still dry)

```bash
python3 supervisor.py --status    # table of live conversations + verdicts
python3 guardian.py --preview     # what guardian WOULD mail, sends nothing
python3 tests/test_classify.py    # 16 checks, exit 0 = green
```

If these work, the engine is healthy and the only remaining question is whether to go
live (flip `dry_run` to `false`) and how to auto-start it.

---

## 2. Go live

When you first set `dry_run: false`, run one pass by hand to watch it act:

```bash
python3 supervisor.py --once
tail -f log/supervisor.log
```

You should see it classify conversations, and — if any are awaiting — page you by mail.
Now make it permanent:

## 3. Linux — systemd (recommended)

The units live in `systemd/` and reference **absolute repo paths** (the owner's
`/home/recoding/invigilator`) — edit them to your machine's repo location first. In each
of the three files, replace every `/home/recoding/invigilator` with your repo path
(three places in `claude-supervisor.service` incl. the `EnvironmentFile=`, one in
`claude-supervisor.path`, one in `invigilator-guardian.service`). Only the base path
changes; the structure is:

- `claude-supervisor.service` → `ExecStart=<repo>/supervisor.py --loop`,
  `EnvironmentFile=<repo>/env`, `WorkingDirectory=<repo>`
- `claude-supervisor.path` → `PathChanged=<extension session-permission-modes dir>`
- `invigilator-guardian.service` → `ExecStart=<repo>/guardian.py --real-mail --interval 300`

Then copy to the user unit dir:

```bash
cp systemd/claude-supervisor.service systemd/claude-supervisor.path \
   systemd/invigilator-guardian.service \
   ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-supervisor.path     # starts when a conversation opens
systemctl --user enable --now invigilator-guardian       # overnight notifier (optional but advised)
```

What each unit does:

- **`claude-supervisor.path`** — fires on `PathChanged` of the extension's
  `session-permission-modes` dir, so the supervisor is alive while conversations are
  open and stays up (its service has `Restart=always`) through restarts.
- **`claude-supervisor.service`** — `supervisor.py --loop`. Loads `env` via
  `EnvironmentFile` so the resume driver has provider credentials.
- **`invigilator-guardian.service`** — `guardian.py --real-mail --interval 300`
  (notifier-only). Mail only on awaiting / pending-permission / done / gateway events.

**The one-guardian rule.** Exactly **one** guardian must run, ever. A second one writes
the same shared `state/guardian.json` and can suppress the pages of the first (or re-arm
its dedup), so the system goes quiet at the worst moment. If you ever see two guardian
processes (`ps aux | grep guardian`), kill one down to the systemd-managed instance.
Also: never run `guardian.py --preview` side-by-side with a live `--real-mail` guardian —
preview writes the same dedup state and blanks real pages.

## 4. Windows — Task Scheduler (recommended)

1. Open **Task Scheduler** → Action → *Create Task*.
2. **General**: *Run whether user is logged on or not*. *Run with highest privileges*
   not required (no admin needed for `python`).
3. **Triggers**: *At log on* for the daytime supervisor; add a second *Daily* trigger at
   e.g. 22:00 for the overnight guardian if you want it.
4. **Actions** → *Start a program*:
   - Program: `python` (or full path, e.g. `C:\Python312\python.exe`)
   - Arguments: `C:\path\to\invigilator\supervisor.py --loop`
   - Start in: `C:\path\to\invigilator`
5. **Settings**: *Restart on failure* (1 min). Remove *Stop task if runs longer than*.

### Windows — Startup-folder alternative (lightweight)

Drop a `.cmd` in `shell:startup`:

```cmd
REM invigilator.cmd — auto-start the day supervisor at log on
@echo off
cd /d C:\path\to\invigilator
start "" python supervisor.py --loop
```

## 5. Verify the mail loop (before you trust it)

The full loop — page → reply → route back — needs real mail. Do it dry first, then live:

```bash
python3 supervisor.py --status          # confirm an awaiting conversation is listed
python3 guardian.py --preview           # confirm the mail it WOULD send has the right body
```

Then go live and test the reply route:

1. Leave a conversation awaiting (e.g. it asks you a question or a permission is pending),
   so the broker emails you. The subject will carry `[cc-xxxxx]`.
2. **Reply to that email** (any text). Gmail replies keep the subject, so the tag comes
   back.
3. Within a poll you should see, in `log/supervisor.log`:
   `routed mail m:<...> -> <session> (pid ...)`, and the reply appears inside the
   conversation as `Owner reply (routing cc-xxxxx): ...`.

**Quick replies:** a trail of replies sent one after another is delivered one per poll —
the broker logs `DEFERRED (one injection/tick; next poll)` for the extras and routes them
in order on the following polls. Nothing is dropped (this was a real failure mode; it is
fixed and enshrined by tests).

## 6. Troubleshooting

| Symptom | Fix |
|---|---|
| `no credentials in ~/.kairo-mailrc` | Create the file with `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `RESEND_API_KEY` (chmod 600). |
| `mail send failed (403): cloudflare ... 1010` | Resend sits behind Cloudflare, which bans the default `Python-urllib` User-Agent. `mailer.py` already sends a real `User-Agent: CORE-mailer/1.0`; if you still see 1010 you are running an older copy of `mailer.py` without that header — update the file. |
| `mail label 'CORE' does not exist` | Create the Gmail label exactly as in `MAIL_LABEL` / `config.json -> mail_label`. No label → the poller reads nothing (by design). |
| `inbox poll failed` repeatedly | The CORE label ballooned past the reader's 90s budget. Batching was added; if you still see this the label is enormous — consider a `SINCE` window or moving old pages out of the label. |
| replies consumed but never routed | That was the IMAP-sequence-number dedup bug — fixed by Message-ID keys. If it recurs, check `state/inbox-seen.json` uses `m:<...>` ids, and that the reply's subject kept `[cc-xxxxx]`. |
| guardian mails every 5 min | The dedup-persistence bug (events never written back). Current code writes `events` back on every pass. Confirm `state/guardian.json` has an `events` key; if not, update to current guardian.py (`st["events"] = events` before save). |
| two guardians running | Kill one down to the systemd-managed instance (see the one-guardian rule, §3). |
| `resume launched ... then nothing` | Check `log/resume-<uuid>.log` for provider errors; confirm `env` has valid credentials and the `claude` binary is on PATH (`which claude`). |

## 7. Notes

- `guardian.py --real-mail` is the explicit go-switch; preview is the default-safe mode.
- `supervisor.py` never acts until `config.json` says `dry_run: false`.
- State and logs live in the repo's `state/` and `log/` (gitignored) — a fresh clone
  starts clean by itself.
- Every engine is stdlib (plus the `claude` CLI it drives). No pip, no build, no venv.
