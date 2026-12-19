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
import subprocess
import sys
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent


def load_catalog() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    path = HERE / "agents.json"
    data = json.loads(path.read_text(encoding="utf-8"))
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
  doorbell pid 1234 --agent omp -- compile finished
  doorbell pid 1234 --agent pi -- compile finished
  doorbell unit bob-install.service --agent hermes -- bob build ended
  doorbell cmd -- make -j -- --agent claude -- make finished
  doorbell http 127.0.0.1:9876/hook --agent hermes -- webhook received
  doorbell agents              # all wired CLIs; * = binary on PATH

Bare `--` runs any command. Detach with: systemd-run --user doorbell ...
"""


def log(msg: str) -> None:
    print(f"doorbell: {msg}", file=sys.stderr, flush=True)


def wait_pid(pid: int) -> None:
    if pid <= 0:
        raise SystemExit("doorbell: pid must be > 0")
    if not hasattr(os, "pidfd_open"):
        raise SystemExit("doorbell: pidfd_open missing (need Linux + Python 3.9+)")
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        log(f"pid {pid} already gone")
        return
    try:
        log(f"waiting pidfd pid={pid}")
        select.select([fd], [], [])
        log(f"pid {pid} exited")
    finally:
        os.close(fd)


def unit_main_pid(name: str, system: bool) -> int:
    cmd = ["systemctl"]
    if not system:
        cmd.append("--user")
    cmd += ["show", "-p", "MainPID", "--value", name]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip() or f"exit {r.returncode}"
        raise SystemExit(f"doorbell: systemctl show {name}: {err}")
    lines = (r.stdout or "").strip().splitlines()
    if not lines:
        return 0
    try:
        return int(lines[-1])
    except ValueError:
        return 0


def wait_unit(name: str, system: bool) -> None:
    pid = unit_main_pid(name, system)
    if pid <= 0:
        log(f"unit {name} has no MainPID (already inactive)")
        return
    wait_pid(pid)


def wait_cmd(argv: Sequence[str]) -> int:
    if not argv:
        raise SystemExit("doorbell cmd: need a command before --")
    log("running: " + " ".join(argv))
    proc = subprocess.Popen(argv)
    rc = proc.wait()
    log(f"command exited {rc}")
    return rc


def wait_http(bind: str) -> None:
    raw = bind if "://" in bind else "http://" + bind
    u = urlparse(raw)
    host = u.hostname or "127.0.0.1"
    port = u.port or 9876
    path = u.path or "/"

    class Once(BaseHTTPRequestHandler):
        hit = False

        def log_message(self, fmt: str, *args: object) -> None:
            log("http " + (fmt % args))

        def _ok(self) -> None:
            if self.path.split("?", 1)[0] != path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}\n')
            Once.hit = True

        def do_GET(self) -> None:  # noqa: N802
            self._ok()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._ok()

    httpd = HTTPServer((host, port), Once)
    log(f"listening http://{host}:{port}{path}")
    while not Once.hit:
        httpd.handle_request()
    httpd.server_close()
    log("http hit, continuing")


@dataclass
class Then:
    argv: list[str]
    stdin: str | None = None


def resolve_bin(spec: dict[str, Any]) -> str:
    tried = spec["bins"]
    for name in tried:
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit(
        f"doorbell: {spec['id']} CLI not on PATH (looked for {', '.join(tried)}; install that agent)"
    )


def resolve_then(agent: str | None, then: Sequence[str]) -> Then:
    argv = list(then)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        raise SystemExit("doorbell: nothing to run after the wait (need -- cmd or --agent)")
    if not agent:
        return Then(argv)
    spec = BY_ID.get(agent)
    if not spec:
        raise SystemExit(f"doorbell: unknown agent {agent!r} (doorbell agents)")
    prompt = " ".join(argv)
    exe = resolve_bin(spec)
    if spec.get("stdin"):
        extra = [p.replace("{prompt}", prompt) for p in (spec.get("argv") or []) if p != "{prompt}"]
        return Then([exe, *extra], stdin=prompt)
    filled = [p.replace("{prompt}", prompt) for p in spec["argv"]]
    return Then([exe, *filled])


def run_then(job: Then) -> int:
    log("starting: " + " ".join(job.argv))
    r = subprocess.run(job.argv, input=job.stdin, text=job.stdin is not None)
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
        raise SystemExit("doorbell cmd: use: doorbell cmd -- WATCH... -- THEN...")
    i = argv.index("--")
    return argv[:i], argv[i + 1 :]


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mode == "agents":
        return print_agents()
    watch_rc = 0
    if args.mode == "pid":
        wait_pid(args.pid)
        then = resolve_then(args.agent, args.then)
    elif args.mode == "unit":
        wait_unit(args.name, args.system)
        then = resolve_then(args.agent, args.then)
    elif args.mode == "cmd":
        watch, then_raw = split_watch_then(args.rest)
        watch_rc = wait_cmd(watch)
        then = resolve_then(args.agent, then_raw)
    elif args.mode == "http":
        wait_http(args.bind)
        then = resolve_then(args.agent, args.then)
    else:
        raise SystemExit(f"doorbell: unknown mode {args.mode}")
    rc = run_then(then)
    if watch_rc and rc == 0:
        return watch_rc
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
