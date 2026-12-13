"""Hermes terminal backend: read-only bwrap mirror on the Pi, WoL + inhibited SSH on desktop."""

from __future__ import annotations

import contextlib
import getpass
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

from agent.terminal_env_provider import TerminalEnvironmentProvider
from tools.environments.base import BaseEnvironment, EnvironmentConnectionError
from tools.environments.ssh import SSHEnvironment

DEFAULT_ALLOWLIST = tuple(
    "bash sh cat ls rg find sort awk grep tr xargs mktemp mv wc head tail "
    "sed cut base64 sha256sum stat chmod mkdir rm readlink dirname uname".split()
)
_SYS_DIRS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/opt")
_SYS_BIN_DIRS = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
_BG_RE = re.compile(r"\bnohup\b.*hermes_bg_")

_BASH_ENV = """\
_sw_cnf() { printf '1\\n' >> "$_SW_CNF" 2>/dev/null || true; }
command_not_found_handle() {
  _sw_cnf
  printf 'bash: %s: command not found\\n' "$1" >&2
  return 127
}
command() {
  local rc=0 v=0 a
  for a in "$@"; do
    case "$a" in --) break;; -*[vV]*) v=1;; -*) ;; *) break;; esac
  done
  builtin command "$@" || rc=$?
  [ "$rc" -ne 0 ] && { [ "$v" -eq 1 ] || [ "$rc" -eq 127 ]; } && _sw_cnf
  return "$rc"
}
type() {
  local rc=0
  builtin type "$@" || rc=$?
  [ "$rc" -eq 1 ] && _sw_cnf
  return "$rc"
}
hash() {
  local rc=0 q=1 a
  for a in "$@"; do
    case "$a" in --) break;; -*[drtlp]*) q=0;; -*) ;; *) break;; esac
  done
  builtin hash "$@" || rc=$?
  [ "$q" -eq 1 ] && [ "$rc" -eq 1 ] && _sw_cnf
  return "$rc"
}
export -f _sw_cnf command_not_found_handle command type hash
"""


class _CmdRun(NamedTuple):
    root: Path
    upper: Path
    work: Path
    cnf: Path


def _is_sys_path(path: str) -> bool:
    return any(path == d or path.startswith(d + "/") for d in _SYS_DIRS)


def _resolve_cwd(cwd: str, desktop_path: str) -> str:
    if not cwd or cwd == "~":
        return desktop_path
    path = os.path.normpath(cwd if os.path.isabs(cwd) else os.path.join(desktop_path, cwd))
    prefix = desktop_path.rstrip("/") + "/"
    return path if path == desktop_path or path.startswith(prefix) else desktop_path


