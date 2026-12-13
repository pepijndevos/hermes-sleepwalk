"""Real integration tests for hermes-sleepwalk (real bwrap, real files, real TCP/processes)."""

import concurrent.futures
import glob
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERMES_ROOT = Path.home() / ".hermes" / "hermes-agent"
SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"

for p in (str(HERMES_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sleepwalk import DesktopEnvironment, PiEnvironment, SleepwalkProvider, _rmtree  # noqa: E402

_FAKE_SSH = """#!/usr/bin/env bash
set -e
if [ -n "${FAKE_SSH_FAIL_ONCE:-}" ] && [ -f "$FAKE_SSH_FAIL_ONCE" ]; then
  rm -f "$FAKE_SSH_FAIL_ONCE"
  exit 255
fi
while [ $# -gt 0 ]; do
  case "$1" in
    -O) [ "${2:-}" = "exit" ] && exit 0; shift 2 ;;
    -o|-p|-i) shift 2 ;;
    -*) shift ;;
    *) shift; break ;;
  esac
done
exec bash -c "$*"
"""

_FAKE_INHIBIT = """#!/usr/bin/env bash
[ -n "${FAKE_INHIBIT_LOG:-}" ] && echo "$*" >> "$FAKE_INHIBIT_LOG"
while [ $# -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    --who|--why) shift 2 ;;
    *) break ;;
  esac
done
exec "$@"
"""

_LISTENER_SCRIPT = """#!/usr/bin/env python3
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1])))
s.listen(16)
while True:
    try:
        c, _ = s.accept()
        c.close()
    except OSError:
        break
"""

_WOL_SCRIPT = """#!/usr/bin/env python3
import socket, subprocess, sys, time
listener, port, count_file, pid_file, delay = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], float(sys.argv[5])
with open(count_file, "a") as f:
    f.write("wol\\n")
if delay:
    time.sleep(delay)
p = subprocess.Popen(
    [sys.executable, listener, str(port)],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
)
with open(pid_file, "a") as f:
    f.write(f"{p.pid}\\n")
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            break
    except OSError:
        time.sleep(0.05)
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestSleepwalk(unittest.TestCase):
    def setUp(self):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="sleepwalk-test-", dir=SCRATCH_BASE))
        self.hermes_home = self.root / "hermes_home"
        self.mirror = self.root / "mirror"
        self.desktop = self.root / "desktop"
        self.fakebin = self.root / "fakebin"
        self.wol_log = self.root / "wol.log"
        self.inhibit_log = self.root / "inhibit.log"
        self.pid_file = self.root / "listener.pids"
        for d in (self.hermes_home, self.mirror, self.fakebin):
            d.mkdir()

        (self.mirror / "hello.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.mirror / "sub").mkdir()
        (self.mirror / "sub" / "note.txt").write_text("from-mirror\n", encoding="utf-8")
        shutil.copytree(self.mirror, self.desktop)
        # Distinct marker in desktop's note.txt so tests can distinguish mirror reads from desktop reads.
        (self.desktop / "sub" / "note.txt").write_text("from-desktop\n", encoding="utf-8")

        _write_exec(self.fakebin / "ssh", _FAKE_SSH)
        _write_exec(self.fakebin / "inhibit-exec", _FAKE_INHIBIT)
        self.listener_script = _write_exec(self.root / "listen.py", _LISTENER_SCRIPT)
        self.wol_script = _write_exec(self.root / "wol.py", _WOL_SCRIPT)
        self.port = _free_port()
        self._tmp_before = set(glob.glob("/tmp/hermes-snap-*")) | set(glob.glob("/tmp/hermes_bg_*"))

        self._env_keys = (
            "PATH", "HERMES_HOME", "TERMINAL_ENV", "TERMINAL_CWD",
            "SLEEPWALK_MIRROR_DIR", "SLEEPWALK_DESKTOP_PATH", "SLEEPWALK_SSH_HOST",
            "SLEEPWALK_SSH_PORT", "SLEEPWALK_WOL_COMMAND", "SLEEPWALK_SSH_WAIT_TIMEOUT",
            "SLEEPWALK_INHIBIT_EXEC", "FAKE_INHIBIT_LOG", "FAKE_SSH_FAIL_ONCE",
        )
        self._saved_env = {k: os.environ.get(k) for k in self._env_keys}
        os.environ["PATH"] = f"{self.fakebin}:{os.environ.get('PATH', '')}"
        os.environ["HERMES_HOME"] = str(self.hermes_home)
        os.environ["TERMINAL_ENV"] = "sleepwalk"
        os.environ["TERMINAL_CWD"] = str(self.desktop)
        os.environ["SLEEPWALK_MIRROR_DIR"] = str(self.mirror)
        os.environ["SLEEPWALK_DESKTOP_PATH"] = str(self.desktop)
        os.environ["SLEEPWALK_SSH_HOST"] = "127.0.0.1"
        os.environ["SLEEPWALK_SSH_PORT"] = str(self.port)
        os.environ["SLEEPWALK_WOL_COMMAND"] = (
            f"{sys.executable} {self.wol_script} {self.listener_script} {self.port} {self.wol_log} {self.pid_file} 0"
        )
        os.environ["SLEEPWALK_SSH_WAIT_TIMEOUT"] = "5"
        os.environ["SLEEPWALK_INHIBIT_EXEC"] = "inhibit-exec"
        os.environ["FAKE_INHIBIT_LOG"] = str(self.inhibit_log)
        os.environ.pop("FAKE_SSH_FAIL_ONCE", None)

        import agent.terminal_env_registry as reg
        self.provider = SleepwalkProvider()
        reg.register_provider(self.provider)
        self._extra_envs = []

    def tearDown(self):
        try:
            from tools import file_tools, terminal_tool
            from tools.process_registry import process_registry
            for env in self._extra_envs:
                try:
                    env.cleanup()
                except Exception:
                    pass
            with terminal_tool._env_lock:
                for env in list(terminal_tool._active_environments.values()):
                    try:
                        env.cleanup()
                    except Exception:
                        pass
                terminal_tool._active_environments.clear()
                terminal_tool._last_activity.clear()
            with terminal_tool._session_cwd_lock:
                terminal_tool._session_cwd.clear()
            file_tools.clear_file_ops_cache()
            process_registry.kill_all()
        except Exception:
            pass
        if self.pid_file.is_file():
            for line in self.pid_file.read_text().splitlines():
                if line.strip().isdigit():
                    try:
                        os.kill(int(line), signal.SIGTERM)
                    except ProcessLookupError:
                        pass
        tmp_now = set(glob.glob("/tmp/hermes-snap-*")) | set(glob.glob("/tmp/hermes_bg_*"))
        for f in tmp_now - self._tmp_before:
            try:
                os.unlink(f)
            except OSError:
                pass
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _rmtree(self.root)

    def _wol_count(self) -> int:
        return len(self.wol_log.read_text().splitlines()) if self.wol_log.is_file() else 0

    def _active_env(self, task_id: str):
        from tools.terminal_tool import _active_environments, _resolve_container_task_id
        return _active_environments[_resolve_container_task_id(task_id)]

    def test_plugin_validates(self):
        from hermes_cli.plugin_validate import validate_plugin_dir
        report = validate_plugin_dir(REPO_ROOT / "sleepwalk")
        self.assertTrue(report.ok, f"validation failed: {report.failures}")

    def test_pi_phase_reads_mirror_and_never_modifies_it(self):
        from tools.file_tools import read_file_tool, search_tool
        from tools.terminal_tool import terminal_tool

        tid = "pi-read"
        r = json.loads(read_file_tool(str(self.desktop / "sub" / "note.txt"), task_id=tid))
        self.assertIn("from-mirror", r["content"])

        s = json.loads(search_tool(pattern="from-mirror", path=str(self.desktop), task_id=tid))
        self.assertGreaterEqual(s.get("total_count", 0), 1)

        t = json.loads(terminal_tool(command="cd sub && pwd && cat note.txt", task_id=tid))
        self.assertEqual(t["exit_code"], 0, t)
        self.assertIn(str(self.desktop / "sub"), t["output"])
        self.assertIn("from-mirror", t["output"])

        env = self._active_env(tid)
        self.assertIsInstance(env, PiEnvironment)
        self.assertIsNone(env._desktop)
        self.assertEqual(self._wol_count(), 0)
        self.assertEqual(list(env._work_root.glob("cmd-*")), [])
        self.assertEqual((self.mirror / "sub" / "note.txt").read_text(), "from-mirror\n")

    def test_write_file_switches_and_lands_on_desktop(self):
        from tools.file_tools import write_file_tool

        tid = "sw-write"
        target = self.desktop / "created.txt"
        res = json.loads(write_file_tool(str(target), "written-on-desktop\n", task_id=tid))
        self.assertIsNone(res.get("error"), res)
        self.assertEqual(target.read_text(), "written-on-desktop\n")
        self.assertFalse((self.mirror / "created.txt").exists())
        self.assertEqual(self._wol_count(), 1)
        self.assertIsNotNone(self._active_env(tid)._desktop)
        self.assertTrue(self.inhibit_log.is_file())

    def test_patch_switches_and_lands_on_desktop(self):
        from tools.file_tools import patch_tool

        tid = "sw-patch"
        res = json.loads(patch_tool(
            mode="replace", path=str(self.desktop / "hello.txt"),
            old_string="beta", new_string="BETA_DESKTOP", task_id=tid,
        ))
        self.assertTrue(res.get("success"), res)
        self.assertEqual((self.desktop / "hello.txt").read_text(), "alpha\nBETA_DESKTOP\ngamma\n")
        self.assertEqual((self.mirror / "hello.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertEqual(self._wol_count(), 1)
        self.assertIsNotNone(self._active_env(tid)._desktop)

    def test_shell_redirect_switches_and_lands_on_desktop(self):
        from tools.terminal_tool import terminal_tool

        tid = "sw-redir"
        r1 = json.loads(terminal_tool(command="cd sub && pwd", task_id=tid))
        self.assertEqual(r1["exit_code"], 0)
        self.assertEqual(self._wol_count(), 0)

        r2 = json.loads(terminal_tool(command="echo redirected > out.txt && cat note.txt", task_id=tid))
        self.assertEqual(r2["exit_code"], 0, r2)
        self.assertIn("from-desktop", r2["output"])
        self.assertEqual((self.desktop / "sub" / "out.txt").read_text().strip(), "redirected")
        self.assertFalse((self.mirror / "sub" / "out.txt").exists())
        self.assertEqual(self._wol_count(), 1)

    def test_masked_missing_command_switches(self):
        from tools.terminal_tool import terminal_tool

        tid = "sw-masked"
        res = json.loads(terminal_tool(command="echo run >> counter.txt; no_such_tool_999 || true", task_id=tid))
        self.assertEqual(res["exit_code"], 0, res)
        self.assertEqual(self._wol_count(), 1)
        self.assertIsNotNone(self._active_env(tid)._desktop)
        # Pi partial write was discarded so the command ran once on the desktop.
        self.assertEqual((self.desktop / "counter.txt").read_text().splitlines(), ["run"])
        self.assertFalse((self.mirror / "counter.txt").exists())

    def test_phase_pick_by_ssh_port(self):
        # Closed port -> PiEnvironment
        pi = self.provider.create_environment(cwd=str(self.desktop), timeout=30)
        self._extra_envs.append(pi)
        self.assertIsInstance(pi, PiEnvironment)

        # Open TCP port -> DesktopEnvironment directly (no WoL)
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.port))
        srv.listen(8)
        try:
            desk = self.provider.create_environment(cwd=str(self.desktop), timeout=30)
            self._extra_envs.append(desk)
            self.assertIsInstance(desk, DesktopEnvironment)
            self.assertEqual(self._wol_count(), 0)
            r = desk.execute("cat sub/note.txt")
            self.assertEqual(r["returncode"], 0)
            self.assertIn("from-desktop", r["output"])
        finally:
            srv.close()

    def test_concurrent_switching_calls_switch_once(self):
        os.environ["SLEEPWALK_WOL_COMMAND"] = (
            f"{sys.executable} {self.wol_script} {self.listener_script} {self.port} {self.wol_log} {self.pid_file} 0.2"
        )
        env = self.provider.create_environment(cwd=str(self.desktop), timeout=30)
        self._extra_envs.append(env)
        self.assertIsInstance(env, PiEnvironment)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(env.execute, "echo one > one.txt")
            f2 = pool.submit(env.execute, "echo two > two.txt")
            r1, r2 = f1.result(), f2.result()

        self.assertEqual(r1["returncode"], 0, r1)
        self.assertEqual(r2["returncode"], 0, r2)
        self.assertEqual(self._wol_count(), 1)
        self.assertEqual((self.desktop / "one.txt").read_text().strip(), "one")
        self.assertEqual((self.desktop / "two.txt").read_text().strip(), "two")
        self.assertEqual(list(env._work_root.glob("cmd-*")), [])

    def test_background_command_switches_immediately(self):
        from tools.process_registry import process_registry
        from tools.terminal_tool import terminal_tool

        tid = "sw-bg"
        res = json.loads(terminal_tool(command="cat sub/note.txt && echo bg-ok", background=True, task_id=tid))
        self.assertEqual(res.get("exit_code"), 0, res)
        self.assertEqual(self._wol_count(), 1)
        wait_res = process_registry.wait(res["session_id"], timeout=15)
        self.assertEqual(wait_res.get("exit_code"), 0, wait_res)
        self.assertIn("from-desktop", wait_res.get("output", ""))
        self.assertIn("bg-ok", wait_res.get("output", ""))

    def test_desktop_exit_255_wakes_and_retries_once(self):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.port))
        srv.listen(8)
        desk = self.provider.create_environment(cwd=str(self.desktop), timeout=30)
        self._extra_envs.append(desk)
        self.assertIsInstance(desk, DesktopEnvironment)
        srv.close()  # simulate desktop going back to sleep

        fail_flag = self.root / "fail_once"
        fail_flag.write_text("1")
        os.environ["FAKE_SSH_FAIL_ONCE"] = str(fail_flag)

        res = desk.execute("echo back-awake")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("back-awake", res["output"])
        self.assertEqual(self._wol_count(), 1)


if __name__ == "__main__":
    unittest.main()
