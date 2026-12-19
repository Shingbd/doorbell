#!/usr/bin/env python3
"""doorbell — wait for a process/unit/command/HTTP hit, then start an agent.

Stdlib only. Linux pidfd is the event wait; spawned commands use waitpid.
"""
from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

__version__ = "0.2.0"
HERE = Path(__file__).resolve().parent
LOG_ARG_LIMIT = 160
PROBE_PATHS = {"/", "/favicon.ico", "/robots.txt", "/health", "/healthz"}


def _agents_json_text() -> str:
    path = HERE / "agents.json"
    if path.is_file():
        return path.read_text(encoding="utf-8")
    try:
        from importlib.resources import files

        return files("os_doorbell").joinpath("agents.json").read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"doorbell: agents.json missing ({e})") from e


def load_catalog() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    data = json.loads(_agents_json_text())
    specs = list(data["agents"])
    by_id: dict[str, dict[str, Any]] = {}
    for spec in specs:
        by_id[spec["id"]] = spec
        for alias in spec.get("aliases") or []:
            by_id[alias] = spec
    return specs, by_id


SPECS, BY_ID = load_catalog()
AGENT_CHOICES = sorted(BY_ID)

USAGE = """\
doorbell — ring an agent when something finishes (not a poll loop)

Wait, then run:
  doorbell pid 1234 -- make test
  doorbell pid 1234 --agent hermes -- compile finished, continue
  doorbell cmd -- make -j -- --agent claude -- make finished
  doorbell http 127.0.0.1:9876/hook --agent hermes -- webhook received
  doorbell agents

`--agent` may sit before or after `--`. Detach: doorbell --detach ...
or: systemd-run --user doorbell ...
"""


def log(msg: str) -> None:
    print(f"doorbell: {msg}", file=sys.stderr, flush=True)


class DoorbellError(SystemExit):
    def __init__(self, msg: str, code: int = 2) -> None:
        super().__init__(code)
        self.msg = msg
        print(f"doorbell: {msg}", file=sys.stderr, flush=True)


def fail(msg: str, code: int = 2) -> None:
    raise DoorbellError(msg, code)


@dataclass
class Then:
    argv: list[str]
    stdin: str | None = None


@dataclass
class WaitResult:
    event: str
    exit_code: int | None = None
    signal: int | None = None
    timed_out: bool = False
    skipped: bool = False
    http_body_file: str | None = None
    duration: float = 0.0
    extra: dict[str, str] = field(default_factory=dict)


def wait_pid(pid: int, timeout: float | None = None) -> WaitResult:
    if pid <= 0:
        fail("pid must be > 0")
    if not hasattr(os, "pidfd_open"):
        fail("pidfd_open missing (need Linux + Python 3.9+)")
    t0 = time.monotonic()
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        log(f"pid {pid} already gone")
        return WaitResult("pid", duration=time.monotonic() - t0)
    try:
        log(f"waiting pidfd pid={pid}")
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            log(f"pid {pid} timed out")
            return WaitResult("pid", timed_out=True, duration=time.monotonic() - t0)
        log(f"pid {pid} exited")
        return WaitResult("pid", duration=time.monotonic() - t0)
    finally:
        os.close(fd)


def unit_show(name: str, system: bool, props: Sequence[str]) -> dict[str, str]:
    cmd = ["systemctl"]
    if not system:
        cmd.append("--user")
    cmd += ["show", *[f"-p{p}" for p in props], "--value", name]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        fail("systemctl not on PATH")
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip() or f"exit {r.returncode}"
        fail(f"systemctl show {name}: {err}")
    lines = (r.stdout or "").splitlines()
    out: dict[str, str] = {}
    for i, prop in enumerate(props):
        out[prop] = lines[i] if i < len(lines) else ""
    return out


def unit_main_pid(name: str, system: bool) -> int:
    raw = unit_show(name, system, ["MainPID"]).get("MainPID", "0")
    try:
        return int(raw.strip() or "0")
    except ValueError:
        return 0


def wait_unit(name: str, system: bool, timeout: float | None = None) -> WaitResult:
    pid = unit_main_pid(name, system)
    if pid <= 0:
        log(f"unit {name} has no MainPID (already inactive)")
        st = unit_show(name, system, ["Result", "ExecMainStatus"])
        rc = _int_or_none(st.get("ExecMainStatus"))
        return WaitResult("unit", exit_code=rc, extra={"result": st.get("Result", "")})
    wr = wait_pid(pid, timeout=timeout)
    wr.event = "unit"
    st = unit_show(name, system, ["Result", "ExecMainStatus"])
    wr.exit_code = _int_or_none(st.get("ExecMainStatus"))
    wr.extra["result"] = st.get("Result", "")
    return wr


