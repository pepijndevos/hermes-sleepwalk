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
from typing import Any

from agent.terminal_env_provider import TerminalEnvironmentProvider
from tools.environments.base import BaseEnvironment, EnvironmentConnectionError
from tools.environments.ssh import SSHEnvironment

DEFAULT_ALLOWLIST = tuple(
    "bash sh cat ls rg find sort awk grep tr xargs mktemp mv wc head tail "
    "sed cut base64 sha256sum stat chmod mkdir rm readlink dirname".split()
)
_SYS_DIRS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/opt")
_BG_RE = re.compile(r"\bnohup\b.*hermes_bg_")
_BASH_ENV = (
    'command_not_found_handle() { printf "%s\\n" "$1" >> "$_SW_CNF" 2>/dev/null || true; '
    'printf "bash: %s: command not found\\n" "$1" >&2; return 127; }\n'
    'export -f command_not_found_handle\n'
)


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
            raise EnvironmentConnectionError(f"WoL failed: {(res.stderr or res.stdout).strip() or res.returncode}")
    deadline = time.monotonic() + max(1, cfg["ssh_wait_timeout"])
    while time.monotonic() < deadline:
        if _port_open(cfg["ssh_host"], cfg["ssh_port"], min(1.0, max(0.1, deadline - time.monotonic()))):
            return
        time.sleep(0.2)
    raise EnvironmentConnectionError(f"SSH {cfg['ssh_host']}:{cfg['ssh_port']} unreachable after {cfg['ssh_wait_timeout']}s")


def _rmtree(path: Path) -> None:
    # Overlayfs workdirs contain 0000 subdirs that shutil.rmtree cannot delete without chmod.
    for root, dirs, _ in os.walk(path):
        for d in dirs:
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(root, d), 0o700)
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
        self._cfg, self._inhibit, self._wake_lock = cfg, threading.local(), threading.Lock()
        super().__init__(
            host=cfg["ssh_host"], user=cfg["ssh_user"], cwd=cwd, timeout=timeout,
            port=cfg["ssh_port"], key_path=cfg["ssh_key"], sync_files=False, persistent=False,
        )

    def _build_ssh_command(self, extra_args=None, send_env=()):
        cmd = super()._build_ssh_command(extra_args=extra_args, send_env=send_env)
        return cmd + [shlex.quote(self._cfg["inhibit_exec"]), "--"] if getattr(self._inhibit, "on", False) else cmd

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: str | None = None):
        self._inhibit.on = True
        try:
            return super()._run_bash(cmd_string, login=login, timeout=timeout, stdin_data=stdin_data)
        finally:
            self._inhibit.on = False

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        res = super().execute(command, cwd=cwd, **kwargs)
        if res.get("returncode") == 255:
            with self._wake_lock:
                with contextlib.suppress(OSError):
                    self.control_socket.unlink()
                if not _port_open(self._cfg["ssh_host"], self._cfg["ssh_port"]):
                    _wake_and_wait(self._cfg)
            res = super().execute(command, cwd=cwd, **kwargs)
        return res


