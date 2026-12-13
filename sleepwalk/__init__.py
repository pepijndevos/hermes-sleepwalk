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
from tools.environments.base_output import _popen_bash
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
command() { builtin command "$@" && return; local rc=$?; [[ ${1-} == -*[vV]* ]] && _sw_cnf; return $rc; }
type() { builtin type "$@" && return; local rc=$?; _sw_cnf; return $rc; }
hash() { builtin hash "$@" && return; local rc=$?; _sw_cnf; return $rc; }
export -f _sw_cnf command_not_found_handle command type hash
"""


class _CmdRun(NamedTuple):
    root: Path
    upper: Path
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


def _rmtree(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        for root, dirs, _ in os.walk(path):
            for d in dirs:
                entry = os.path.join(root, d)
                if not os.path.islink(entry):
                    with contextlib.suppress(OSError):
                        os.chmod(entry, 0o700)
    shutil.rmtree(path, ignore_errors=True)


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

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        with self._wake_lock:
            try:
                dead = self._run_ssh("true", timeout=15).returncode == 255
            except subprocess.TimeoutExpired:
                dead = True
            if dead:
                for sock in self._control_sockets():
                    with contextlib.suppress(OSError):
                        sock.unlink()
                if not _port_open(self._cfg["ssh_host"], self._cfg["ssh_port"]):
                    _wake_and_wait(self._cfg)
        return super().execute(command, cwd=cwd, **kwargs)


class PiEnvironment(BaseEnvironment):
    uses_host_filesystem = False
    cleanup_stops_processes = False

    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int) -> None:
        self._cfg = cfg
        self._desktop: DesktopEnvironment | None = None
        self._lock = threading.Lock()
        desktop = cfg["desktop_path"]
        super().__init__(cwd=_resolve_cwd(cwd, desktop), timeout=timeout, persist_env=False)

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
            "--", "/bin/bash", "--noprofile", "--norc", "-c", cmd_string,
        ]
        try:
            proc = _popen_bash(argv, stdin_data)
        except BaseException:
            _rmtree(cmd_dir)
            raise
        proc._sw_cmd = _CmdRun(root=cmd_dir, upper=upper, cnf=flag_dir / "cnf")
        return proc

    def _wait_for_process(self, proc, *args, **kwargs) -> dict:
        cmd: _CmdRun | None = getattr(proc, "_sw_cmd", None)
        try:
            res = super()._wait_for_process(proc, *args, **kwargs)
            if cmd is not None:
                res["_sw_dirty"] = cmd.cnf.is_file() or any(cmd.upper.iterdir())
            return res
        finally:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                if proc.poll() is None:
                    proc.wait(timeout=2)
            if cmd is not None:
                _rmtree(cmd.root)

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
        if _port_open(cfg["ssh_host"], cfg["ssh_port"]):
            return DesktopEnvironment(cfg, cwd or cfg["desktop_path"], timeout)
        return PiEnvironment(cfg, cwd, timeout)


def register(ctx: Any) -> None:
    ctx.register_terminal_environment_provider(SleepwalkProvider(ctx))
