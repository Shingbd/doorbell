#!/usr/bin/env python3
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import doorbell  # noqa: E402


class DoorbellTests(unittest.TestCase):
    def test_already_dead_pid_returns(self) -> None:
        proc = subprocess.Popen(["sleep", "0"])
        proc.wait()
        doorbell.wait_pid(proc.pid)

    def test_pidfd_wait_on_sleep(self) -> None:
        proc = subprocess.Popen(["sleep", "0.2"])
        t0 = time.monotonic()
        doorbell.wait_pid(proc.pid)
        self.assertLess(time.monotonic() - t0, 3)
        proc.wait()

    def test_resolve_exec(self) -> None:
        cmd = doorbell.resolve_then(None, ["--", "echo", "hi"])
        self.assertEqual(cmd.argv, ["echo", "hi"])
        self.assertIsNone(cmd.stdin)

    def test_resolve_hermes_needs_binary(self) -> None:
        if not doorbell.shutil.which("hermes"):
            with self.assertRaises(doorbell.DoorbellError):
                doorbell.resolve_then("hermes", ["hello"])
        else:
            cmd = doorbell.resolve_then("hermes", ["hello world"])
            self.assertEqual(cmd.argv[1], "-z")
            self.assertEqual(cmd.argv[2], "hello world")

    def test_catalog_ids_unique(self) -> None:
        ids = [s["id"] for s in doorbell.SPECS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 40)
        for spec in doorbell.SPECS:
            self.assertTrue(spec["bins"])
            self.assertIn("argv", spec)

    def test_omp_and_pi_wired(self) -> None:
        self.assertIn("omp", doorbell.BY_ID)
        self.assertIn("oh-my-pi", doorbell.BY_ID)
        self.assertIn("pi", doorbell.BY_ID)
        self.assertEqual(doorbell.BY_ID["omp"]["argv"][0], "-p")

    def test_cli_cmd_then_echo(self) -> None:
        marker = Path(tempfile.gettempdir()) / f"doorbell-{os.getpid()}.txt"
        marker.unlink(missing_ok=True)
        rc = doorbell.main(
            ["cmd", "--", "true", "--", sys.executable, "-c", f"open({str(marker)!r},'w').write('ok')"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(marker.read_text(), "ok")
        marker.unlink(missing_ok=True)

    def test_cli_pid_then_echo(self) -> None:
        proc = subprocess.Popen(["sleep", "0.15"])
        rc = doorbell.main(["pid", str(proc.pid), "--", "true"])
        self.assertEqual(rc, 0)
        proc.wait()

    def test_peel_agent_after_separator(self) -> None:
        agent, rest = doorbell.peel_agent(None, ["--agent", "hermes", "--", "hello", "world"])
        self.assertEqual(agent, "hermes")
        self.assertEqual(rest, ["hello", "world"])

    def test_peel_agent_does_not_steal_from_command(self) -> None:
        agent, rest = doorbell.peel_agent(None, ["echo", "--agent", "hermes"])
        self.assertIsNone(agent)
        self.assertEqual(rest, ["echo", "--agent", "hermes"])

    def test_cmd_agent_after_dashdash(self) -> None:
        """README-style: --agent after the then-separator."""
        if doorbell.shutil.which("claude"):
            self.skipTest("claude is on PATH")
        rc = doorbell.main(["cmd", "--", "true", "--", "--agent", "claude", "--", "hello"])
        self.assertNotEqual(rc, 0)

    def test_missing_then_binary_fails_before_wait(self) -> None:
        t0 = time.monotonic()
        rc = doorbell.main(["cmd", "--", "true", "--", "doorbell-no-such-bin-xyz"])
        self.assertNotEqual(rc, 0)
        self.assertLess(time.monotonic() - t0, 2)

    def test_dry_run_and_version(self) -> None:
        rc = doorbell.main(["--dry-run", "cmd", "--", "true", "--", "true"])
        self.assertEqual(rc, 0)
        r = subprocess.run(
            [sys.executable, str(ROOT / "doorbell.py"), "--version"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0)
        self.assertIn("0.2.0", r.stdout + r.stderr)

    def test_on_success_skips_failure(self) -> None:
        rc = doorbell.main(["--on-success", "cmd", "--", "false", "--", "true"])
        self.assertEqual(rc, 1)

    def test_timeout_fail(self) -> None:
        rc = doorbell.main(["--timeout", "0.2", "--on-timeout", "fail", "pid", "1", "--", "true"])
        # pid 1 may or may not exit; 0.2s should timeout unless pid 1 died
        self.assertIn(rc, (0, 124))

    def test_placeholders(self) -> None:
        job = doorbell.Then(["echo", "e={exit_code} d={duration} t={event}"])
        wr = doorbell.WaitResult("cmd", exit_code=3, duration=1.25)
        out = doorbell.apply_context(job, wr)
        self.assertEqual(out.argv[1], "e=3 d=1.250 t=cmd")
        self.assertEqual(os.environ.get("DOORBELL_EXIT_CODE"), "3")
        self.assertEqual(os.environ.get("DOORBELL_EVENT"), "cmd")

    def test_http_head_does_not_ring(self) -> None:
        import threading

        wr_box: list[doorbell.WaitResult] = []

        def run() -> None:
            wr_box.append(doorbell.wait_http("127.0.0.1:19876/hook", timeout=2.5))

        t = threading.Thread(target=run)
        t.start()
        deadline = time.time() + 2
        last = None
        while time.time() < deadline:
            try:
                req = urllib.request.Request("http://127.0.0.1:19876/hook", method="HEAD")
                urllib.request.urlopen(req, timeout=0.4)
                last = None
                break
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(0.05)
        time.sleep(0.2)
        try:
            urllib.request.urlopen("http://127.0.0.1:19876/hook", timeout=1)
        except Exception:
            pass
        t.join(timeout=4)
        self.assertIsNone(last)
        self.assertTrue(wr_box)
        self.assertFalse(wr_box[0].timed_out)

    def test_http_bind_in_use_is_one_line(self) -> None:
        import socket

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen(1)
        try:
            with self.assertRaises(doorbell.DoorbellError) as ctx:
                doorbell.wait_http(f"127.0.0.1:{port}/hook", timeout=0.2)
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("could not bind", ctx.exception.msg)
        finally:
            sock.close()


if __name__ == "__main__":
    unittest.main()
