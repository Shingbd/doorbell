#!/usr/bin/env python3
import os
import subprocess
import sys
import tempfile
import time
import unittest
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
            with self.assertRaises(SystemExit):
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


if __name__ == "__main__":
    unittest.main()
