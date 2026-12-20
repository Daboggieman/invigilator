# SETUP — cross-OS deployment (Linux / Windows)

All three engines (`supervisor.py`, `resumer.py`, `mailer.py`, `guardian.py`) are pure
Python 3 stdlib. There is **no pip install and no build step** on either OS. Every path in
the engine derives from the script's own directory, so the repo runs from any folder
without touching the live `~/.claude-supervisor` broker.

## 1. Configure (both OS)

```bash
cp config.example.json config.json      # edit: secrets + dry_run:false when ready
cp env.example env                      # provider credentials from the extension host
```

`config.json` and `env` are gitignored; nothing sensitive is ever committed.

## 2. Linux — systemd (recommended)

Copy the units (they reference absolute repo paths — adjust if the repo is elsewhere):

```bash
cp systemd/claude-supervisor.service systemd/claude-supervisor.path \
   systemd/invigilator-guardian.service \
   ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-supervisor.path     # starts when a conversation opens
systemctl --user start invigilator-guardian              # overnight notifier (optional)
```

- `claude-supervisor.path` fires on `PathChanged` for the extension's
  `session-permission-modes` dir, so the supervisor is only alive while conversations
  are open; `Restart=always` keeps it up.
- `invigilator-guardian.service` runs `guardian.py --real-mail --interval 300`
  (notifier-only; mail only on awaiting/pending-permission/done/gateway events).

## 3. Windows — Task Scheduler (recommended)

1. Open **Task Scheduler** → Action → *Create Task*.
2. **General**: *Run whether user is logged on or not*; *Run with highest privileges* not
   required (no admin needed for `python`).
3. **Triggers**: *At log on* for the daytime supervisor; for overnight guarding add *Daily*
   at, e.g., 22:00 to `guardian.py --real-mail --interval 300`.
4. **Actions**: *Start a program*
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

## 4. Windows specifics handled by the engine

- Permission-modes dir under `%APPDATA%` (extension store) instead of `~/.config`.
- `claude` binary found via `shutil.which("claude")` / `"claude.exe"`.
- Process liveness via `os.kill(pid, 0)`; zombie detection (Linux `Z`) is skipped on
  Windows. No `/proc`, no `ps` shelling, no POSIX assumptions anywhere.
- Resume spawn uses `sys.executable` for the driver, so `resumer.py` runs with the same
  interpreter regardless of PATH.

## 5. Verify

```bash
python3 supervisor.py --status   # expected: table of live conversations with verdicts
python3 guardian.py --preview    # expected: prints what it WOULD mail, sends nothing
```

On Windows use `python` instead of `python3`. First runs create `log/` and `state/`
automatically.

## 6. Notes

- `guardian.py --real-mail` is the explicit go-switch; preview is the default-safe mode.
- The repo never modifies the live `~/.claude-supervisor` broker — they share the reply
  routing convention (`cc-xxxxx`), so mails line up with the live inbox poller if you
  run both.
