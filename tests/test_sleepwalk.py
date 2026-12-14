"""Real integration tests for hermes-sleepwalk (real overlayfs, files, TCP/sshd/processes, Syncthing)."""

import concurrent.futures
import contextlib
import getpass
import glob
import json
import os
import shlex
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
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERMES_ROOT = Path.home() / ".hermes" / "hermes-agent"
SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"

for p in (str(HERMES_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sleepwalk import DEFAULT_ALLOWLIST, DesktopEnvironment, PiEnvironment, SleepwalkProvider, _rmtree  # noqa: E402
from tools.environments.base import EnvironmentConnectionError  # noqa: E402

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
port, count_file, pid_file, delay, *cmd = sys.argv[1:]
port, delay = int(port), float(delay)
with open(count_file, "a") as f:
    f.write("wol\\n")
if delay:
    time.sleep(delay)
p = subprocess.Popen(
    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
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


class _FixedSyncthing(ThreadingHTTPServer):
    """Real HTTP endpoint answering 'mirror fresh, desktop complete' and recording scanned subs."""

    def __init__(self):
        self.scans: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply({
                    "/rest/db/status": {"needTotalItems": 0}, "/rest/system/status": {"myID": "PI"},
                    "/rest/config/folders/code": {"devices": [{"deviceID": "PI"}, {"deviceID": "DESKTOP"}]},
                }.get(urllib.parse.urlparse(self.path).path, {"completion": 100, "needItems": 0, "needDeletes": 0}))

            def do_POST(self):
                self.server.scans += urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("sub", [])
                self._reply({})

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _until(fn, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError, KeyError, ValueError):
            if val := fn():
                return val
        time.sleep(0.2)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _wait_port(port: int, timeout: float = 5.0) -> None:
    _until(lambda: socket.create_connection(("127.0.0.1", port), timeout=0.1).close() or True, timeout, f"port {port}")


def _write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[int, bytes | str | None]]:
    """Relative paths -> (lstat mode, file bytes or symlink target)."""
    snap: dict[str, tuple[int, bytes | str | None]] = {}
    for cur, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            full = Path(cur) / name
            st = os.lstat(full)
            data = os.readlink(full) if stat.S_ISLNK(st.st_mode) else full.read_bytes() if stat.S_ISREG(st.st_mode) else None
            snap[str(full.relative_to(root))] = (st.st_mode, data)
    return snap


def _descendant_pids(root_pid: int) -> list[int]:
    out, stack = [], [root_pid]
    while stack:
        res = subprocess.run(["pgrep", "-P", str(stack.pop())], capture_output=True, text=True)
        for tok in res.stdout.split():
            out.append(int(tok))
            stack.append(int(tok))
    return out


class _Base(unittest.TestCase):
    def setUp(self):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="sleepwalk-test-", dir=SCRATCH_BASE))
        self.mirror, self.desktop, self.fakebin = self.root / "mirror", self.root / "desktop", self.root / "fakebin"
        self.wol_log, self.inhibit_log, self.pid_file = self.root / "wol.log", self.root / "inhibit.log", self.root / "pids"
        for d in (self.root / "hermes_home", self.mirror, self.fakebin, self.root / "work"):
            d.mkdir()

        (self.mirror / "hello.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (self.mirror / "sub").mkdir()
        (self.mirror / "sub" / "note.txt").write_text("from-mirror\n", encoding="utf-8")
        # desktop_path (self.desktop) is a symlink to overlay_mount, as the plugin makes it on the Pi. The
        # fake desktop's files live at overlay_mount, like the desktop's reverse symlink; Pi commands mount
        # their private overlay over it.
        self.mnt = self.root / "mnt" / "sleepwalk" / "code"
        shutil.copytree(self.mirror, self.mnt)
        self.desktop.symlink_to(self.mnt)
        (self.desktop / "sub" / "note.txt").write_text("from-desktop\n", encoding="utf-8")

        _write_exec(self.fakebin / "ssh", _FAKE_SSH)
        _write_exec(self.fakebin / "inhibit-exec", _FAKE_INHIBIT)
        self.listener_script = _write_exec(self.root / "listen.py", _LISTENER_SCRIPT)
        self.wol_script = _write_exec(self.root / "wol.py", _WOL_SCRIPT)
        self.port = _free_port()
        self.syncthing = _FixedSyncthing()
        self._tmp_before = set(glob.glob("/tmp/hermes-snap-*")) | set(glob.glob("/tmp/hermes_bg_*"))

        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith(("SLEEPWALK_", "FAKE_"))}
        self._saved_env.update({k: os.environ.get(k) for k in ("PATH", "HERMES_HOME", "TERMINAL_ENV", "TERMINAL_CWD")})
        for k in list(os.environ):
            if k.startswith(("SLEEPWALK_", "FAKE_")):
                del os.environ[k]
        os.environ.update({
            "PATH": f"{self.fakebin}:{os.environ.get('PATH', '')}", "HERMES_HOME": str(self.root / "hermes_home"),
            "TERMINAL_ENV": "sleepwalk", "TERMINAL_CWD": str(self.desktop),
            "SLEEPWALK_MIRROR_DIR": str(self.mirror), "SLEEPWALK_DESKTOP_PATH": str(self.desktop),
            "SLEEPWALK_OVERLAY_MOUNT": str(self.mnt),
            "SLEEPWALK_WORK_DIR": str(self.root / "work"), "SLEEPWALK_SSH_HOST": "127.0.0.1",
            "SLEEPWALK_SSH_WAIT_TIMEOUT": "5", "SLEEPWALK_INHIBIT_EXEC": "inhibit-exec",
            "SLEEPWALK_SYNCTHING_URL": f"http://127.0.0.1:{self.syncthing.server_port}",
            "SLEEPWALK_SYNCTHING_API_KEY": "k", "SLEEPWALK_SYNCTHING_FOLDER": "code",
            "SLEEPWALK_DESKTOP_DEVICE_ID": "DESKTOP", "SLEEPWALK_SYNC_WAIT_TIMEOUT": "5",
            "FAKE_INHIBIT_LOG": str(self.inhibit_log),
        })
        self._set_wol(self.port)

        import agent.terminal_env_registry as reg
        self.provider = SleepwalkProvider()
        reg.register_provider(self.provider)
        self._extra_envs = []

    def tearDown(self):
        with contextlib.suppress(Exception):
            from tools import file_tools, terminal_tool
            from tools.process_registry import process_registry
            for env in self._extra_envs:
                with contextlib.suppress(Exception):
                    env.cleanup()
            with terminal_tool._env_lock:
                for env in list(terminal_tool._active_environments.values()):
                    with contextlib.suppress(Exception):
                        env.cleanup()
                terminal_tool._active_environments.clear()
                terminal_tool._last_activity.clear()
            with terminal_tool._session_cwd_lock:
                terminal_tool._session_cwd.clear()
            file_tools.clear_file_ops_cache()
            process_registry.kill_all()
        self.syncthing.shutdown()
        self.syncthing.server_close()
        if self.pid_file.is_file():
            for pid in map(int, self.pid_file.read_text().split()):
                for p in (*_descendant_pids(pid), pid):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(p, signal.SIGKILL)
        tmp_now = set(glob.glob("/tmp/hermes-snap-*")) | set(glob.glob("/tmp/hermes_bg_*"))
        for f in tmp_now - self._tmp_before:
            with contextlib.suppress(OSError):
                os.unlink(f)
        for k in list(os.environ):
            if k.startswith(("SLEEPWALK_", "FAKE_")):
                del os.environ[k]
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _rmtree(self.root)

    def _set_wol(self, port: int | None = None, *, delay: float = 0, cmd: list[str] | None = None) -> int:
        port = self.port if port is None else port
        target = cmd or [sys.executable, str(self.listener_script), str(port)]
        os.environ["SLEEPWALK_SSH_PORT"] = str(port)
        os.environ["SLEEPWALK_WOL_COMMAND"] = shlex.join(
            [sys.executable, str(self.wol_script), str(port), str(self.wol_log), str(self.pid_file), str(delay), *target]
        )
        return port

    def _wol_count(self) -> int:
        return len(self.wol_log.read_text().splitlines()) if self.wol_log.is_file() else 0

    def _active_env(self, task_id: str):
        from tools.terminal_tool import _active_environments, _resolve_container_task_id
        return _active_environments[_resolve_container_task_id(task_id)]

    def _new_pi_env(self, *, fresh_port: bool = False, cwd: str | None = None) -> PiEnvironment:
        if fresh_port:
            self._set_wol(_free_port())
        env = self.provider.create_environment(cwd=str(self.desktop) if cwd is None else cwd, timeout=30)
        self._extra_envs.append(env)
        self.assertIsInstance(env, PiEnvironment)
        return env

    def _open_port_desktop_env(self, cwd: str | None = None) -> tuple[DesktopEnvironment, socket.socket]:
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.port))
        srv.listen(8)
        desk = self.provider.create_environment(cwd=str(self.desktop) if cwd is None else cwd, timeout=30)
        self._extra_envs.append(desk)
        self.assertIsInstance(desk, DesktopEnvironment)
        return desk, srv


