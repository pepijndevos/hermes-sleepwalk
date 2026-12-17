"""Real integration tests for hermes-sleepwalk (real overlayfs, files, TCP/sshd/processes, Syncthing)."""

import concurrent.futures
import contextlib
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
import unittest.mock
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

REPO_ROOT = Path(__file__).resolve().parent.parent
HERMES_ROOT = Path.home() / ".hermes" / "hermes-agent"
SCRATCH_BASE = Path.home() / ".hermes" / "cache" / "scratch"

for p in (str(HERMES_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sleepwalk import DesktopEnvironment, PiEnvironment, SleepwalkProvider, _rmtree, _ssh_up  # noqa: E402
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
export SSH_CONNECTION="192.0.2.1 192.0.2.2 22" SSH_CLIENT="192.0.2.1 192.0.2.2 22" SSH_TTY=/dev/pts/0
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


def _write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _delegated_cgroup() -> Path | None:
    """A cgroup with +memory distributed to children that this process lives below, or None when the
    process's own cgroup is not delegated (the usual case: tests run as an unprivileged user in a
    non-delegated session). Run the suite under `systemd-run --user --scope -p Delegate=yes` to
    exercise the real OOM path."""
    rel = Path("/proc/self/cgroup").read_text(encoding="utf-8").split("::")[1].strip()
    scope = Path("/sys/fs/cgroup" + rel)
    if not scope.is_dir() or not os.access(scope, os.W_OK | os.X_OK):
        return None
    try:
        holder = scope / "sw-holder"  # the scope itself can only distribute controllers once task-free
        holder.mkdir()
        # Writing a pid moves that process: empty the scope (uv and the test process alike), then
        # the scope can distribute +memory to the holder's children.
        for pid in (scope / "cgroup.procs").read_text(encoding="utf-8").split():
            with contextlib.suppress(OSError):
                (holder / "cgroup.procs").write_text(f"{pid}\n")
        cg = scope / "sleepwalk"
        cg.mkdir()
        (scope / "cgroup.subtree_control").write_text("+memory\n")
        (cg / "cgroup.subtree_control").write_text("+memory\n")
    except OSError:
        return None
    return cg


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


def _process_tree(pid: int) -> list[int]:
    try:
        return [pid, *(c.pid for c in psutil.Process(pid).children(recursive=True))]
    except psutil.NoSuchProcess:
        return [pid]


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
        # desktop_path (self.desktop) is a real directory — the Pi overlay mounts directly onto it, so
        # Pi commands see mirror content there and desktop-phase commands see what is in it.
        shutil.copytree(self.mirror, self.desktop, dirs_exist_ok=True)
        (self.desktop / "sub" / "note.txt").write_text("from-desktop\n", encoding="utf-8")

        _write_exec(self.fakebin / "ssh", _FAKE_SSH)
        _write_exec(self.fakebin / "inhibit-exec", _FAKE_INHIBIT)
        self.port = _free_port()
        self.syncthing = _FixedSyncthing()
        self._tmp_before = set(glob.glob("/tmp/hermes-snap-*")) | set(glob.glob("/tmp/hermes_bg_*"))

        env_patch = unittest.mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for k in list(os.environ):
            if k.startswith(("SLEEPWALK_", "FAKE_")):
                del os.environ[k]
        os.environ.update({
            "PATH": f"{self.fakebin}:{os.environ.get('PATH', '')}", "HERMES_HOME": str(self.root / "hermes_home"),
            "TERMINAL_ENV": "sleepwalk", "TERMINAL_CWD": str(self.desktop),
            "SLEEPWALK_MIRROR_DIR": str(self.mirror), "SLEEPWALK_DESKTOP_PATH": str(self.desktop),
            "SLEEPWALK_MEMORY_MAX": "0",  # no cgroup in the test environment; dedicated tests opt in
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
                for p in _process_tree(pid):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(p, signal.SIGKILL)
        tmp_now = set(glob.glob("/tmp/hermes-snap-*")) | set(glob.glob("/tmp/hermes_bg_*"))
        for f in tmp_now - self._tmp_before:
            with contextlib.suppress(OSError):
                os.unlink(f)
        _rmtree(self.root)

    def _set_wol(self, port: int | None = None, *, delay: float = 0, cmd: list[str] | None = None) -> None:
        """WoL = log the call, then after *delay* start *cmd* (default: anything listening on the SSH port)."""
        port = port or self.port
        target = shlex.join(cmd or [sys.executable, "-m", "http.server", "--bind", "127.0.0.1", str(port)])
        os.environ["SLEEPWALK_SSH_PORT"] = str(port)
        os.environ["SLEEPWALK_WOL_COMMAND"] = (
            f"echo wol >> {self.wol_log}; sleep {delay}; "
            f"setsid {target} </dev/null >/dev/null 2>&1 & echo $! >> {self.pid_file}"
        )

    def _wol_count(self) -> int:
        return len(self.wol_log.read_text().splitlines()) if self.wol_log.is_file() else 0

    def _active_env(self, task_id: str):
        from tools.terminal_tool import _active_environments, _resolve_container_task_id
        return _active_environments[_resolve_container_task_id(task_id)]

    def _create(self, cls: type, cwd: str | None = None, task_id: str = "default"):
        env = self.provider.create_environment(
            cwd=str(self.desktop) if cwd is None else cwd, timeout=30, task_id=task_id)
        self._extra_envs.append(env)
        self.assertIsInstance(env, cls)
        return env

    def _new_pi_env(self, *, fresh_port: bool = False, cwd: str | None = None) -> PiEnvironment:
        if fresh_port:
            self._set_wol(_free_port())
        return self._create(PiEnvironment, cwd)

    def _open_port(self) -> socket.socket:
        """The desktop is awake: its SSH port answers."""
        srv = socket.create_server(("127.0.0.1", self.port), backlog=8)
        self.addCleanup(srv.close)
        return srv

    def _assert_stayed_on_pi(self, env: PiEnvironment) -> None:
        self.assertEqual(self._wol_count(), 0)
        self.assertIsNone(env._desktop)

    def _desktop_sleeps(self, env: PiEnvironment) -> None:
        """Put the desktop back to sleep: free the SSH port and make the fake ssh report it dead."""
        if self.pid_file.is_file():
            for pid in map(int, self.pid_file.read_text().split()):
                for p in _process_tree(pid):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(p, signal.SIGKILL)
        _until(lambda: not _ssh_up(env._cfg), 15, "desktop port closed")
        flag = self.root / "sleep_flag"
        flag.write_text("1", encoding="utf-8")
        os.environ["FAKE_SSH_FAIL_ONCE"] = str(flag)


class TestSleepwalk(_Base):
    def test_plugin_validates(self):
        from hermes_cli.plugin_validate import validate_plugin_dir
        report = validate_plugin_dir(REPO_ROOT / "sleepwalk")
        self.assertTrue(report.ok, f"validation failed: {report.failures}")

    def test_overlay_mounts_directly_at_desktop_path(self):
        # A leftover pre-migration symlink (or a file) is refused loudly instead of mounted through.
        _rmtree(self.desktop)
        self.desktop.symlink_to(self.mirror)
        with self.assertRaisesRegex(EnvironmentConnectionError, "must be a directory"):
            self._new_pi_env()
        self.desktop.unlink()
        self.desktop.write_text("not a directory", encoding="utf-8")
        with self.assertRaisesRegex(EnvironmentConnectionError, "must be a directory"):
            self._new_pi_env()
        self.desktop.unlink()
        env = self._new_pi_env()  # creates the mount point
        res = env.execute("pwd; cat sub/note.txt; readlink -f hello.txt; echo w > w.txt")
        self.assertEqual(res["output"].split(), [str(self.desktop), "from-mirror", str(self.desktop / "hello.txt")])
        self.assertEqual((self.mirror / "w.txt").read_text(), "w\n")
        env.execute("cd sub")
        self.assertEqual(env.cwd, str(self.desktop / "sub"))
        self._new_pi_env()  # idempotent
        self.assertEqual(self._new_pi_env(cwd="~").cwd, str(self.desktop))

    def test_stubs_shadow_names_and_trip_the_wake(self):
        for bad in ("=x", "..", "a/b"):
            os.environ["SLEEPWALK_STUBS"] = f"cat {bad}"
            with self.assertRaisesRegex(EnvironmentConnectionError, "invalid stub pattern"):
                self._new_pi_env()
        # `cat` exists on the Pi, but the stub shadows it: running it trips the wake and the command
        # reruns on the desktop. Glob patterns stub what the PATH holds; literals are stubbed even
        # when absent (make is not installed here, yet the stub exists).
        _write_exec(self.fakebin / "aarch64-linux-gnu-gcc", "#!/bin/sh\necho real-gcc\n")
        os.environ["SLEEPWALK_STUBS"] = "cat make *-linux-gnu-*"
        env = self._new_pi_env()
        stub_dir = env._work_root / "bin"
        for name in ("cat", "make", "aarch64-linux-gnu-gcc"):
            self.assertTrue((stub_dir / name).is_symlink(), name)
        p = subprocess.run([str(stub_dir / "make"), "--version"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 127)
        self.assertIn("make: not run on the Pi", p.stderr)
        res = env.execute("echo pi > pi.txt; cat hello.txt")
        self.assertEqual(self._wol_count(), 1)
        self.assertIn("alpha", res["output"])  # reran on the desktop with the real cat
        self.assertFalse((self.mirror / "pi.txt").exists())  # the Pi run's changes were discarded
        self.assertTrue((self.desktop / "pi.txt").exists())

    def test_a_subprocess_exec_of_a_stub_trips_the_wake(self):
        # python3 exists on the Pi; make is stubbed by the default patterns even though nothing runs
        # it from bash. subprocess execs make through PATH: only the stub's flag catches it.
        env = self._new_pi_env()
        res = env.execute("python3 -c 'import subprocess; subprocess.run([\"make\", \"--version\"], capture_output=True)'")
        self.assertEqual(res["returncode"], 0, res)  # python exits 0: the trip is the flag alone
        self.assertEqual(self._wol_count(), 1)

    def test_home_is_pi_local_outside_the_synced_tree(self):
        before = _snapshot_tree(self.mirror)
        res = self._new_pi_env().execute("echo HOME=$HOME; git config --global user.email pi@example.invalid")
        self.assertIn(f"HOME={self.root}", res["output"])  # default: dirname(desktop_path)
        self.assertIn("pi@example.invalid", (self.root / ".gitconfig").read_text())
        self.assertEqual((_snapshot_tree(self.mirror), self.syncthing.scans), (before, []))
        os.environ["SLEEPWALK_PI_HOME"] = str(self.root / "pihome" / "u")
        self.assertIn(f"HOME={self.root}/pihome/u", self._new_pi_env().execute("echo HOME=$HOME")["output"])
        for inside in (self.mirror / "h", self.desktop / "h"):
            os.environ["SLEEPWALK_PI_HOME"] = str(inside)
            with self.assertRaisesRegex(EnvironmentConnectionError, "inside the synced tree"):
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
        self._assert_stayed_on_pi(env)
        self.assertEqual(list(env._work_root.glob("cmd-*")), [])
        self.assertEqual(_snapshot_tree(self.mirror), before)
        self.assertEqual(self.syncthing.scans, [])
        env.cleanup()
        self.assertFalse(env._work_root.exists())

    def test_commit_matches_direct_run_and_scans_topmost_paths(self):
        # Real overlay: whiteouts (files, trees), opaque dirs, file->dir, symlinks, modes, mtimes.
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

    def test_awake_desktop_is_used_by_new_and_running_sessions(self):
        pi = self._new_pi_env(cwd="/tmp")
        self.assertEqual(pi.cwd, str(self.desktop))
        self.assertIn("from-mirror", pi.execute("cat sub/note.txt")["output"])
        self._open_port()
        desk = self._create(DesktopEnvironment, cwd="/tmp")
        self.assertEqual(desk.cwd, "/tmp")
        for env in (pi, desk):
            self.assertIn("from-desktop", env.execute("cat sub/note.txt", cwd=str(self.desktop))["output"])
        self.assertIsNotNone(pi._desktop)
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
        self._assert_stayed_on_pi(self._active_env(tid))
        self.assertEqual(sorted(set(self.syncthing.scans)), ["created.txt", "hello.txt"])

    def test_real_backend_probe_does_not_wake(self):
        from agent.prompt_builder import _BACKEND_PROBE_CMD

        env = self._new_pi_env()
        res = env.execute(_BACKEND_PROBE_CMD, timeout=4)
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("kernel=", res["output"])
        self.assertNotIn("unknown", res["output"])
        self._assert_stayed_on_pi(env)

    def test_command_v_type_hash_missing_switches(self):
        env_ok = self._new_pi_env()
        stay = env_ok.execute(
            "command -v cat >/dev/null && type cat >/dev/null && hash cat && which cat >/dev/null && env true && "
            "timeout 5 true && echo hello.txt | xargs cat >/dev/null && find hello.txt -exec cat {} + -executable && "
            "echo stayed"
        )
        self.assertIn("stayed", stay["output"])
        read_res = env_ok.execute("command read -r a < hello.txt; echo got=$a")
        self.assertIn("got=alpha", read_res["output"])
        self._assert_stayed_on_pi(env_ok)

        # A stubbed name that exists on the Pi (python3) switches too, and succeeds on the desktop.
        os.environ["SLEEPWALK_STUBS"] = "python3"
        env_py = self._new_pi_env(fresh_port=True)
        py_res = env_py.execute("python3 --version", timeout=15)
        self.assertEqual(py_res["returncode"], 0, py_res)
        self.assertIn("Python", py_res["output"])
        self.assertEqual(self._wol_count(), 1)

        for cmd in (
            "command -v no_such_git_999 || echo missing",
            "type no_such_prog_999 >/dev/null 2>&1 || echo missing",
            "hash no_such_prog_999 2>/dev/null || echo missing",
            # Review N2: probes and programs that run a missing program without bash noticing.
            "which no_such_prog_999 >/dev/null 2>&1 || echo missing",
            "env no_such_prog_999 --version; echo rc=$?",
            "timeout 5 no_such_prog_999 --version; echo rc=$?",
            "echo x | xargs no_such_prog_999; echo rc=$?",
            "find . -maxdepth 0 -exec no_such_prog_999 {} \\;",
        ):
            before_wol = self._wol_count()
            env = self._new_pi_env(fresh_port=True)
            res = env.execute(cmd)
            self.assertEqual(res["returncode"], 0, (cmd, res))
            self.assertEqual(self._wol_count(), before_wol + 1, cmd)
            self.assertIsNotNone(env._desktop, cmd)

    def test_exit_126_and_127_wake_the_desktop(self):
        # 126: the mirror's copy lost its exec bit; the desktop's has it.
        (self.mirror / "run.sh").write_text("#!/usr/bin/env bash\necho from-mirror-sh\n", encoding="utf-8")
        (self.mirror / "run.sh").chmod(0o644)
        _write_exec(self.desktop / "run.sh", "#!/usr/bin/env bash\necho from-desktop-sh\n")

        env = self._new_pi_env()
        res = env.execute("./run.sh")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("from-desktop-sh", res["output"])
        self.assertEqual(self._wol_count(), 1)

        # 126 from the wrapper's own failed `cd` wakes too: 126 is broadly "needs the desktop" now.
        env2 = self._new_pi_env(fresh_port=True)
        bad = env2.execute("echo hi", cwd=str(self.desktop / "no-such-dir"))
        self.assertEqual(bad["returncode"], 126, bad)
        self.assertEqual(self._wol_count(), 2)

    def test_exit_1_and_139_stay_on_the_pi(self):
        env = self._new_pi_env()
        self.assertEqual(env.execute("exit 1")["returncode"], 1)
        # A child killed by SIGSEGV: bash reports 139. Not a trip code.
        self.assertEqual(
            env.execute("python3 -c 'import os; os.kill(os.getpid(), 11)'")["returncode"], 139)
        self._assert_stayed_on_pi(env)
        self.assertEqual(self._wol_count(), 0)

    def test_phase_notes_appear_once_per_event(self):
        env = self._new_pi_env()
        res = env.execute("true", bounded_capture=True)
        self.assertTrue(res["output"].startswith("[PC unavailable, running on the Pi; exit 126/127 wakes it]\n"), res)
        res = env.execute("true", bounded_capture=True)
        self.assertNotIn("[PC", res["output"])  # never repeated on later commands
        # The command that triggers the switch gets its own note, once.
        res = env.execute("no_such_tool_xyz", bounded_capture=True)
        self.assertTrue(res["output"].startswith("[PC awoken, files synced, session continues on PC]\n"), res)
        res = env.execute("true", bounded_capture=True)
        self.assertNotIn("[PC", res["output"])

    def test_a_file_tool_switch_does_not_eat_the_note(self):
        # Review 2: a file tool calls execute without bounded_capture; when it switches the
        # session the note must survive it and surface on the next foreground terminal command,
        # exactly once.
        from tools.file_tools import write_file_tool
        from tools.terminal_tool import terminal_tool

        tid = "sw-file-note"
        write_file_tool(str(self.desktop / "first.txt"), "on-the-pi\n", task_id=tid)  # env born on the Pi
        self._open_port()  # the desktop wakes: the next file tool call switches without WoL
        res = json.loads(write_file_tool(str(self.desktop / "second.txt"), "on-the-desktop\n", task_id=tid))
        self.assertIsNone(res.get("error"), res)
        env = self._active_env(tid)
        self.assertIsInstance(env, PiEnvironment)
        self.assertIsNotNone(env._desktop)  # the file tool switched the session
        self.assertTrue((self.desktop / "second.txt").is_file())
        self.assertFalse((self.mirror / "second.txt").exists())  # written on the desktop, not committed
        t = json.loads(terminal_tool(command="cat second.txt", task_id=tid))
        self.assertEqual(t["exit_code"], 0, t)
        # The PC was already up (no WoL above): the note must not claim this session woke it.
        self.assertTrue(t["output"].startswith("[PC awake, files synced, session continues on PC]\n"), t)
        t = json.loads(terminal_tool(command="true", task_id=tid))
        self.assertNotIn("[PC", t["output"])

    def test_concurrent_switches_announce_the_note_once(self):
        # Review 2: the note used to be checked before the switch's lock, so two concurrent
        # commands could both announce it. It is set and consumed under the lock: exactly once.
        self._set_wol(delay=0.3)
        env = self._new_pi_env()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(env.execute, f"no_such_{n}_999", bounded_capture=True)
                       for n in ("one", "two")]
            results = [f.result() for f in futures]
        self.assertEqual(sum("[PC awoken" in r["output"] for r in results), 1)
        self.assertEqual(self._wol_count(), 1)
        for r in results:
            self.assertEqual(r["returncode"], 127, r)  # both ran to completion, on the desktop

    def test_hand_back_to_the_pi_is_announced_once(self):
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")  # onto the desktop
        self._desktop_sleeps(env)
        res = env.execute("true", bounded_capture=True)
        self.assertTrue(res["output"].startswith("[PC asleep, back on the Pi]\n"), res)
        res = env.execute("true", bounded_capture=True)
        self.assertNotIn("[PC", res["output"])

    def test_temp_dir_is_one_path_on_both_sides(self):
        # Hermes asks get_temp_dir() before a command and may run that command on the desktop
        # (execute_code stages its sandbox this way). A Pi-only path made the desktop's mkdir fail.
        pi = self._new_pi_env()
        self.assertEqual(pi.execute("echo $TMPDIR")["output"].strip(), pi.get_temp_dir())
        self._open_port()
        desk = self._create(DesktopEnvironment)
        self.assertEqual(pi.get_temp_dir(), desk.get_temp_dir())

    def test_every_wake_is_logged_with_task_and_reason(self):
        # The desktop was up already: a switch, but no wake to log, and no claim of one.
        pi = self._create(PiEnvironment, task_id="chat-41")
        srv = self._open_port()
        with self.assertLogs("sleepwalk", "INFO") as logs:
            res = pi.execute("true", bounded_capture=True)
        self.assertFalse([line for line in logs.output if "waking the desktop" in line], logs.output)
        self.assertTrue(res["output"].startswith("[PC awake, files synced, session continues on PC]\n"), res)
        srv.close()

        # A Pi command that needs the desktop: one wake, logged with the task and the reason.
        self._set_wol(_free_port())
        pi = self._create(PiEnvironment, task_id="chat-42")
        with self.assertLogs("sleepwalk", "INFO") as logs:
            pi.execute("no_such_tool_xyz")
        wakes = [line for line in logs.output if "waking the desktop" in line]
        self.assertEqual(len(wakes), 1, logs.output)
        self.assertIn("chat-42", wakes[0])
        self.assertIn("command needs the desktop", wakes[0])

        # A PC-born session finding the PC asleep wakes it: logged, and announced in the output.
        desk = self._create(DesktopEnvironment, task_id="chat-43")
        desk.execute("true", bounded_capture=True)  # consume the PC-born note
        self._desktop_sleeps(pi)
        with self.assertLogs("sleepwalk", "INFO") as logs:
            res = desk.execute("echo back", bounded_capture=True)
        wakes = [line for line in logs.output if "waking the desktop" in line]
        self.assertEqual(len(wakes), 1, logs.output)
        self.assertIn("chat-43", wakes[0])
        self.assertTrue(res["output"].startswith("[PC was asleep, woken to run this]\n"), res)
        self.assertEqual(self._wol_count(), 2)

    def test_desktop_born_session_is_announced_once(self):
        self._open_port()
        desk = self._create(DesktopEnvironment)
        res = desk.execute("true", bounded_capture=True)
        self.assertTrue(res["output"].startswith("[PC awake, running on the PC]\n"), res)
        res = desk.execute("true", bounded_capture=True)
        self.assertNotIn("[PC", res["output"])

    def test_desktop_commands_do_not_see_ssh_session_vars(self):
        # The fake ssh exports them like sshd does; a desktop command must see none of them, and the
        # snapshot must not have captured them either.
        self._open_port()
        desk = self._create(DesktopEnvironment)
        res = desk.execute("env | grep -E '^SSH_(CONNECTION|CLIENT|TTY)=' || echo none")
        self.assertIn("none", res["output"], res)
        snap = Path(desk._snapshot_path).read_text(encoding="utf-8")
        for var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            self.assertNotIn(var, snap)

    def test_memory_max_without_a_usable_cgroup_fails_loudly(self):
        os.environ["SLEEPWALK_MEMORY_MAX"] = "500M"
        os.environ["SLEEPWALK_CGROUP"] = str(self.root / "no-such-cgroup")
        with self.assertRaisesRegex(EnvironmentConnectionError, "memory cgroup"):
            self._new_pi_env()
        # A plain directory is no cgroup: only a subtree_control that enables memory for the
        # per-command children would make the limits real.
        plain = self.root / "plain-dir"
        plain.mkdir()
        os.environ["SLEEPWALK_CGROUP"] = str(plain)
        with self.assertRaisesRegex(EnvironmentConnectionError, "memory controller"):
            self._new_pi_env()
        os.environ["SLEEPWALK_MEMORY_MAX"] = "0"  # disables: no cgroup needed, and the note adapts
        env = self._new_pi_env()
        self.assertTrue(env.execute("true", bounded_capture=True)["output"].startswith(
            "[PC unavailable, running on the Pi; exit 126/127 wakes it]"))

    def test_oom_kill_trips_the_wake(self):
        cg = _delegated_cgroup()
        if cg is None:
            self.skipTest("no delegated user cgroup: run the suite under systemd-run --user --scope -p Delegate=yes")
        os.environ["SLEEPWALK_CGROUP"] = str(cg)
        os.environ["SLEEPWALK_MEMORY_MAX"] = "100M"
        env = self._new_pi_env()
        # `ld*` is deliberately not a stub pattern: the loader keeps working under the limit.
        stub_dir = env._work_root / "bin"
        for name in ("ldd", "ld.so"):
            self.assertFalse((stub_dir / name).exists(), name)
        res = env.execute("python3 -c 'x=bytearray(300*2**20); print(\"allocated\")'")
        # OOM-killed on the Pi (the memory.events counter, not the exit code: the shell around the
        # killed child may exit 0) -> rerun on the desktop, where the allocation succeeds.
        self.assertEqual(self._wol_count(), 1)
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("allocated", res["output"])
        # The exit-0 case: `; true` makes the shell exit 0 even though its child was OOM-killed;
        # the counter still trips the wake. A fresh env: the session has to run on the Pi first.
        env2 = self._new_pi_env(fresh_port=True)
        res = env2.execute("python3 -c 'x=bytearray(300*2**20)'; true")
        self.assertEqual(self._wol_count(), 2)
        self.assertEqual(res["returncode"], 0, res)

    def test_interrupted_pi_command_rolls_back_without_switch(self):
        from tools.interrupt import set_interrupt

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
        self._assert_stayed_on_pi(env)
        self.assertFalse((self.mirror / "partial.txt").exists())
        self.assertEqual(list(env._work_root.glob("cmd-*")), [])

        # Killed by a signal (Hermes' hard timeout): rc < 0 is rolled back too.
        me = psutil.Process()
        kill = lambda: [p.kill() for p in _until(lambda: [c for c in me.children() if c.name() == "unshare"], 5, "cmd")]
        timer = threading.Timer(0.5, kill)
        timer.start()
        res = env.execute("echo partial > partial.txt && sleep 5")
        timer.join()
        self.assertLess(res["returncode"], 0, res)
        self.assertIn("file changes were discarded", res["output"])
        self.assertFalse((self.mirror / "partial.txt").exists())

    def test_pi_command_running_at_switch_is_not_committed(self):
        # Review N1: a commit after the switch would replace build/ with the Pi's version and delete a file
        # Syncthing had meanwhile pulled from the (now live) desktop.
        (self.mirror / "build").mkdir()
        (self.mirror / "build" / "old.o").write_text("old\n")
        env = self._new_pi_env()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            fa = pool.submit(env.execute, "rm -rf build && mkdir build && sleep 2 && echo A > build/a.o")
            time.sleep(0.5)
            self.assertEqual(pool.submit(env.execute, "no_such_tool_999 || true").result()["returncode"], 0)
            self.assertIsNotNone(env._desktop)
            (self.mirror / "build" / "from-desktop.o").write_text("desktop work\n")
            ra = fa.result()
        self.assertIn("moved to the desktop while this ran", ra["output"])
        self.assertEqual(sorted(os.listdir(self.mirror / "build")), ["from-desktop.o", "old.o"])
        self.assertEqual(self.syncthing.scans, [])
        # Same when the desktop wakes up by itself during the command.
        env = self._new_pi_env(fresh_port=True)
        srv = socket.socket()
        self.addCleanup(srv.close)
        srv.bind(("127.0.0.1", env._cfg["ssh_port"]))
        threading.Timer(0.5, srv.listen).start()
        res = env.execute("echo x > x.txt && sleep 1")
        self.assertIn("moved to the desktop while this ran", res["output"])
        self.assertFalse((self.mirror / "x.txt").exists())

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
        self._open_port()
        desk = self._create(DesktopEnvironment)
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

    def test_desktop_exit_255_wakes_and_retries_once(self):
        srv = self._open_port()
        desk = self._create(DesktopEnvironment)
        srv.close()  # simulate desktop going back to sleep
        fail_flag = self.root / "fail_once"
        fail_flag.write_text("1")
        os.environ["FAKE_SSH_FAIL_ONCE"] = str(fail_flag)
        res = desk.execute("echo back-awake")
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("back-awake", res["output"])
        self.assertEqual(self._wol_count(), 1)

    def test_failed_barrier_after_reconnect_is_retried(self):
        self._open_port()
        desk = self._create(DesktopEnvironment)
        self.assertEqual(desk.execute("true")["returncode"], 0)  # barrier passed once
        good_url, ran = desk._cfg["syncthing_url"], self.root / "ran"
        desk._cfg.update(syncthing_url=f"http://127.0.0.1:{_free_port()}", sync_wait_timeout=1)
        fail_flag = self.root / "fail_once"
        fail_flag.write_text("1")
        os.environ["FAKE_SSH_FAIL_ONCE"] = str(fail_flag)  # the next probe finds the connection dead
        for _ in range(2):  # the reconnect's barrier fails, then the next command must retry it
            with self.assertRaisesRegex(EnvironmentConnectionError, "stale desktop"):
                desk.execute(f"echo x >> {ran}")
        self.assertFalse(ran.exists())
        desk._cfg["syncthing_url"] = good_url
        self.assertEqual(desk.execute(f"echo x >> {ran}")["returncode"], 0)
        self.assertTrue(ran.exists())

    def test_desktop_sleep_hands_the_command_back_to_the_pi(self):
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")  # missing on the Pi: 127 -> onto the desktop
        self.assertIsNotNone(env._desktop)
        self._desktop_sleeps(env)
        res = env.execute("echo pi-again > note-back.txt; cat note-back.txt")
        self.assertIsNone(env._desktop)
        self.assertIn("pi-again", res["output"])
        self.assertEqual((self.mirror / "note-back.txt").read_text(), "pi-again\n")  # committed on the Pi
        self.assertEqual(self._wol_count(), 1)  # the wake that got us here; falling back does not re-wake

    def test_command_needing_the_desktop_still_wakes_it(self):
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")
        self._desktop_sleeps(env)
        env.execute("no_such_tool_xyz")  # still missing on the Pi: it must wake rather than fall back
        self.assertEqual(self._wol_count(), 2)
        self.assertIsNotNone(env._desktop)

    def test_background_command_still_wakes_the_desktop(self):
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")
        self._desktop_sleeps(env)
        # Matches _BG_RE, but every part of it runs on the Pi: without the guard the command
        # would simply execute there and no wake would follow.
        env.execute("true; echo nohup hermes_bg_x")
        self.assertEqual(self._wol_count(), 2)
        self.assertIsNotNone(env._desktop)

    def test_unreachable_syncthing_wakes_instead_of_falling_back(self):
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")
        self._desktop_sleeps(env)
        env._cfg["syncthing_url"] = f"http://127.0.0.1:{_free_port()}"  # nothing listening
        with self.assertRaisesRegex(EnvironmentConnectionError, "stale desktop"):
            env.execute("echo x > never-ran.txt")
        self.assertFalse((self.mirror / "never-ran.txt").exists())  # it did not silently run on the Pi

    def test_a_slow_pi_command_does_not_commit_after_a_round_trip(self):
        # The ABA case: _desktop looks like "never left the Pi" again, but the mirror moved
        # underneath. The slow command and the desktop phase touch the SAME path, a command runs
        # after the sleep (a real detach happens), and a "go" file releases the slow command
        # deterministically instead of a sleep race.
        env = self._new_pi_env()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        go = self.root / "go"
        slow = pool.submit(env.execute, f"echo stale > fresh.txt; while [ ! -e {go} ]; do sleep 0.1; done")
        _until(lambda: list((self.root / "work").glob("sleepwalk-*/cmd-*/u/fresh.txt")), 10, "slow wrote upper")
        env.execute("no_such_tool_xyz")  # Pi -> Desktop
        self._desktop_sleeps(env)
        (self.mirror / "fresh.txt").write_text("newer\n", encoding="utf-8")  # what the desktop phase wrote
        env.execute("echo back")  # Desktop -> Pi actually happens: the session detaches and runs here
        self.assertIsNone(env._desktop)
        go.write_text("1")
        res = slow.result(timeout=40)
        self.assertIn("discarded", res["output"])  # the gen guard refused the stale overlay
        self.assertEqual((self.mirror / "fresh.txt").read_text(), "newer\n")  # the newer content survived

    def test_concurrent_sleep_commands_share_one_desktop(self):
        # Review R1: two commands can both find the desktop asleep. The first re-switches to a new
        # desktop (holding _commit_lock through the whole wake); the second's detach lands on the
        # lock only after that desktop exists and is in use, and the second command then drops the
        # dead desktop — its __del__ cleanup fires mid-test on its own thread. The stale detach must
        # not clear the live successor, and the stale cleanup must not be able to close it: cleanup()
        # sends ssh -O exit over the ControlPath family it knows, so the dead desktop's family must
        # not contain the successor's socket.
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")  # D1 via WoL
        self._desktop_sleeps(env)  # port closed; fake ssh fails once
        os.environ.pop("FAKE_SSH_FAIL_ONCE")  # from here the marker below drives every probe
        asleep = self.root / "asleep"
        asleep.write_text("1")
        _write_exec(self.fakebin / "ssh", _FAKE_SSH.replace(
            "set -e\n", f"set -e\nif [ -e {asleep} ]; then sleep 1; exit 255; fi\n", 1))
        srv = shlex.join([sys.executable, "-m", "http.server", "--bind", "127.0.0.1", str(self.port)])
        env._cfg["wol_command"] = (
            f"echo wol >> {self.wol_log}; sleep 1; rm -f {asleep}; sleep 1; "
            f"setsid {srv} </dev/null >/dev/null 2>&1 & echo $! >> {self.pid_file}")
        created, ran_on, cleaned = [], [], []
        a_probing, b_on_desktop = threading.Event(), threading.Event()
        orig_init, orig_exec, orig_cleanup = (
            DesktopEnvironment.__init__, DesktopEnvironment.execute, DesktopEnvironment.cleanup)
        orig_probe = DesktopEnvironment._run_ssh

        def rec_init(d, *a, **k):
            orig_init(d, *a, **k)
            created.append(d)  # D1 predates the patch; only successors are recorded

        def rec_exec(d, *a, **k):
            if a and a[0] == "echo b" and d not in created:
                # b entered execute on D1 itself — created holds only successors, so a desktop in
                # it is a successor. On a successor the event stays unset and the 30 s wait below
                # fails loudly: the stale-detach-vs-live-successor shape would otherwise go
                # unobserved while the socket assertion still passed.
                b_on_desktop.set()
            res = orig_exec(d, *a, **k)
            ran_on.append(d)  # only completed runs; a raised _DesktopAsleep never gets here
            return res

        def rec_cleanup(d):
            cleaned.append(d)
            orig_cleanup(d)

        def rec_probe(d, remote_cmd, timeout):
            if remote_cmd == "true":
                a_probing.set()  # a's sleep probe runs under D1._wake_lock, for its whole duration
            return orig_probe(d, remote_cmd, timeout)

        for name, rec in (("__init__", rec_init), ("execute", rec_exec), ("cleanup", rec_cleanup),
                          ("_run_ssh", rec_probe)):
            p = unittest.mock.patch.object(DesktopEnvironment, name, rec)
            p.start()
            self.addCleanup(p.stop)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(env.execute, "no_such_tool_xyz")
            # Order the commands by signal, not by a fixed sleep: b is submitted only once a is
            # inside its probe, holding D1._wake_lock. a cannot leave the probe (and so cannot
            # detach) before the fake ssh's 1 s sleep ends, so b is guaranteed to enter D1's
            # execute and hold D1 until its own detach lands — the race this test exists for.
            self.assertTrue(a_probing.wait(30), "a never started probing the sleeping desktop")
            b = pool.submit(env.execute, "echo b")
            self.assertTrue(b_on_desktop.wait(30), "b never entered the desktop phase")
            ra, rb = a.result(timeout=60), b.result(timeout=60)
        self.assertEqual(ra["returncode"], 127, ra)  # a: the tool is missing on the desktop too
        self.assertEqual(rb["returncode"], 0, rb)
        # b's handler drops the dead desktop when its except block ends, so its __del__ cleanup has
        # already fired (inline on b's thread) — the stale-cleanup race is exercised, not masked by
        # a keep-alive reference. It must not be able to reach the live successor: cleanup() sends
        # -O exit over the ControlPath family the desktop knows, and a fall_back desktop's family is
        # its own (probe_only), never the shared user@host:port socket the successor rides.
        self.assertEqual(len(cleaned), 1, "the dead desktop's __del__ cleanup must fire mid-test")
        successor = created[0]
        for d in cleaned:
            self.assertNotIn(
                successor.control_socket, d._control_sockets(),
                "the stale desktop's cleanup could close the live successor's ControlMaster")
        # The session converged on the one desktop a switched to: a stale detach neither spun up
        # another environment nor touched the live one.
        self.assertEqual(len(created), 1, "a stale detach must not spin up another desktop")
        self.assertIs(env._desktop, created[0])
        self.assertEqual(ran_on, [created[0], created[0]], "both commands must share the one desktop")

    def test_desktop_that_flaps_back_to_sleep_is_reported_not_raised(self):
        # Review R6: the desktop the session just switched to can fail both probes too (a flap
        # mid-handshake). That must surface as EnvironmentConnectionError, not as the private
        # _DesktopAsleep leaking out of execute().
        env = self._new_pi_env()
        env.execute("no_such_tool_xyz")  # D1 via WoL
        self._desktop_sleeps(env)  # port closed; fake ssh fails once: D1 declares itself asleep
        asleep = self.root / "asleep"
        _write_exec(self.fakebin / "ssh", _FAKE_SSH.replace(
            "set -e\n", f"set -e\nif [ -e {asleep} ]; then exit 255; fi\n", 1))  # not written yet:
        orig_init = DesktopEnvironment.__init__  # the new desktop connects while the host is up,

        def rec_init(d, *a, **k):
            orig_init(d, *a, **k)  # then flaps behind it: every probe fails, the host is down
            asleep.write_text("1")
            if self.pid_file.is_file():  # kill the wake server the new desktop just connected to
                for pid in map(int, self.pid_file.read_text().split()[-1:]):
                    for p in _process_tree(pid):
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(p, signal.SIGKILL)

        p = unittest.mock.patch.object(DesktopEnvironment, "__init__", rec_init)
        p.start()
        self.addCleanup(p.stop)
        with self.assertRaisesRegex(EnvironmentConnectionError, "back to sleep"):
            env.execute("true; echo nohup hermes_bg_x")  # background: the Pi refuses it -> switch
        self.assertEqual(self._wol_count(), 2)
        self.assertIsNone(env._desktop)  # the flapping desktop was handed back; the session is on the Pi

    def test_sleep_refuses_fallback_for_unsafe_cwd(self):
        # Review R3: the cwd guard runs on the reverse transition only. In the Pi phase a cwd
        # missing from the mirror legitimately fails its cd (exit 126) and stays on the Pi; on the
        # reverse transition a session cwd that left desktop_path, an explicit cwd outside it, or a
        # directory that exists only on the desktop must wake — /tmp and ~ exist on the Pi, so
        # running there would touch the Pi's real filesystem outside the overlay.
        note = str(self.desktop / "sub" / "note.txt")  # from-desktop in the desktop phase, from-mirror in the overlay
        for case in ("left-workspace", "explicit-outside", "missing-from-mirror"):
            with self.subTest(case=case):
                env = self._new_pi_env(fresh_port=True)
                env.execute("no_such_tool_xyz")  # onto the desktop
                if case == "left-workspace":
                    env.execute("cd /tmp")  # a desktop-phase cd carries over, unclamped
                elif case == "missing-from-mirror":
                    (self.desktop / "unannounced").mkdir()  # exists on the desktop, never announced
                    env.execute(f"cd {self.desktop / 'unannounced'}")
                self._desktop_sleeps(env)
                before = self._wol_count()
                res = env.execute(f"cat {note}", cwd="/tmp" if case == "explicit-outside" else "")
                self.assertEqual(self._wol_count(), before + 1)  # woke; did not fall back to the Pi
                self.assertIsNotNone(env._desktop)
                self.assertEqual(res["returncode"], 0, res)
                self.assertIn("from-desktop", res["output"])  # ran on the desktop, not on the Pi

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
        self.pid_file.write_text(f"{sshd_proc.pid}\n")  # tearDown kills these
        _until(lambda: socket.create_connection(("127.0.0.1", self.port), timeout=0.1).close() or True, 5, "sshd")
        os.environ["SLEEPWALK_SSH_KEY"] = str(user_key)
        os.environ["SLEEPWALK_INHIBIT_EXEC"] = str(self.fakebin / "inhibit-exec")
        self._set_wol(cmd=sshd_cmd)

        desk = self._create(DesktopEnvironment)
        self.assertIn("before-sleep", desk.execute("echo before-sleep")["output"])
        self.assertIn("ServerAliveInterval=5", ssh_args_log.read_text())
        self.assertIn("ServerAliveCountMax=2", ssh_args_log.read_text())

        # Freeze the active sshd session (existing TCP goes silent) and stop the listener (port closed).
        session_pids = _process_tree(sshd_proc.pid)[1:]
        self.assertTrue(session_pids, "expected live sshd session child for ControlMaster")
        with self.pid_file.open("a") as f:
            f.writelines(f"{pid}\n" for pid in session_pids)
        for pid in session_pids:
            os.kill(pid, signal.SIGSTOP)
        sshd_proc.kill()
        sshd_proc.wait(timeout=3)

        t0 = time.monotonic()
        res = desk.execute("echo after-wake", timeout=25)
        self.assertEqual(res["returncode"], 0, res)
        self.assertIn("after-wake", res["output"])
        self.assertEqual(self._wol_count(), 1)
        self.assertLess(time.monotonic() - t0, 20.0)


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
        _rmtree(self.desktop)
        self.desktop.mkdir()
        self.folder = uuid.uuid4().hex[:10]
        for st, path in ((self.pi, self.mirror), (self.desk, self.desktop)):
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
