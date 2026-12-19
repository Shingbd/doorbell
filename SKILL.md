---
name: doorbell
description: Wake an agent when a process, unit, or HTTP hit fires.
---

# doorbell

A tiny CLI that **waits on an OS event**, then starts an agent. Use it instead of `sleep` loops or cron polling for "when this compile/test/job finishes, continue".

Install: put `doorbell.py` on PATH as `doorbell` (`ln -s ... ~/.local/bin/doorbell`). Linux + Python 3.9+ (pidfd). Stdlib only.

## When to Use

- A long command is already running and the agent should continue after it exits.
- A systemd unit should wake the agent on success or failure.
- An external system can POST a webhook to localhost.

Don't use for: calendar reminders, "every 10 minutes check Linear" (that is cron), or work that must run inside the current chat turn.

## How to Run

```
doorbell pid PID --agent hermes -- PROMPT
doorbell unit NAME.service --agent hermes -- PROMPT
doorbell cmd -- CMD... -- --agent claude -- PROMPT
doorbell http 127.0.0.1:9876/hook --agent hermes -- PROMPT
doorbell pid PID -- ANY_ARGV...
```

`--agent` IDs live in `agents.json` (Hermes, Claude, Codex, OpenClaw, OpenCode, OMP, Pi, Grok, Copilot, Crush, Cursor, Amp, Gemini, Goose, Aider, …). `doorbell agents` lists them; `*` means the binary is on PATH. Missing CLI is a hard error. Detach: `systemd-run --user --collect doorbell ...`

## Procedure

1. Start or identify the long job (PID or unit). Completion: you have a live PID or unit name.
2. Start doorbell **before** the job can finish, or it will see a dead PID and run immediately.
3. Doorbell blocks in the kernel (`select` on pidfd, `waitpid` for `-- cmd`, one HTTP request for `http`).
4. On the event it execs the agent with the prompt. The prompt must be self-contained; the new agent has no chat history.

## Pitfalls

- `waitid` on a pidfd fails with ECHILD if you are not the parent. This tool uses `select` on the pidfd instead.
- Hermes session `notify=true` is a different doorbell (that chat only) and dies with the session unless persisted.
- HTTP mode is a one-shot localhost receiver, not Linear-signed verification. Put it behind the agent's own webhook adapter if you need signatures.
- macOS/Windows: `pid` / `unit` need Linux; `cmd` still works as a child wait.

## Verification

```
doorbell cmd -- true -- -- true
# stderr contains "command exited 0" and "starting:"; exit 0
```