class TestSleepwalk(_Base):
    def test_plugin_validates(self):
        from hermes_cli.plugin_validate import validate_plugin_dir
        report = validate_plugin_dir(REPO_ROOT / "sleepwalk")
        self.assertTrue(report.ok, f"validation failed: {report.failures}")

    def test_desktop_path_symlink_to_overlay_mount(self):
        self.desktop.unlink()
        _rmtree(self.root / "mnt")
        env = self._new_pi_env()  # creates overlay_mount (with parents) and the symlink
        self.assertEqual(os.readlink(self.desktop), str(self.mnt))
        self.assertEqual(list(self.mnt.iterdir()), [])  # the overlay is private to each command
        res = env.execute("pwd; cat sub/note.txt; readlink -f hello.txt; echo w > w.txt")
        self.assertEqual(res["output"].split(), [str(self.desktop), "from-mirror", str(self.mnt / "hello.txt")])
        self.assertEqual((self.mirror / "w.txt").read_text(), "w\n")
        env.execute("cd sub")
        self.assertEqual(env.cwd, str(self.desktop / "sub"))  # not the overlay_mount path `pwd -P` reports
        self._new_pi_env()  # idempotent
        self.desktop.unlink()
        self.desktop.mkdir()
        with self.assertRaisesRegex(EnvironmentConnectionError, "not a symlink to overlay_mount"):
            self.provider.create_environment(cwd=str(self.desktop), timeout=30)

    def test_pi_phase_reads_mirror_without_wake(self):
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
        self.assertEqual(self.syncthing.scans, [])
        env.cleanup()
        self.assertFalse(env._work_root.exists())

    def test_commit_matches_direct_run_and_scans_topmost_paths(self):
        # Real overlay: whiteouts (files, trees), opaque dirs, file->dir, symlinks, modes, mtimes.
        os.environ["SLEEPWALK_ALLOWLIST"] = " ".join((*DEFAULT_ALLOWLIST, "ln", "touch"))
        for name in ("keep.txt", "edit.txt", "gone.txt", "mode.sh", "f2d"):
            (self.mirror / name).write_text(f"{name}\n", encoding="utf-8")
        for d in ("tree/a", "redo"):
            (self.mirror / d).mkdir(parents=True)
            (self.mirror / d / "old.txt").write_text("old\n", encoding="utf-8")
        (self.mirror / "link").symlink_to("hello.txt")
        script = (
            "echo new > edit.txt; rm gone.txt; rm -r tree; rm -r redo && mkdir redo && echo fresh > redo/new.txt; "
            "chmod +x mode.sh; rm f2d && mkdir f2d && echo in > f2d/x; rm link && ln -s keep.txt link; "
            "mkdir -p newdir/deep && echo deep > newdir/deep/f; chmod 700 sub; echo n2 > sub/added.txt; "
            "touch -d @1000000000 edit.txt; exit 3"
        )
        expected = self.root / "expected"
        shutil.copytree(self.mirror, expected, symlinks=True)
        subprocess.run(["bash", "-c", script], cwd=expected)

        res = self._new_pi_env().execute(script)
        self.assertEqual(res["returncode"], 3, res)  # a failing command is a real result: still committed
        self.assertEqual(self._wol_count(), 0)
        self.assertEqual(_snapshot_tree(self.mirror), _snapshot_tree(expected))
        self.assertEqual((self.mirror / "edit.txt").stat().st_mtime, 1000000000)
        self.assertEqual(
            sorted(self.syncthing.scans),
            ["edit.txt", "f2d", "gone.txt", "link", "mode.sh", "newdir", "redo", "sub", "tree"],
        )

    def test_mirror_is_read_only_inside_commands(self):
        before = _snapshot_tree(self.mirror)
        res = self._new_pi_env().execute(f"echo x > {self.mirror}/direct.txt; rm {self.mirror}/hello.txt; cat hello.txt")
        self.assertEqual(res["output"].count("Read-only file system"), 2, res)
        self.assertIn("alpha", res["output"])  # the overlay still reads the mirror
        self.assertEqual(_snapshot_tree(self.mirror), before)
        self.assertEqual((self._wol_count(), self.syncthing.scans), (0, []))

    def test_concurrent_commits_of_same_new_dirs(self):
        # Review R4b: without a commit lock one commit died with EEXIST in nearly every trial.
        env = self._new_pi_env()
        mk = lambda tag: " ".join(f"mkdir -p d{i} && echo {tag} > d{i}/{tag};" for i in range(40))
        for _ in range(4):
            subprocess.run(["bash", "-c", f"rm -rf {self.mirror}/d*"], check=True)
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                for f in [pool.submit(env.execute, mk(t)) for t in ("a", "b")]:
                    self.assertEqual(f.result()["returncode"], 0)
            self.assertEqual({p.name for p in self.mirror.glob("d*/*")}, {"a", "b"})
            self.assertEqual(len(list(self.mirror.glob("d*/*"))), 80)

    @unittest.skipIf(os.geteuid() == 0, "root can read a mode-000 upper file")
    def test_failed_commit_keeps_old_content_and_scans(self):
        # Review R3: the commit can't read the upper copy; the mirror file used to be deleted first.
        os.environ["SLEEPWALK_ALLOWLIST"] = " ".join((*DEFAULT_ALLOWLIST, "touch"))
        env = self._new_pi_env()
        with self.assertRaisesRegex(EnvironmentConnectionError, "Committing Pi changes"):
            env.execute("echo new > new.txt; echo edited > hello.txt; chmod 000 hello.txt")
        self.assertEqual((self.mirror / "hello.txt").read_text(), "alpha\nbeta\ngamma\n")
        self.assertEqual(sorted(p.name for p in self.mirror.iterdir()), ["hello.txt", "new.txt", "sub"])
        self.assertEqual(sorted(self.syncthing.scans), ["hello.txt", "new.txt"])

    def test_commit_into_read_only_dir(self):
        (self.mirror / "ro").mkdir(mode=0o555)
        self.assertEqual(self._new_pi_env().execute("echo new > ro/new && chmod 500 ro")["returncode"], 0)
        self.assertEqual((self.mirror / "ro" / "new").read_text(), "new\n")
        self.assertEqual(stat.S_IMODE((self.mirror / "ro").stat().st_mode), 0o500)

    def test_awake_desktop_takes_over_pi_session(self):
        env = self._new_pi_env()
        self.assertIn("from-mirror", env.execute("cat sub/note.txt")["output"])
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.port))
        srv.listen(8)
        try:
            self.assertIn("from-desktop", env.execute("cat sub/note.txt")["output"])
        finally:
            srv.close()
        self.assertIsNotNone(env._desktop)
        self.assertEqual(self._wol_count(), 0)

    def test_file_tools_commit_to_mirror(self):
        from tools.file_tools import patch_tool, write_file_tool

        tid = "pi-write"
        res = json.loads(write_file_tool(str(self.desktop / "created.txt"), "written-on-pi\n", task_id=tid))
        self.assertIsNone(res.get("error"), res)
        res = json.loads(patch_tool(
            mode="replace", path=str(self.desktop / "hello.txt"), old_string="beta", new_string="BETA_PI", task_id=tid,
        ))
        self.assertTrue(res.get("success"), res)
        self.assertEqual((self.mirror / "created.txt").read_text(), "written-on-pi\n")
        self.assertEqual((self.mirror / "hello.txt").read_text(), "alpha\nBETA_PI\ngamma\n")
        self.assertFalse((self.desktop / "created.txt").exists())
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(self._active_env(tid)._desktop)
        self.assertEqual(sorted(set(self.syncthing.scans)), ["created.txt", "hello.txt"])

    def test_real_backend_probe_does_not_wake(self):
        from agent.prompt_builder import _BACKEND_PROBE_CMD

        env = self._new_pi_env()
        res = env.execute(_BACKEND_PROBE_CMD, timeout=4)
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("kernel=", res["output"])
        self.assertNotIn("unknown", res["output"])
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

    def test_command_v_type_hash_missing_switches(self):
        env_ok = self._new_pi_env()
        stay = env_ok.execute("command -v cat >/dev/null && type cat >/dev/null && hash cat && echo stayed")
        self.assertIn("stayed", stay["output"])
        read_res = env_ok.execute("command read -r a < hello.txt; echo got=$a")
        self.assertIn("got=alpha", read_res["output"])
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env_ok._desktop)

        # execute_code's exact python3 check switches and succeeds on the desktop.
        py_res = env_ok.execute("command -v python3 >/dev/null 2>&1 && echo OK", cwd="/", timeout=15)
        self.assertEqual(py_res["returncode"], 0, py_res)
        self.assertIn("OK", py_res["output"])
        self.assertEqual(self._wol_count(), 1)

        for cmd in (
            "command -v no_such_git_999 || echo missing",
            "type python3 >/dev/null 2>&1 || echo missing",
            "hash python3 2>/dev/null || echo missing",
        ):
            before_wol = self._wol_count()
            env = self._new_pi_env(fresh_port=True)
            res = env.execute(cmd)
            self.assertEqual(res["returncode"], 0, (cmd, res))
            self.assertEqual(self._wol_count(), before_wol + 1, cmd)
            self.assertIsNotNone(env._desktop, cmd)

    def test_exit_126_switches_except_wrapper_cd_failure(self):
        (self.mirror / "run.sh").write_text("#!/usr/bin/env bash\necho from-mirror-sh\n", encoding="utf-8")
        (self.mirror / "run.sh").chmod(0o644)
        _write_exec(self.desktop / "run.sh", "#!/usr/bin/env bash\necho from-desktop-sh\n")

        env = self._new_pi_env()
        bad_cd = env.execute("echo hi", cwd=str(self.desktop / "no-such-dir"))
        self.assertEqual(bad_cd["returncode"], 126, bad_cd)
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

        res = env.execute("./run.sh")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("from-desktop-sh", res["output"])
        self.assertEqual(self._wol_count(), 1)

    def test_interrupted_pi_command_rolls_back_without_switch(self):
        from tools.interrupt import set_interrupt

        os.environ["SLEEPWALK_ALLOWLIST"] = " ".join((*DEFAULT_ALLOWLIST, "sleep"))
        env = self._new_pi_env()
        main_tid = threading.current_thread().ident
        timer = threading.Timer(0.5, set_interrupt, args=(True, main_tid))
        timer.start()
        try:
            res = env.execute("echo partial > partial.txt && sleep 5")
        finally:
            timer.cancel()
            set_interrupt(False, main_tid)
        self.assertTrue(res.get("hermes_interrupted"), res)
        self.assertIn("file changes were discarded", res["output"])
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)
        self.assertFalse((self.mirror / "partial.txt").exists())
        self.assertEqual(list(env._work_root.glob("cmd-*")), [])

    def test_missing_command_discards_pi_writes_and_runs_once_on_desktop(self):
        from tools.terminal_tool import terminal_tool

        tid = "sw-masked"
        res = json.loads(terminal_tool(
            command="echo run >> counter.txt; no_such_tool_999 || cat note.txt", workdir=str(self.desktop / "sub"),
            task_id=tid,
        ))
        self.assertEqual(res["exit_code"], 0, res)
        self.assertIn("from-desktop", res["output"])
        self.assertEqual(self._wol_count(), 1)
        self.assertEqual((self.desktop / "sub" / "counter.txt").read_text().splitlines(), ["run"])
        self.assertFalse((self.mirror / "sub" / "counter.txt").exists())
        self.assertEqual(self.syncthing.scans, [])
        self.assertEqual(self._active_env(tid).cwd, str(self.desktop))

    def test_syncthing_unreachable_never_runs_command(self):
        os.environ["SLEEPWALK_SYNCTHING_URL"] = f"http://127.0.0.1:{_free_port()}"
        os.environ["SLEEPWALK_SYNC_WAIT_TIMEOUT"] = "2"
        env = self._new_pi_env()
        with self.assertRaisesRegex(EnvironmentConnectionError, "stale desktop"):
            env.execute("echo ran > ran.txt")
        self.assertEqual(self._wol_count(), 1)  # stale -> woke the desktop, then refused to run there
        self.assertFalse((self.mirror / "ran.txt").exists())
        self.assertFalse((self.desktop / "ran.txt").exists())

    def test_phase_pick_by_ssh_port(self):
        pi = self._new_pi_env(cwd="/tmp")
        self.assertEqual(pi.cwd, str(self.desktop))

        desk, srv = self._open_port_desktop_env(cwd="/tmp")
        try:
            self.assertEqual(desk.cwd, "/tmp")
            r = desk.execute("cat sub/note.txt", cwd=str(self.desktop))
            self.assertIn("from-desktop", r["output"])
            self.assertEqual(self._wol_count(), 0)
        finally:
            srv.close()

    def test_concurrent_switching_calls_switch_once(self):
        self._set_wol(delay=0.2)
        env = self._new_pi_env()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(env.execute, f"echo {n} > {n}.txt; no_such_{n}_999 || true") for n in ("one", "two")]
            results = [f.result() for f in futures]
        for r in results:
            self.assertEqual(r["returncode"], 0, r)
        self.assertEqual(self._wol_count(), 1)
        self.assertEqual((self.desktop / "one.txt").read_text().strip(), "one")
        self.assertEqual((self.desktop / "two.txt").read_text().strip(), "two")
        self.assertFalse((self.mirror / "one.txt").exists())
        self.assertEqual(list(env._work_root.glob("cmd-*")), [])

    def test_background_command_switches_immediately(self):
        from tools.process_registry import process_registry
        from tools.terminal_tool import terminal_tool

        res = json.loads(terminal_tool(command="cat sub/note.txt && echo bg-ok", background=True, task_id="sw-bg"))
        self.assertEqual(res.get("exit_code"), 0, res)
        self.assertEqual(self._wol_count(), 1)
        wait_res = process_registry.wait(res["session_id"], timeout=15)
        self.assertEqual(wait_res.get("exit_code"), 0, wait_res)
        self.assertIn("from-desktop", wait_res.get("output", ""))
        self.assertIn("hermes_bg_", self.inhibit_log.read_text())

    def test_command_exiting_255_runs_once_without_retry(self):
        desk, srv = self._open_port_desktop_env()
        try:
            for idx, cmd in enumerate((
                "echo r >> {f}; (exit 255)",
                "echo r >> {f}; exit 255",
                "set -e; echo r >> {f}; (exit 255)",
                "echo r >> {f}; exec sh -c 'exit 255'",
            )):
                counter = self.desktop / f"count255_{idx}.txt"
                res = desk.execute(cmd.format(f=counter))
                self.assertEqual(res["returncode"], 255, (cmd, res))
                self.assertEqual(counter.read_text().splitlines(), ["r"], cmd)
                self.assertEqual(self._wol_count(), 0, cmd)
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
        # Real unprivileged sshd + real ssh ControlMaster; SIGSTOP of the session simulates sleep.
        sshd_bin = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.isfile("/usr/sbin/sshd") else "")
        real_ssh = shutil.which("ssh", path="/usr/bin:/bin")
        if not sshd_bin or not real_ssh:
            self.skipTest("unprivileged sshd/ssh not available")

        host_key, user_key = self.root / "host_key", self.root / "user_key"
        for key in (host_key, user_key):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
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
        _write_exec(
            self.fakebin / "ssh",
            f"#!/usr/bin/env bash\necho \"$*\" >> {ssh_args_log}\n"
            f"exec {real_ssh} -o UserKnownHostsFile={self.root / 'known_hosts'} -o StrictHostKeyChecking=no \"$@\"\n",
        )
        sshd_cmd = [sshd_bin, "-D", "-e", "-f", str(sshd_cfg)]
        sshd_proc = subprocess.Popen(
            sshd_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        session_pids: list[int] = []
        try:
            _wait_port(self.port)
            os.environ["SLEEPWALK_SSH_USER"] = getpass.getuser()
            os.environ["SLEEPWALK_SSH_KEY"] = str(user_key)
            os.environ["SLEEPWALK_INHIBIT_EXEC"] = str(self.fakebin / "inhibit-exec")
            self._set_wol(cmd=sshd_cmd)

            desk = self.provider.create_environment(cwd=str(self.desktop), timeout=25)
            self._extra_envs.append(desk)
            self.assertIsInstance(desk, DesktopEnvironment)
            r1 = desk.execute("echo before-sleep")
            self.assertIn("before-sleep", r1["output"])
            self.assertIn("ServerAliveInterval=5", ssh_args_log.read_text())
            self.assertIn("ServerAliveCountMax=2", ssh_args_log.read_text())

            # Freeze the active sshd session (existing TCP goes silent) and stop the listener (port closed).
            session_pids = _descendant_pids(sshd_proc.pid)
            self.assertTrue(session_pids, "expected live sshd session child for ControlMaster")
            for pid in session_pids:
                os.kill(pid, signal.SIGSTOP)
            sshd_proc.kill()
            sshd_proc.wait(timeout=3)

            t0 = time.monotonic()
            r2 = desk.execute("echo after-wake", timeout=25)
            self.assertEqual(r2["returncode"], 0, r2)
            self.assertIn("after-wake", r2["output"])
            self.assertEqual(self._wol_count(), 1)
            self.assertLess(time.monotonic() - t0, 20.0)
        finally:
            for pid in session_pids:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                sshd_proc.kill()
                sshd_proc.wait(timeout=3)


class _Syncthing:
    """A throwaway real Syncthing instance on loopback (own home, ports, API key; no discovery/relays)."""

    def __init__(self, home: Path):
        self.home, self.gui, self.listen, self.key = home, _free_port(), _free_port(), uuid.uuid4().hex
        env = {**os.environ, "HOME": str(home), "STNODEFAULTFOLDER": "1"}
        subprocess.run(["syncthing", "generate", "--home", str(home)], env=env, check=True, capture_output=True)
        tree = ET.parse(home / "config.xml")
        opts = tree.find("options")
        for el in opts.findall("listenAddress"):
            opts.remove(el)
        ET.SubElement(opts, "listenAddress").text = f"tcp://127.0.0.1:{self.listen}"
        for tag, val in (("globalAnnounceEnabled", "false"), ("localAnnounceEnabled", "false"),
                         ("relaysEnabled", "false"), ("natEnabled", "false"), ("urAccepted", "-1"),
                         ("crashReportingEnabled", "false"), ("autoUpgradeIntervalH", "0"),
                         ("startBrowser", "false"), ("reconnectionIntervalS", "1")):
            opts.find(tag).text = val
        tree.write(home / "config.xml")
        self.proc = subprocess.Popen(
            ["syncthing", "serve", "--home", str(home), "--no-browser", "--no-restart", "--no-upgrade",
             f"--gui-address=http://127.0.0.1:{self.gui}", f"--gui-apikey={self.key}"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.url = f"http://127.0.0.1:{self.gui}"
        self.id = _until(lambda: self.api("/rest/system/status")["myID"], 30, "syncthing start")

    def api(self, path: str, method: str = "GET", body=None, **params) -> dict:
        req = urllib.request.Request(
            f"{self.url}{path}?{urllib.parse.urlencode(params)}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"X-API-Key": self.key, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        return json.loads(data) if data.strip() else {}


@unittest.skipUnless(shutil.which("syncthing"), "syncthing not installed")
class TestSyncthingBarriers(_Base):
    """Real Syncthing pair: 'pi' syncs the mirror, 'desk' syncs the desktop dir. Watchers and periodic
    rescans are off, so only the plugin's explicit scans announce Pi commits."""

    @classmethod
    def setUpClass(cls):
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        cls.st_root = Path(tempfile.mkdtemp(prefix="sleepwalk-st-", dir=SCRATCH_BASE))
        cls.pi, cls.desk = _Syncthing(cls.st_root / "pi"), _Syncthing(cls.st_root / "desk")
        for a, b in ((cls.pi, cls.desk), (cls.desk, cls.pi)):
            a.api("/rest/config/devices", "POST", {"deviceID": b.id, "addresses": [f"tcp://127.0.0.1:{b.listen}"]})
        _until(lambda: cls.pi.api("/rest/system/connections")["connections"][cls.desk.id]["connected"], 60, "connect")

    @classmethod
    def tearDownClass(cls):
        for st in (cls.pi, cls.desk):
            st.proc.terminate()
            st.proc.wait(timeout=10)
        _rmtree(cls.st_root)

    def setUp(self):
        super().setUp()
        _rmtree(self.mnt)
        self.mnt.mkdir()
        self.folder = uuid.uuid4().hex[:10]
        for st, path in ((self.pi, self.mirror), (self.desk, self.mnt)):
            st.api("/rest/config/folders", "POST", {
                "id": self.folder, "path": str(path), "type": "sendreceive", "fsWatcherEnabled": False,
                "rescanIntervalS": 3600, "devices": [{"deviceID": self.pi.id}, {"deviceID": self.desk.id}],
            })
        _until(lambda: (self.desktop / "sub" / "note.txt").is_file() and self._desktop_complete(), 60, "initial sync")
        os.environ.update({
            "SLEEPWALK_SYNCTHING_URL": self.pi.url, "SLEEPWALK_SYNCTHING_API_KEY": self.pi.key,
            "SLEEPWALK_SYNCTHING_FOLDER": self.folder, "SLEEPWALK_DESKTOP_DEVICE_ID": self.desk.id,
            "SLEEPWALK_SYNC_WAIT_TIMEOUT": "30",
        })

    def tearDown(self):
        for st in (self.pi, self.desk):
            with contextlib.suppress(OSError):
                st.api(f"/rest/config/folders/{self.folder}", "DELETE")
        super().tearDown()

    def _desktop_complete(self) -> bool:
        c = self.pi.api("/rest/db/completion", folder=self.folder, device=self.desk.id)
        return c["completion"] == 100 and c["needItems"] == 0

    def test_pi_commit_reaches_desktop_before_desktop_runs(self):
        env = self._new_pi_env()
        res = env.execute("echo new > new.txt; rm hello.txt; mkdir -p d/e && echo deep > d/e/f")
        self.assertEqual(res["returncode"], 0, res)
        self.assertEqual(self._wol_count(), 0)

        res = env.execute("no_such_tool_999 || { cat new.txt d/e/f; ls; }")
        self.assertEqual(self._wol_count(), 1)
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("new\ndeep\n", res["output"])
        self.assertNotIn("hello.txt", res["output"])
        self.assertIsNotNone(env._desktop)

    def test_stale_mirror_switches_to_desktop(self):
        # An unscanned local file of the same name blocks the Pi's pull ("modified but not rescanned").
        (self.mirror / "sub" / "late.txt").write_text("unscanned-on-pi\n", encoding="utf-8")
        (self.desktop / "sub" / "late.txt").write_text("late-from-desktop\n", encoding="utf-8")
        self.desk.api("/rest/db/scan", "POST", folder=self.folder, sub="sub/late.txt")
        _until(lambda: self.pi.api("/rest/db/status", folder=self.folder)["needTotalItems"] > 0, 30, "pi needs item")

        env = self._new_pi_env()
        res = env.execute("cat sub/late.txt")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("late-from-desktop", res["output"])
        self.assertGreater(self.pi.api("/rest/db/status", folder=self.folder)["needTotalItems"], 0)
        self.assertEqual(self._wol_count(), 1)

    def test_desktop_device_id_must_be_a_shared_remote(self):
        os.environ["SLEEPWALK_SYNC_WAIT_TIMEOUT"] = "3"
        bogus = "AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA-AAAAAAA"
        for dev, msg in ((self.pi.id, "own Syncthing ID"), (bogus, "not a device of")):
            os.environ["SLEEPWALK_DESKTOP_DEVICE_ID"] = dev
            env = self._new_pi_env(fresh_port=True)
            with self.assertRaisesRegex(EnvironmentConnectionError, msg):
                env.execute("no_such_tool_999; echo ran-on-desktop")
        self.assertNotIn("ran-on-desktop", self.inhibit_log.read_text() if self.inhibit_log.is_file() else "")

    def test_desktop_that_cannot_catch_up_fails_loudly(self):
        os.environ["SLEEPWALK_SYNC_WAIT_TIMEOUT"] = "3"
        self.desk.api(f"/rest/config/folders/{self.folder}", "PATCH", {"paused": True})  # desktop stops receiving
        env = self._new_pi_env()
        self.assertEqual(env.execute("echo pi > pi.txt")["returncode"], 0)
        _until(lambda: not self._desktop_complete(), 30, "desktop lagging")
        with self.assertRaisesRegex(EnvironmentConnectionError, "stale desktop"):
            env.execute("no_such_tool_999; echo ran-on-desktop")
        self.assertNotIn("ran-on-desktop", self.inhibit_log.read_text() if self.inhibit_log.is_file() else "")


if __name__ == "__main__":
    unittest.main()
