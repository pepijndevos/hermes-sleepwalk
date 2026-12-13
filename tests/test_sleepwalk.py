"""Real integration tests for hermes-sleepwalk (real bwrap, real files, real TCP/sshd/processes)."""

import concurrent.futures
import getpass
import glob
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERMES_ROOT = Path.home() / ".hermes" / "hermes-agent"
SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"

for p in (str(HERMES_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sleepwalk import DEFAULT_ALLOWLIST, DesktopEnvironment, PiEnvironment, SleepwalkProvider, _rmtree  # noqa: E402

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

_SSHD_WOL_SCRIPT = """#!/usr/bin/env python3
import socket, subprocess, sys, time
sshd_bin, cfg, port, count_file, pid_file = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]
with open(count_file, "a") as f:
    f.write("wol\\n")
p = subprocess.Popen(
    [sshd_bin, "-D", "-e", "-f", cfg],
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


def _snapshot_tree(root: Path) -> dict[str, tuple[int, bytes | str | None]]:
    """Capture relative paths, exact lstat modes, and file bytes or symlink targets."""
    snap: dict[str, tuple[int, bytes | str | None]] = {".": (os.lstat(root).st_mode, None)}
    for cur, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            full = Path(cur) / name
            rel = str(full.relative_to(root))
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                data: bytes | str | None = os.readlink(full)
            elif stat.S_ISREG(st.st_mode):
                data = full.read_bytes()
            else:
                data = None
            snap[rel] = (st.st_mode, data)
    return snap


def _descendant_pids(root_pid: int) -> list[int]:
    out, stack = [], [root_pid]
    while stack:
        pid = stack.pop()
        res = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True)
        for tok in res.stdout.split():
            child = int(tok)
            out.append(child)
            stack.append(child)
    return out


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
            "SLEEPWALK_SSH_USER", "SLEEPWALK_SSH_PORT", "SLEEPWALK_SSH_KEY",
            "SLEEPWALK_WOL_COMMAND", "SLEEPWALK_SSH_WAIT_TIMEOUT",
            "SLEEPWALK_INHIBIT_EXEC", "SLEEPWALK_ALLOWLIST",
            "FAKE_INHIBIT_LOG", "FAKE_SSH_FAIL_ONCE",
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
        for k in ("SLEEPWALK_SSH_USER", "SLEEPWALK_SSH_KEY", "SLEEPWALK_ALLOWLIST", "FAKE_SSH_FAIL_ONCE"):
            os.environ.pop(k, None)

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
                    pid = int(line)
                    for p in (*_descendant_pids(pid), pid):
                        try:
                            os.kill(p, signal.SIGKILL)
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

    def _new_pi_env(self) -> PiEnvironment:
        env = self.provider.create_environment(cwd=str(self.desktop), timeout=30)
        self._extra_envs.append(env)
        self.assertIsInstance(env, PiEnvironment)
        return env

    def _open_port_desktop_env(self) -> tuple[DesktopEnvironment, socket.socket]:
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.port))
        srv.listen(8)
        desk = self.provider.create_environment(cwd=str(self.desktop), timeout=30)
        self._extra_envs.append(desk)
        self.assertIsInstance(desk, DesktopEnvironment)
        return desk, srv

    def test_plugin_validates(self):
        from hermes_cli.plugin_validate import validate_plugin_dir
        report = validate_plugin_dir(REPO_ROOT / "sleepwalk")
        self.assertTrue(report.ok, f"validation failed: {report.failures}")

    def test_pi_phase_reads_mirror_and_never_modifies_it(self):
        from tools.file_tools import read_file_tool, search_tool
        from tools.terminal_tool import terminal_tool

        before = _snapshot_tree(self.mirror)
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
        self.assertEqual(_snapshot_tree(self.mirror), before)

    def test_mirror_contents_and_modes_unchanged_after_writes_deletes_and_symlink_moves(self):
        # Finding 1: _rmtree must never chmod host dirs through symlinks.
        ext_dir = self.root / "ext_target"
        ext_dir.mkdir()
        ext_dir.chmod(0o755)
        self.mirror.chmod(0o755)
        (self.mirror / "dirlink").symlink_to(ext_dir)
        (self.desktop / "dirlink").symlink_to(ext_dir)
        before_mirror = _snapshot_tree(self.mirror)

        # 1. Symlink move puts a dir symlink into overlay upper; ext_target must keep 0o755.
        env1 = self._new_pi_env()
        r1 = env1.execute("mv dirlink dirlink2")
        self.assertEqual(r1["returncode"], 0, r1)
        self.assertEqual(stat.S_IMODE(ext_dir.stat().st_mode), 0o755)

        # 2. Absolute-path symlink to mirror itself in upper; mirror must keep 0o755.
        port2 = _free_port()
        os.environ["SLEEPWALK_SSH_PORT"] = str(port2)
        os.environ["SLEEPWALK_WOL_COMMAND"] = (
            f"{sys.executable} {self.wol_script} {self.listener_script} {port2} {self.wol_log} {self.pid_file} 0"
        )
        env2 = self._new_pi_env()
        r2 = env2.execute(f"/usr/bin/ln -s {self.mirror} mlink")
        self.assertEqual(r2["returncode"], 0, r2)
        self.assertEqual(stat.S_IMODE(self.mirror.stat().st_mode), 0o755)

        # 3. Write and delete on a fresh Pi env; mirror contents & modes stay identical.
        port3 = _free_port()
        os.environ["SLEEPWALK_SSH_PORT"] = str(port3)
        os.environ["SLEEPWALK_WOL_COMMAND"] = (
            f"{sys.executable} {self.wol_script} {self.listener_script} {port3} {self.wol_log} {self.pid_file} 0"
        )
        env3 = self._new_pi_env()
        r3 = env3.execute("echo changed > hello.txt && rm sub/note.txt")
        self.assertEqual(r3["returncode"], 0, r3)
        self.assertFalse((self.desktop / "sub" / "note.txt").exists())
        self.assertEqual(_snapshot_tree(self.mirror), before_mirror)
        self.assertEqual(stat.S_IMODE(ext_dir.stat().st_mode), 0o755)

    def test_write_outside_desktop_path_fails_loudly_without_wake(self):
        # Finding 2: --remount-ro / makes writes outside desktop_path fail loudly with no WoL.
        from tools.file_tools import write_file_tool

        tid = "pi-ro-outside"
        outside = self.root / "outside.txt"
        res = json.loads(write_file_tool(str(outside), "nope\n", task_id=tid))
        self.assertTrue(res.get("error"), res)
        self.assertFalse(outside.exists())

        env = self._active_env(tid)
        shell_res = env.execute(f"echo nope > {outside}")
        self.assertNotEqual(shell_res["returncode"], 0)
        self.assertIn("Read-only file system", shell_res["output"])
        self.assertFalse(outside.exists())
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

    def test_tmp_persists_across_pi_commands_and_hermes_spill_works(self):
        # Finding 3: per-session work_root/tmp bound at /tmp persists across Pi commands.
        from tools.tool_result_storage import _write_to_sandbox

        env = self._new_pi_env()
        w = env.execute("echo persist-me > /tmp/a.txt")
        self.assertEqual(w["returncode"], 0, w)
        r = env.execute("cat /tmp/a.txt")
        self.assertEqual(r["returncode"], 0, r)
        self.assertEqual(r["output"].strip(), "persist-me")
        self.assertFalse(Path("/tmp/a.txt").exists())

        # Hermes spill storage writes to /tmp/hermes-results and reads it back on the next command.
        spill_path = f"{env.get_temp_dir()}/hermes-results/spill-test.txt"
        self.assertTrue(_write_to_sandbox("spilled-payload\n", spill_path, env))
        r2 = env.execute(f"cat {spill_path}")
        self.assertEqual(r2["returncode"], 0, r2)
        self.assertEqual(r2["output"].strip(), "spilled-payload")
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

    def test_real_backend_probe_does_not_wake(self):
        # Finding 4: Hermes' system-prompt backend probe uses uname and must not trigger WoL.
        from agent.prompt_builder import _BACKEND_PROBE_CMD

        env = self._new_pi_env()
        res = env.execute(_BACKEND_PROBE_CMD, timeout=4)
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("os=", res["output"])
        self.assertIn("kernel=", res["output"])
        self.assertNotIn("unknown", res["output"])
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

    def test_command_v_type_hash_missing_switches(self):
        # Finding 5: command -v / type / hash misses set cnf flag; allowlisted lookups stay on Pi.
        env_ok = self._new_pi_env()
        stay = env_ok.execute("command -v cat >/dev/null && type cat >/dev/null && hash cat && echo stayed")
        self.assertEqual(stay["returncode"], 0, stay)
        self.assertIn("stayed", stay["output"])
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env_ok._desktop)

        # execute_code's exact python3 check switches and succeeds on the desktop.
        py_res = env_ok.execute("command -v python3 >/dev/null 2>&1 && echo OK", cwd="/", timeout=15)
        self.assertEqual(py_res["returncode"], 0, py_res)
        self.assertIn("OK", py_res["output"])
        self.assertEqual(self._wol_count(), 1)
        self.assertIsNotNone(env_ok._desktop)

        # Masked command -v, type, and hash misses each switch on fresh Pi envs.
        for cmd in (
            "command -v no_such_git_999 || echo missing",
            "type python3 >/dev/null 2>&1 || echo missing",
            "hash python3 2>/dev/null || echo missing",
        ):
            port = _free_port()
            os.environ["SLEEPWALK_SSH_PORT"] = str(port)
            os.environ["SLEEPWALK_WOL_COMMAND"] = (
                f"{sys.executable} {self.wol_script} {self.listener_script} {port} {self.wol_log} {self.pid_file} 0"
            )
            before_wol = self._wol_count()
            env = self._new_pi_env()
            res = env.execute(cmd)
            self.assertEqual(res["returncode"], 0, (cmd, res))
            self.assertEqual(self._wol_count(), before_wol + 1, cmd)
            self.assertIsNotNone(env._desktop, cmd)

    def test_exit_126_switches_except_wrapper_cd_failure(self):
        # Mirror loses exec bit (0o644) while desktop has it (0o755): switches and runs on desktop.
        (self.mirror / "run.sh").write_text("#!/usr/bin/env bash\necho from-mirror-sh\n", encoding="utf-8")
        (self.mirror / "run.sh").chmod(0o644)
        _write_exec(self.desktop / "run.sh", "#!/usr/bin/env bash\necho from-desktop-sh\n")

        # Wrapper's own failed cd exits 126 without cwd_observed -> must NOT switch.
        env = self._new_pi_env()
        bad_cd = env.execute("echo hi", cwd=str(self.desktop / "no-such-dir"))
        self.assertEqual(bad_cd["returncode"], 126, bad_cd)
        self.assertFalse(bad_cd.get("cwd_observed"))
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

        # Command hitting exit 126 has cwd_observed -> switches and runs on desktop.
        res = env.execute("./run.sh")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("from-desktop-sh", res["output"])
        self.assertEqual(self._wol_count(), 1)
        self.assertIsNotNone(env._desktop)

    def test_interrupted_pi_command_does_not_switch(self):
        from tools.interrupt import set_interrupt

        os.environ["SLEEPWALK_ALLOWLIST"] = " ".join((*DEFAULT_ALLOWLIST, "sleep"))
        env = self._new_pi_env()
        main_tid = threading.current_thread().ident
        timer = threading.Timer(0.25, set_interrupt, args=(True, main_tid))
        timer.start()
        try:
            res = env.execute("echo partial > partial.txt && sleep 5")
        finally:
            timer.cancel()
            set_interrupt(False, main_tid)

        self.assertTrue(res.get("hermes_interrupted"), res)
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)
        self.assertFalse((self.desktop / "partial.txt").exists())
        self.assertFalse((self.mirror / "partial.txt").exists())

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

    def test_explicit_workdir_preserved_across_switch(self):
        from tools.terminal_tool import terminal_tool

        tid = "sw-workdir"
        r = json.loads(terminal_tool(
            command="echo wd-ok > wd.txt && cat note.txt",
            workdir=str(self.desktop / "sub"),
            task_id=tid,
        ))
        self.assertEqual(r["exit_code"], 0, r)
        self.assertIn("from-desktop", r["output"])
        self.assertEqual((self.desktop / "sub" / "wd.txt").read_text().strip(), "wd-ok")
        self.assertEqual(self._active_env(tid).cwd, str(self.desktop))
        self.assertEqual(self._wol_count(), 1)

    def test_masked_missing_command_switches(self):
        from tools.terminal_tool import terminal_tool

        tid = "sw-masked"
        res = json.loads(terminal_tool(command="echo run >> counter.txt; no_such_tool_999 || true", task_id=tid))
        self.assertEqual(res["exit_code"], 0, res)
        self.assertEqual(self._wol_count(), 1)
        self.assertIsNotNone(self._active_env(tid)._desktop)
        self.assertEqual((self.desktop / "counter.txt").read_text().splitlines(), ["run"])
        self.assertFalse((self.mirror / "counter.txt").exists())

    def test_phase_pick_by_ssh_port(self):
        pi = self._new_pi_env()
        self.assertIsInstance(pi, PiEnvironment)

        desk, srv = self._open_port_desktop_env()
        try:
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
        env = self._new_pi_env()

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
        self.assertTrue(self.inhibit_log.is_file())
        self.assertIn("hermes_bg_", self.inhibit_log.read_text())

    def test_command_exiting_255_runs_once_without_retry(self):
        # Finding 6: a command that itself exits 255 emits cwd_observed and must not re-run.
        desk, srv = self._open_port_desktop_env()
        try:
            res = desk.execute("echo run >> count255.txt; (exit 255)")
            self.assertEqual(res["returncode"], 255, res)
            self.assertTrue(res.get("cwd_observed"))
            self.assertEqual((self.desktop / "count255.txt").read_text().splitlines(), ["run"])
            self.assertEqual(self._wol_count(), 0)
        finally:
            srv.close()

    def test_desktop_exit_255_wakes_and_retries_once(self):
        desk, srv = self._open_port_desktop_env()
        srv.close()  # simulate desktop going back to sleep

        fail_flag = self.root / "fail_once"
        fail_flag.write_text("1")
        os.environ["FAKE_SSH_FAIL_ONCE"] = str(fail_flag)

        res = desk.execute("echo back-awake")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("back-awake", res["output"])
        self.assertEqual(self._wol_count(), 1)

    def test_real_sshd_keepalive_detects_sleep_and_rewakes(self):
        # Finding 7: real unprivileged sshd + real ssh ControlMaster; SIGSTOP session simulates sleep.
        sshd_bin = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.isfile("/usr/sbin/sshd") else "")
        real_ssh = shutil.which("ssh", path="/usr/bin:/bin")
        if not sshd_bin or not real_ssh:
            self.skipTest("unprivileged sshd/ssh not available")

        host_key, user_key = self.root / "host_key", self.root / "user_key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(user_key)], check=True)
        auth_keys = self.root / "authorized_keys"
        auth_keys.write_text((self.root / "user_key.pub").read_text(), encoding="utf-8")
        auth_keys.chmod(0o600)

        sshd_cfg = self.root / "sshd_config"
        sshd_cfg.write_text(
            f"Port {self.port}\nListenAddress 127.0.0.1\nHostKey {host_key}\n"
            f"AuthorizedKeysFile {auth_keys}\nPidFile {self.root / 'sshd.pid'}\n"
            "StrictModes no\nUsePAM no\nPasswordAuthentication no\n"
            "KbdInteractiveAuthentication no\nPubkeyAuthentication yes\nLogLevel ERROR\n",
            encoding="utf-8",
        )
        # Wrap real ssh only to isolate known_hosts inside scratch and verify ServerAlive flags.
        ssh_args_log = self.root / "real_ssh_args.log"
        known_hosts = self.root / "known_hosts"
        _write_exec(
            self.fakebin / "ssh",
            f"#!/usr/bin/env bash\necho \"$*\" >> {ssh_args_log}\n"
            f"exec {real_ssh} -o UserKnownHostsFile={known_hosts} -o StrictHostKeyChecking=no \"$@\"\n",
        )
        sshd_wol = _write_exec(self.root / "sshd_wol.py", _SSHD_WOL_SCRIPT)

        sshd_proc = subprocess.Popen(
            [sshd_bin, "-D", "-e", "-f", str(sshd_cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        session_pids: list[int] = []
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", self.port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)

            os.environ["SLEEPWALK_SSH_USER"] = getpass.getuser()
            os.environ["SLEEPWALK_SSH_KEY"] = str(user_key)
            os.environ["SLEEPWALK_INHIBIT_EXEC"] = str(self.fakebin / "inhibit-exec")
            os.environ["SLEEPWALK_WOL_COMMAND"] = (
                f"{sys.executable} {sshd_wol} {sshd_bin} {sshd_cfg} {self.port} {self.wol_log} {self.pid_file}"
            )

            desk = self.provider.create_environment(cwd=str(self.desktop), timeout=25)
            self._extra_envs.append(desk)
            self.assertIsInstance(desk, DesktopEnvironment)
            r1 = desk.execute("echo before-sleep")
            self.assertEqual(r1["returncode"], 0, r1)
            self.assertIn("before-sleep", r1["output"])

            args_text = ssh_args_log.read_text()
            self.assertIn("ServerAliveInterval=5", args_text)
            self.assertIn("ServerAliveCountMax=2", args_text)

            # Freeze the active sshd session (existing TCP goes silent) and stop the listener (port closed).
            session_pids = _descendant_pids(sshd_proc.pid)
            self.assertTrue(session_pids, "expected live sshd session child for ControlMaster")
            for pid in session_pids:
                os.kill(pid, signal.SIGSTOP)
            sshd_proc.kill()
            sshd_proc.wait(timeout=3)

            t0 = time.monotonic()
            r2 = desk.execute("echo after-wake", timeout=25)
            elapsed = time.monotonic() - t0
            self.assertEqual(r2["returncode"], 0, r2)
            self.assertIn("after-wake", r2["output"])
            self.assertEqual(self._wol_count(), 1)
            self.assertLess(elapsed, 20.0)
        finally:
            for pid in session_pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                sshd_proc.kill()
                sshd_proc.wait(timeout=3)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