def _int_or_none(s: str | None) -> int | None:
    try:
        return int((s or "").strip())
    except ValueError:
        return None


def wait_cmd(argv: Sequence[str], timeout: float | None = None) -> WaitResult:
    if not argv:
        fail("cmd: need a command before --")
    if shutil.which(argv[0]) is None and not os.path.exists(argv[0]):
        fail(f"command not found: {argv[0]}", 127)
    log("running: " + " ".join(argv))
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(argv)
    except FileNotFoundError:
        fail(f"command not found: {argv[0]}", 127)
    except OSError as e:
        fail(f"could not start {argv[0]}: {e.strerror or e}")
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        log("command timed out")
        return WaitResult("cmd", timed_out=True, duration=time.monotonic() - t0)
    sig = -rc if rc < 0 else None
    log(f"command exited {rc}")
    return WaitResult("cmd", exit_code=rc, signal=sig, duration=time.monotonic() - t0)


class _HTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


def wait_http(
    bind: str,
    timeout: float | None = None,
    token: str | None = None,
) -> WaitResult:
    raw = bind if "://" in bind else "http://" + bind
    u = urlparse(raw)
    host = u.hostname or "127.0.0.1"
    port = u.port or 9876
    path = u.path or "/"
    hit = threading.Event()
    body_path: list[str] = []
    t0 = time.monotonic()

    class Once(BaseHTTPRequestHandler):
        timeout = 8

        def log_message(self, fmt: str, *args: object) -> None:
            log("http " + (fmt % args))

        def handle_one_request(self) -> None:
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                return

        def _path_only(self) -> str:
            return self.path.split("?", 1)[0]

        def _query_token(self) -> str | None:
            q = parse_qs(urlparse(self.path).query)
            vals = q.get("token") or q.get("key") or []
            return vals[0] if vals else None

        def _authorized(self) -> bool:
            if not token:
                return True
            hdr = self.headers.get("X-Doorbell-Token") or self.headers.get("Authorization") or ""
            if hdr.lower().startswith("bearer "):
                hdr = hdr[7:]
            return hdr == token or self._query_token() == token

        def _reply(self, code: int, body: bytes = b'{"ok":true}\n') -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                return

        def do_HEAD(self) -> None:  # noqa: N802
            self._reply(200, b"")

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._reply(204, b"")

        def do_GET(self) -> None:  # noqa: N802
            self._maybe_ring(read_body=False)

        def do_POST(self) -> None:  # noqa: N802
            self._maybe_ring(read_body=True)

        def do_PUT(self) -> None:  # noqa: N802
            self._maybe_ring(read_body=True)

        def _maybe_ring(self, read_body: bool) -> None:
            p = self._path_only()
            if p in PROBE_PATHS and p != path:
                self._reply(204, b"")
                return
            if p != path:
                self._reply(404, b'{"ok":false}\n')
                return
            if not self._authorized():
                self._reply(401, b'{"ok":false,"error":"unauthorized"}\n')
                return
            raw_body = b""
            if read_body:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    raw_body = self.rfile.read(length)
            tmp = tempfile.NamedTemporaryFile(
                prefix="doorbell-http-", suffix=".json", delete=False
            )
            meta = {
                "method": self.command,
                "path": self.path,
                "headers": {k: v for k, v in self.headers.items()},
                "body": raw_body.decode("utf-8", "replace"),
            }
            tmp.write(json.dumps(meta, ensure_ascii=False).encode())
            tmp.close()
            body_path.append(tmp.name)
            self._reply(200)
            hit.set()

    try:
        httpd = _HTTPServer((host, port), Once)
    except OSError as e:
        fail(f"could not bind {host}:{port}: {e.strerror or e}", 1)
    httpd.timeout = 1.0
    log(f"listening http://{host}:{port}{path}")
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    ok = hit.wait(timeout=timeout)
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=2)
    if not ok:
        log("http timed out")
        return WaitResult("http", timed_out=True, duration=time.monotonic() - t0)
    log("http hit, continuing")
    return WaitResult(
        "http",
        http_body_file=body_path[0] if body_path else None,
        duration=time.monotonic() - t0,
    )


