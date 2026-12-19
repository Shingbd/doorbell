# doorbell

**Wait for a real OS event, then wake an agent.**

Coding agents still “wait” by sleeping and polling: *is the compile done yet? is the unit still running?* That burns tokens, misses the exact exit, and keeps a chat session hostage.

`doorbell` does the opposite. It blocks in the kernel until a process dies, a systemd unit finishes, a command returns, or one HTTP request lands — then it starts Hermes, Claude Code, Codex, Pi, Oh My Pi, or any other wired CLI with a self-contained prompt.

No cron. No `sleep 30` loop. One shot.

```
  long job / webhook
         │
         │  pidfd · waitpid · one HTTP hit
         ▼
     doorbell rings
         │
         ▼
   agent CLI  (hermes -z · claude -p · omp -p · …)
```

Linux + Python 3.9+, **stdlib only**. `pid` / `unit` need Linux pidfd; `cmd` works anywhere `waitpid` works.

[![tests](https://github.com/Shingbd/doorbell/actions/workflows/test.yml/badge.svg)](https://github.com/Shingbd/doorbell/actions/workflows/test.yml)
[![license](https://img.shields.io/github/license/Shingbd/doorbell)](LICENSE)

---

## Install

```sh
git clone https://github.com/Shingbd/doorbell.git
ln -s "$(pwd)/doorbell/doorbell.py" ~/.local/bin/doorbell
doorbell agents    # * = that CLI is on PATH
```

Copy [`SKILL.md`](SKILL.md) into the skills folder of the agent you use, so it reaches for this instead of a sleep loop.

---

## Quick start

```sh
# existing PID (kernel pidfd — no polling)
doorbell pid 1234 --agent hermes -- compile finished, run the smoke tests

# systemd --user unit
doorbell unit bob-install.service --agent hermes -- bob build ended, check the log

# run a command, then wake Claude Code
doorbell cmd -- make -j -- --agent claude -- make finished, read the log

# one HTTP request (webhook-shaped)
doorbell http 127.0.0.1:9876/hook --agent hermes -- Linear pinged us

# `--agent` may also sit after `--` (cmd mode used to treat that as a filename)
doorbell cmd -- true -- --agent hermes -- the job finished, {exit_code} {duration}s

# any argv after --, no agent wrapper
doorbell pid 1234 -- notify-send done
```

The prompt after `--agent` is the **entire** next turn. The new process has no chat history — write it as if you were kicking off a fresh session.

Detach so it survives the current terminal:

```sh
systemd-run --user --collect doorbell pid 1234 --agent hermes -- the prompt
```

---

## Wait modes

| Mode | Blocks on | Typical use |
|------|-----------|-------------|
| `pid` | `select()` on a pidfd | Job already running; you have the PID |
| `unit` | that unit’s MainPID, then pidfd | `systemd-run` / user services |
| `cmd` | `waitpid` of a child you spawn | `make`, tests, installers |
| `http` | first request to a bind address | “ping localhost when Linear/GitHub fires” |
| `agents` | nothing | list wired CLIs |

If the PID is already gone, doorbell rings immediately instead of hanging.

`http` is a one-shot localhost receiver, not a signed webhook verifier. Put it behind the agent’s own webhook adapter if you need HMAC / Linear signatures.

---

## Agents

`--agent` is a table, not a hardcoded list of five names. [`agents.json`](agents.json) maps each id to a real one-shot / headless invocation (`claude -p`, `codex exec`, `omp -p`, `pi -p --`, …).

```sh
doorbell agents
```

`*` means that binary is on `PATH` **right now**. Missing CLI is a hard error — doorbell will not pretend the agent ran.

Omarchy / common CLIs included: Hermes, Claude Code, Codex, OpenClaw, OpenCode, **Oh My Pi (`omp`)**, **Pi**, Grok, Copilot, Crush, Cursor, Antigravity (`agy`), Amp, Gemini, Goose, Aider, Kimi, Qwen, DeepSeek, MiniMax, Kilo, Devin, Factory Droid, Auggie, Continue (`cn`), Kiro, OpenHands, Amazon Q, and more (~50 with a documented headless flag).

This is **not** a dump of every name on [awesome-cli-coding-agents](https://github.com/bradAGI/awesome-cli-coding-agents). Wrappers without a “run once and exit” flag are omitted on purpose. Add a row to `agents.json` to wire another:

```json
{"id": "mycli", "name": "My CLI", "bins": ["mycli"], "argv": ["-p", "{prompt}"]}
```

`bins` is tried in order; first executable wins. `"stdin": true` sends the prompt on stdin instead of as an argv token.

---

## Why not cron / sleep?

| Approach | What actually happens |
|----------|------------------------|
| `sleep 60` in the chat | The agent sits in the turn, guesses, often overshoots |
| cron every 10 minutes | Late, noisy, still polling |
| `doorbell pid` | Kernel tells you the process exited, then one exec |

Hermes (and friends) still need *something* to start the next session. Doorbell is that something: an OS wait, then `hermes -z …` / `claude -p …`.

---

## Tests

```sh
python3 tests/test_doorbell.py
python3 tests/docker_smoke.py
```

`pipx install .` from this repo (Python 3.9+). `--dry-run` / `--version` / `--timeout` / `--detach` / `--cwd` are documented in `doorbell --help`.

---

## License

MIT. See [LICENSE](LICENSE).