def _load_cfg(ctx: Any = None) -> dict[str, Any]:
    def get(key: str, default: Any = "") -> Any:
        val = os.getenv(f"SLEEPWALK_{key.upper()}")
        if val in (None, "") and ctx is not None:
            with contextlib.suppress(Exception):
                val = ctx.get_config(key, None)
        return default if val in (None, "") else val

    allow = get("allowlist", DEFAULT_ALLOWLIST)
    allow = tuple(allow.replace(",", " ").split()) if isinstance(allow, str) else tuple(allow)
    host, user = str(get("ssh_host")).strip(), str(get("ssh_user")).strip()
    if "@" in host and not user:
        user, host = host.split("@", 1)
    desktop, mirror, key = (str(get(k)).strip() for k in ("desktop_path", "mirror_dir", "ssh_key"))
    return {
        "mirror_dir": os.path.expanduser(mirror) if mirror else "",
        "desktop_path": os.path.normpath(desktop) if desktop else "",
        "ssh_host": host, "ssh_user": user or getpass.getuser(), "ssh_port": int(get("ssh_port", 22)),
        "ssh_key": os.path.expanduser(key) if key else "", "wol_command": str(get("wol_command")).strip(),
        "ssh_wait_timeout": int(get("ssh_wait_timeout", 90)),
        "inhibit_exec": str(get("inhibit_exec", "inhibit-exec")).strip(),
        "allowlist": allow or DEFAULT_ALLOWLIST,
    }


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wake_and_wait(cfg: dict[str, Any]) -> None:
    if cfg["wol_command"]:
        res = subprocess.run(cfg["wol_command"], shell=True, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip() or res.returncode
            raise EnvironmentConnectionError(f"WoL failed: {detail}")
    deadline = time.monotonic() + max(1, cfg["ssh_wait_timeout"])
    while time.monotonic() < deadline:
        wait = min(1.0, max(0.1, deadline - time.monotonic()))
        if _port_open(cfg["ssh_host"], cfg["ssh_port"], wait):
            return
        time.sleep(0.2)
    raise EnvironmentConnectionError(
        f"SSH {cfg['ssh_host']}:{cfg['ssh_port']} unreachable after {cfg['ssh_wait_timeout']}s"
    )


def _rmtree(path: Path, *, work_dir: Path | None = None) -> None:
    # Overlayfs leaves 0000 subdirs inside its own work dir; chmod only there, never symlinks.
    if work_dir is not None and work_dir.is_dir() and not work_dir.is_symlink():
        for root, dirs, _ in os.walk(work_dir):
            for d in dirs:
                entry = os.path.join(root, d)
                if not os.path.islink(entry):
                    with contextlib.suppress(OSError):
                        os.chmod(entry, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def _feed_stdin(proc: subprocess.Popen, data: str) -> threading.Thread:
    def write() -> None:
        with contextlib.suppress(OSError):
            proc.stdin.buffer.write(data.encode("utf-8", "surrogateescape"))
        with contextlib.suppress(OSError):
            proc.stdin.close()

    t = threading.Thread(target=write, daemon=True)
    t.start()
    return t


class DesktopEnvironment(SSHEnvironment):
    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int) -> None:
        self._cfg = cfg
        self._wake_lock = threading.Lock()
        super().__init__(
            host=cfg["ssh_host"], user=cfg["ssh_user"], cwd=cwd, timeout=timeout,
            port=cfg["ssh_port"], key_path=cfg["ssh_key"], sync_files=False, persistent=False,
        )

    def _build_ssh_command(self, extra_args=None, send_env=()):
        keepalive = ["-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
        cmd = super()._build_ssh_command(extra_args=[*keepalive, *(extra_args or ())], send_env=send_env)
        return [*cmd, shlex.quote(self._cfg["inhibit_exec"]), "--"]

    def _unlink_control_sockets(self) -> None:
        sock = Path(self.control_socket)
        siblings = sock.parent.glob(f"{sock.stem[:8]}*.sock") if sock.parent.is_dir() else ()
        for target in {sock, *siblings}:
            with contextlib.suppress(OSError):
                target.unlink()

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        res = super().execute(command, cwd=cwd, **kwargs)
        if res.get("returncode") == 255 and not res.get("cwd_observed"):
            with self._wake_lock:
                self._unlink_control_sockets()
                if not _port_open(self._cfg["ssh_host"], self._cfg["ssh_port"]):
                    _wake_and_wait(self._cfg)
            res = super().execute(command, cwd=cwd, **kwargs)
        return res


class PiEnvironment(BaseEnvironment):
    uses_host_filesystem = False
    cleanup_stops_processes = False

    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int) -> None:
        self._cfg = cfg
        self._desktop: DesktopEnvironment | None = None
        self._lock = threading.Lock()
        desktop = cfg["desktop_path"]
        super().__init__(cwd=cwd or desktop, timeout=timeout, persist_env=False)

        self._work_root = Path(tempfile.mkdtemp(prefix="sleepwalk-"))
        bin_dir, tmp_dir, env_sh = self._work_root / "bin", self._work_root / "tmp", self._work_root / "env.sh"
        bin_dir.mkdir()
        tmp_dir.mkdir()
        env_sh.write_text(_BASH_ENV, encoding="utf-8")

        path_dirs = [*os.environ.get("PATH", "").split(":"), *_SYS_BIN_DIRS]
        search = ":".join(dict.fromkeys(d for d in path_dirs if d and _is_sys_path(d)))
        for name in cfg["allowlist"]:
            if "/" in name or (bin_dir / name).is_symlink():
                continue
            target = shutil.which(name, path=search)
            if target and _is_sys_path(os.path.realpath(target)):
                (bin_dir / name).symlink_to(target)

        self._bash = (
            "/.sleepwalk/bin/bash" if (bin_dir / "bash").is_symlink()
            else (shutil.which("bash", path=search) or "/bin/bash")
        )
        prefix = [
            shutil.which("bwrap") or "bwrap",
            "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session", "--clearenv",
        ]
        for d in _SYS_DIRS:
            if os.path.islink(d):
                prefix.extend(["--symlink", os.readlink(d), d])
            elif os.path.isdir(d):
                prefix.extend(["--ro-bind", d, d])
        prefix.extend([
            "--dev", "/dev", "--proc", "/proc", "--bind", str(tmp_dir), "/tmp",
            "--ro-bind", str(bin_dir), "/.sleepwalk/bin", "--ro-bind", str(env_sh), "/.sleepwalk/env.sh",
            "--setenv", "PATH", "/.sleepwalk/bin", "--setenv", "HOME", desktop,
            "--setenv", "TMPDIR", "/tmp", "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
            "--setenv", "BASH_ENV", "/.sleepwalk/env.sh", "--setenv", "_SW_CNF", "/.sleepwalk/flag/cnf",
        ])
        self._bwrap_prefix = prefix

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: str | None = None):
        cmd_dir = Path(tempfile.mkdtemp(prefix="cmd-", dir=self._work_root))
        upper, work, flag_dir = cmd_dir / "u", cmd_dir / "w", cmd_dir / "f"
        for d in (upper, work, flag_dir):
            d.mkdir()
        argv = [
            *self._bwrap_prefix, "--bind", str(flag_dir), "/.sleepwalk/flag",
            "--overlay-src", self._cfg["mirror_dir"], "--overlay", str(upper), str(work), self._cfg["desktop_path"],
            "--remount-ro", "/", "--chdir", self._cfg["desktop_path"],
            "--", self._bash, "--noprofile", "--norc", "-c", cmd_string,
        ]
        try:
            proc = subprocess.Popen(
                argv, text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            )
        except BaseException:
            _rmtree(cmd_dir, work_dir=work)
            raise
        proc._sw_cmd = _CmdRun(root=cmd_dir, upper=upper, work=work, cnf=flag_dir / "cnf")
        proc._sw_stdin = _feed_stdin(proc, stdin_data) if stdin_data is not None else None
        return proc

    def _wait_for_process(self, proc, *args, **kwargs) -> dict:
        cmd: _CmdRun | None = getattr(proc, "_sw_cmd", None)
        try:
            res = super()._wait_for_process(proc, *args, **kwargs)
            if stdin_t := getattr(proc, "_sw_stdin", None):
                stdin_t.join(timeout=5)
            if cmd is not None:
                res["_sw_dirty"] = cmd.cnf.is_file() or any(cmd.upper.iterdir())
            return res
        finally:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                if proc.poll() is None:
                    proc.wait(timeout=2)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
            if cmd is not None:
                _rmtree(cmd.root, work_dir=cmd.work)

    def _switch(self, cwd: str) -> DesktopEnvironment:
        with self._lock:
            if self._desktop is None:
                _wake_and_wait(self._cfg)
                self._desktop = DesktopEnvironment(self._cfg, cwd=cwd, timeout=self.timeout)
            return self._desktop

    def _run_desktop(self, desktop: DesktopEnvironment, command: str, cwd: str, kwargs: dict) -> dict:
        res = desktop.execute(command, cwd=cwd or self.cwd, **kwargs)
        self.cwd = desktop.cwd
        return res

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        if self._desktop is not None:
            return self._run_desktop(self._desktop, command, cwd, kwargs)
        if _BG_RE.search(command):
            return self._run_desktop(self._switch(self.cwd), command, cwd, kwargs)
        prev_cwd = self.cwd
        res = super().execute(command, cwd=cwd, **kwargs)
        dirty = res.pop("_sw_dirty", False)
        rc = res.get("returncode")
        should_switch = (
            not res.get("hermes_interrupted")
            and (dirty or rc == 127 or (rc == 126 and res.get("cwd_observed")))
        )
        if not should_switch:
            return res
        self.cwd = prev_cwd
        return self._run_desktop(self._switch(prev_cwd), command, cwd, kwargs)

    def cleanup(self) -> None:
        if self._desktop is not None:
            self._desktop.cleanup()
        for cmd_dir in self._work_root.glob("cmd-*"):
            _rmtree(cmd_dir, work_dir=cmd_dir / "w")
        _rmtree(self._work_root)


class SleepwalkProvider(TerminalEnvironmentProvider):
    name = "sleepwalk"
    display_name = "Sleepwalk (Pi -> Desktop)"
    is_remote = True
    is_container = False

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx

    @property
    def description(self) -> str:
        return "Read-only bwrap mirror on the Pi; wakes desktop via WoL and switches to inhibited SSH on demand."

    @property
    def default_cwd(self) -> str | None:
        return _load_cfg(self._ctx)["desktop_path"] or None

    def is_available(self) -> bool:
        c = _load_cfg(self._ctx)
        return bool(
            shutil.which("bwrap") and c["mirror_dir"] and os.path.isdir(c["mirror_dir"])
            and c["desktop_path"] and os.path.isabs(c["desktop_path"]) and c["ssh_host"]
        )

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default", **kwargs: Any):
        cfg = _load_cfg(self._ctx)
        start_cwd = _resolve_cwd(cwd, cfg["desktop_path"])
        if _port_open(cfg["ssh_host"], cfg["ssh_port"]):
            return DesktopEnvironment(cfg, start_cwd, timeout)
        return PiEnvironment(cfg, start_cwd, timeout)


def register(ctx: Any) -> None:
    ctx.register_terminal_environment_provider(SleepwalkProvider(ctx))
