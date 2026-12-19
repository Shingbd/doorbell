#!/usr/bin/env python3
"""In-container smoke for doorbell. Exit 0 only if every check passes."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

src = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(src))
doorbell = [sys.executable, str(src / "doorbell.py")]


def run(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(args, capture_output=True, text=True)
    print(r.stderr, end="")
    if check and r.returncode != 0:
        raise SystemExit(f"FAIL {args}: {r.returncode}\n{r.stdout}{r.stderr}")
    return r


def main() -> int:
    print("== unittest ==")
    r = subprocess.run([sys.executable, str(src / "tests/test_doorbell.py"), "-v"])
    if r.returncode != 0:
        return r.returncode

    print("== cmd ==")
    run(doorbell + ["cmd", "--", "true", "--", "true"])

    print("== pid ==")
    proc = subprocess.Popen(["sleep", "0.4"])
    run(doorbell + ["pid", str(proc.pid), "--", "true"])
    proc.wait()

    print("== http ==")
    marker = Path("/tmp/doorbell-http-ok")
    marker.unlink(missing_ok=True)
    p = subprocess.Popen(
        doorbell
        + [
            "http",
            "127.0.0.1:9876/hook",
            "--",
            sys.executable,
            "-c",
            f"open({str(marker)!r},'w').write('hit')",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 8
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            urllib.request.urlopen("http://127.0.0.1:9876/hook", timeout=1)
            last_err = None
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.1)
    if last_err is not None:
        p.kill()
        raise SystemExit(f"http doorbell never accepted a request: {last_err}")
    rc = p.wait(timeout=5)
    err = p.stderr.read() if p.stderr else ""
    print(err, end="")
    if rc != 0:
        raise SystemExit(f"http doorbell rc={rc} {err}")
    if marker.read_text() != "hit":
        raise SystemExit(f"marker {marker} = {marker.read_text()!r}")

    print("== missing agent ==")
    r = run(doorbell + ["cmd", "--agent", "claude", "--", "true", "--", "hello"], check=False)
    if r.returncode == 0:
        raise SystemExit("expected missing claude CLI to fail")

    print("== pip wheel ==")
    import tempfile

    td = Path(tempfile.mkdtemp(prefix="doorbell-wheel-"))
    dist = td / "dist"
    dist.mkdir()
    wr = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", str(src), "-w", str(dist)],
        capture_output=True,
        text=True,
    )
    print(wr.stdout, wr.stderr, sep="")
    if wr.returncode != 0:
        raise SystemExit("pip wheel failed")
    wheels = list(dist.glob("*.whl"))
    if not wheels:
        raise SystemExit("no wheel produced")
    venv = td / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    py = venv / "bin" / "python"
    ir = subprocess.run([str(py), "-m", "pip", "install", str(wheels[0])], capture_output=True, text=True)
    print(ir.stdout, ir.stderr, sep="")
    if ir.returncode != 0:
        raise SystemExit("pip install wheel failed")
    db = venv / "bin" / "doorbell"
    for args in (["--version"], ["agents"]):
        r = subprocess.run([str(db), *args], capture_output=True, text=True)
        print(r.stdout, r.stderr, sep="")
        if r.returncode != 0:
            raise SystemExit(f"installed doorbell {args} failed: {r.stderr}")
        if "agents.json" in (r.stdout + r.stderr).lower() or "FileNotFoundError" in (r.stdout + r.stderr):
            raise SystemExit(f"installed doorbell still missing agents.json: {r.stderr}")

    print("ALL_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
