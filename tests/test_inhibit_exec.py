"""Real tests for inhibit-exec against logind and systemd-inhibit."""

import os
import signal
import subprocess
import time
import unittest
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INHIBIT_EXEC = REPO_ROOT / "inhibit-exec"


def _list_inhibitors() -> str:
    res = subprocess.run(
        ["systemd-inhibit", "--list", "--no-pager"],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    return res.stdout


class TestInhibitExec(unittest.TestCase):
    def test_executable_bit(self):
        self.assertTrue(os.access(INHIBIT_EXEC, os.X_OK), "inhibit-exec must be executable")

    def test_exit_code_and_output_passthrough(self):
        res = subprocess.run(
            [str(INHIBIT_EXEC), "bash", "-c", "echo hello-inhibit && exit 42"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 42)
        self.assertEqual(res.stdout.strip(), "hello-inhibit")

    def test_missing_command_usage(self):
        res = subprocess.run(
            [str(INHIBIT_EXEC)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("usage:", res.stderr)

    def test_nohup_child_holds_idle_block_after_parent_exits(self):
        token = f"swtest-{uuid.uuid4().hex[:8]}"
        # Parent launches a short-lived nohup sleep (2.5s), prints its PID, and exits immediately.
        # The inhibitor fd is inherited by sleep, so logind keeps the idle block lock until sleep exits.
        launch = subprocess.run(
            [
                str(INHIBIT_EXEC),
                "--who",
                token,
                "--why",
                "inhibit-test",
                "--",
                "bash",
                "-c",
                "nohup sleep 2.0 >/dev/null 2>&1 & echo $!",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        child_pid = int(launch.stdout.strip())
        try:
            # Parent has already exited; verify lock is still held with WHAT=idle and MODE=block.
            listing = _list_inhibitors()
            matching = [line for line in listing.splitlines() if token in line]
            self.assertTrue(matching, f"expected {token!r} in systemd-inhibit --list:\n{listing}")
            fields = matching[0].split()
            # Columns: WHO UID USER PID COMM WHAT WHY... MODE
            self.assertEqual(fields[0], token)
            self.assertEqual(fields[5], "idle")
            self.assertEqual(fields[-1], "block")

            # Wait for the short sleep to finish and confirm the lock disappears.
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if token not in _list_inhibitors():
                    break
                time.sleep(0.2)
            self.assertNotIn(token, _list_inhibitors())
        finally:
            try:
                os.kill(child_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


if __name__ == "__main__":
    unittest.main()