class PiEnvironment(BaseEnvironment):
    uses_host_filesystem = False
    cleanup_stops_processes = False

    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int) -> None:
        self._cfg, self._desktop, self._lock = cfg, None, threading.Lock()
        desktop = cfg["desktop_path"]
        cand = os.path.normpath(cwd if os.path.isabs(cwd) else os.path.join(desktop, cwd)) if cwd and cwd != "~" else desktop
        super().__init__(cwd=cand if cand == desktop or cand.startswith(desktop + "/") else desktop, timeout=timeout, persist_env=False)

        self._work_root = Path(tempfile.mkdtemp(prefix="sleepwalk-"))
        bin_dir, env_sh = self._work_root / "bin", self._work_root / "env.sh"
        bin_dir.mkdir()
        env_sh.write_text(_BASH_ENV, encoding="utf-8")

        search = os.environ.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        extra: set[str] = set()
        for name in cfg["allowlist"]:
            if "/" not in name and not (bin_dir / name).is_symlink() and (target := shutil.which(name, path=search)):
                (bin_dir / name).symlink_to(target)
                extra.update(p for p in (target, os.path.realpath(target)) if not any(p == d or p.startswith(d + "/") for d in _SYS_DIRS))

        self._bash = "/.sleepwalk/bin/bash" if (bin_dir / "bash").is_symlink() else (shutil.which("bash") or "/bin/bash")
        prefix = [shutil.which("bwrap") or "bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent", "--clearenv"]
        for d in _SYS_DIRS:
            prefix += ["--symlink", os.readlink(d), d] if os.path.islink(d) else (["--ro-bind", d, d] if os.path.isdir(d) else [])
        prefix += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        if (tmp := self.get_temp_dir()) != "/tmp":
            os.makedirs(tmp, exist_ok=True)
            prefix += ["--bind", tmp, tmp]
        prefix += ["--ro-bind", str(bin_dir), "/.sleepwalk/bin", "--ro-bind", str(env_sh), "/.sleepwalk/env.sh"]
        prefix += [a for p in sorted(extra) for a in ("--ro-bind", p, p)]
        prefix += [
            "--setenv", "PATH", "/.sleepwalk/bin", "--setenv", "HOME", desktop,
            "--setenv", "TMPDIR", self.get_temp_dir(), "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
            "--setenv", "BASH_ENV", "/.sleepwalk/env.sh", "--setenv", "_SW_CNF", "/.sleepwalk/flag/cnf",
        ]
        self._bwrap_prefix = prefix

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: str | None = None):
        cmd_dir = Path(tempfile.mkdtemp(prefix="cmd-", dir=self._work_root))
        upper, work, flag_dir = cmd_dir / "u", cmd_dir / "w", cmd_dir / "f"
        for d in (upper, work, flag_dir):
            d.mkdir()
        argv = [
            *self._bwrap_prefix, "--bind", str(flag_dir), "/.sleepwalk/flag",
            "--overlay-src", self._cfg["mirror_dir"], "--overlay", str(upper), str(work), self._cfg["desktop_path"],
            "--chdir", self._cfg["desktop_path"], "--", self._bash, "--noprofile", "--norc", "-c", cmd_string,
        ]
        try:
            proc = subprocess.Popen(
                argv, text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            )
        except BaseException:
            _rmtree(cmd_dir)
            raise
        proc._sw_cmd = (cmd_dir, upper, flag_dir / "cnf")
        proc._sw_stdin = _feed_stdin(proc, stdin_data) if stdin_data is not None else None
        return proc

    def _wait_for_process(self, proc, *args, **kwargs) -> dict:
        cmd = getattr(proc, "_sw_cmd", None)
        try:
            res = super()._wait_for_process(proc, *args, **kwargs)
            if stdin_t := getattr(proc, "_sw_stdin", None):
                stdin_t.join(timeout=5)
            if cmd is not None:
                res["_sw_switch"] = res.get("returncode") == 127 or cmd[2].is_file() or any(cmd[1].iterdir())
            return res
        finally:
            if cmd is not None:
                _rmtree(cmd[0])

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
        if not res.pop("_sw_switch", False):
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
        return bool(shutil.which("bwrap") and c["mirror_dir"] and os.path.isdir(c["mirror_dir"])
                    and c["desktop_path"] and os.path.isabs(c["desktop_path"]) and c["ssh_host"])

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default", **kwargs: Any):
        cfg = _load_cfg(self._ctx)
        start_cwd = cwd if cwd and cwd != "~" else cfg["desktop_path"]
        return DesktopEnvironment(cfg, start_cwd, timeout) if _port_open(cfg["ssh_host"], cfg["ssh_port"]) else PiEnvironment(cfg, start_cwd, timeout)


def register(ctx: Any) -> None:
    ctx.register_terminal_environment_provider(SleepwalkProvider(ctx))