def peel_agent(agent: str | None, then: Sequence[str]) -> tuple[str | None, list[str]]:
    argv = list(then)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if agent:
        if argv[:1] == ["--"]:
            argv = argv[1:]
        return agent, argv
    # Only peel `--agent NAME` at the start of the then-argv (right after `--`).
    if argv[:1] != ["--agent"]:
        return None, argv
    if len(argv) < 2:
        fail("--agent needs a name")
    name = argv[1]
    if name not in BY_ID:
        fail(f"unknown agent {name!r} (doorbell agents)")
    rest = argv[2:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return name, rest


def resolve_bin(spec: dict[str, Any]) -> str:
    tried = spec["bins"]
    for name in tried:
        found = shutil.which(name)
        if found:
            return found
    fail(f"{spec['id']} CLI not on PATH (looked for {', '.join(tried)}; install that agent)", 127)
    raise AssertionError


def resolve_then(agent: str | None, then: Sequence[str]) -> Then:
    agent, argv = peel_agent(agent, then)
    if not argv:
        fail("nothing to run after the wait (need -- cmd or --agent)")
    if not agent:
        exe = argv[0]
        if shutil.which(exe) is None and not os.path.exists(exe):
            fail(f"command not found: {exe}", 127)
        return Then(argv)
    spec = BY_ID.get(agent)
    if not spec:
        fail(f"unknown agent {agent!r} (doorbell agents)")
    prompt = " ".join(argv)
    exe = resolve_bin(spec)
    if spec.get("stdin"):
        extra = [p.replace("{prompt}", prompt) for p in (spec.get("argv") or []) if p != "{prompt}"]
        return Then([exe, *extra], stdin=prompt)
    filled = [p.replace("{prompt}", prompt) for p in spec["argv"]]
    return Then([exe, *filled])


def _fmt_argv(argv: Sequence[str]) -> str:
    parts = []
    for a in argv:
        if len(a) > LOG_ARG_LIMIT:
            parts.append(a[:LOG_ARG_LIMIT] + f"…(+{len(a) - LOG_ARG_LIMIT} chars)")
        else:
            parts.append(a)
    return " ".join(parts)


def apply_context(job: Then, wr: WaitResult) -> Then:
    mapping = {
        "{exit_code}": "" if wr.exit_code is None else str(wr.exit_code),
        "{signal}": "" if wr.signal is None else str(wr.signal),
        "{duration}": f"{wr.duration:.3f}",
        "{event}": wr.event,
        "{http_body_file}": wr.http_body_file or "",
    }
    argv = job.argv
    for k, v in mapping.items():
        argv = [a.replace(k, v) for a in argv]
    stdin = job.stdin
    if stdin:
        for k, v in mapping.items():
            stdin = stdin.replace(k, v)
    env = os.environ
    env["DOORBELL_EVENT"] = wr.event
    env["DOORBELL_DURATION"] = f"{wr.duration:.3f}"
    if wr.exit_code is not None:
        env["DOORBELL_EXIT_CODE"] = str(wr.exit_code)
    if wr.signal is not None:
        env["DOORBELL_SIGNAL"] = str(wr.signal)
    if wr.http_body_file:
        env["DOORBELL_HTTP_BODY_FILE"] = wr.http_body_file
    if wr.extra.get("result"):
        env["DOORBELL_UNIT_RESULT"] = wr.extra["result"]
    return Then(argv, stdin)


def run_then(job: Then, cwd: str | None = None) -> int:
    log("starting: " + _fmt_argv(job.argv))
    try:
        r = subprocess.run(
            job.argv,
            input=job.stdin,
            text=job.stdin is not None,
            cwd=cwd or None,
        )
    except FileNotFoundError:
        fail(f"command not found: {job.argv[0]}", 127)
        raise
    except OSError as e:
        fail(f"exec failed: {e.strerror or e}")
        raise
    return r.returncode


def print_agents() -> int:
    print(f"{'id':<16} {'on PATH':<8} name")
    for spec in SPECS:
        on = any(shutil.which(b) for b in spec["bins"])
        mark = "*" if on else ""
        aliases = spec.get("aliases") or []
        extra = f"  aliases: {', '.join(aliases)}" if aliases else ""
        print(f"{spec['id']:<16} {mark:<8} {spec['name']}{extra}")
    print(f"{len(SPECS)} agents, {sum(1 for s in SPECS if any(shutil.which(b) for b in s['bins']))} on PATH")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="doorbell", description=USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"doorbell {__version__}")
    p.add_argument("--timeout", type=float, default=None, help="seconds to wait before --on-timeout")
    p.add_argument("--on-timeout", choices=("ring", "fail"), default="fail")
    p.add_argument("--on-failure", action="store_true", help="only ring if the watched command failed")
    p.add_argument("--on-success", action="store_true", help="only ring if the watched command succeeded")
    p.add_argument("--detach", action="store_true", help="double-fork, ignore SIGHUP")
    p.add_argument("--cwd", default=None, help="working directory for the then-command")
    p.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    p.add_argument("--token", default=None, help="http: require X-Doorbell-Token or ?token=")
    sub = p.add_subparsers(dest="mode", required=True)

    def add_then(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--agent", choices=AGENT_CHOICES, help="named agent CLI; remaining args are the prompt")
        sp.add_argument("then", nargs=argparse.REMAINDER, help="command after --, or prompt with --agent")

    pid_p = sub.add_parser("pid", help="wait for an existing process")
    pid_p.add_argument("pid", type=int)
    add_then(pid_p)

    unit_p = sub.add_parser("unit", help="wait for a systemd unit's main PID")
    unit_p.add_argument("name")
    unit_p.add_argument("--system", action="store_true", help="system bus instead of --user")
    add_then(unit_p)

    cmd_p = sub.add_parser("cmd", help="run a command, wait for it, then ring")
    cmd_p.add_argument("--agent", choices=AGENT_CHOICES)
    cmd_p.add_argument("rest", nargs=argparse.REMAINDER)

    http_p = sub.add_parser("http", help="wait for one HTTP request, then ring")
    http_p.add_argument("bind", help="127.0.0.1:9876/hook")
    add_then(http_p)

    sub.add_parser("agents", help="list wired agent CLIs")
    return p


def split_watch_then(rest: Sequence[str]) -> tuple[list[str], list[str]]:
    argv = list(rest)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if "--" not in argv:
        fail("cmd: use: doorbell cmd -- WATCH... -- THEN...")
    i = argv.index("--")
    return argv[:i], argv[i + 1 :]


def detach_self() -> None:
    if os.fork() != 0:
        os._exit(0)
    os.setsid()
    if os.fork() != 0:
        os._exit(0)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        os.chdir("/")
    except OSError:
        pass
    try:
        fd = os.open(os.devnull, os.O_RDWR)
        os.dup2(fd, 0)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        if fd > 2:
            os.close(fd)
    except OSError:
        pass


def should_skip(wr: WaitResult, on_success: bool, on_failure: bool) -> bool:
    if wr.exit_code is None:
        return False
    if on_success and not on_failure:
        return wr.exit_code != 0
    if on_failure and not on_success:
        return wr.exit_code == 0
    return False


def plan_then(args: argparse.Namespace) -> Then:
    if args.mode == "cmd":
        _, then_raw = split_watch_then(args.rest)
        return resolve_then(args.agent, then_raw)
    return resolve_then(args.agent, args.then)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _main(argv)
    except DoorbellError as e:
        return int(e.code) if isinstance(e.code, int) else 2


def _main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mode == "agents":
        return print_agents()

    token = args.token or os.environ.get("DOORBELL_TOKEN") or None
    job = plan_then(args)
    if args.cwd and not os.path.isdir(args.cwd):
        fail(f"cwd is not a directory: {args.cwd}")

    if args.dry_run:
        if args.mode == "cmd":
            watch, _ = split_watch_then(args.rest)
            log("dry-run watch: " + " ".join(watch))
        elif args.mode == "pid":
            log(f"dry-run wait pid {args.pid}")
        elif args.mode == "unit":
            log(f"dry-run wait unit {args.name}")
        elif args.mode == "http":
            log(f"dry-run wait http {args.bind}")
        log("dry-run then: " + _fmt_argv(job.argv))
        return 0

    if args.detach:
        detach_self()

    timeout = args.timeout
    if args.mode == "pid":
        wr = wait_pid(args.pid, timeout=timeout)
    elif args.mode == "unit":
        wr = wait_unit(args.name, args.system, timeout=timeout)
    elif args.mode == "cmd":
        watch, _ = split_watch_then(args.rest)
        wr = wait_cmd(watch, timeout=timeout)
    elif args.mode == "http":
        wr = wait_http(args.bind, timeout=timeout, token=token)
    else:
        fail(f"unknown mode {args.mode}")

    if wr.timed_out and args.on_timeout == "fail":
        fail("timed out", 124)
    if should_skip(wr, args.on_success, args.on_failure):
        log("condition not met, not ringing")
        return wr.exit_code or 0

    job = apply_context(job, wr)
    rc = run_then(job, cwd=args.cwd)
    if wr.exit_code and rc == 0:
        return wr.exit_code
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
