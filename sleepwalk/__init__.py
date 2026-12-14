"""Hermes terminal backend: read-write overlay on the Pi's Syncthing mirror, WoL + inhibited SSH on desktop."""

from __future__ import annotations

import contextlib
import getpass
import json
import logging
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, NamedTuple

from agent.terminal_env_provider import TerminalEnvironmentProvider
from tools.environments.base import BaseEnvironment, EnvironmentConnectionError
from tools.environments.base_output import _popen_bash
from tools.environments.ssh import SSHEnvironment

logger = logging.getLogger(__name__)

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
# Runs as pid 1 of a fresh pid + private mount namespace: mount the overlay at overlay_mount, bind this
# command's flag dir at the session's fixed _SW_CNF location, make the mirror itself read-only (direct
# writes get EROFS; the overlay keeps its lower dir), then exec the wrapped command.
_NS_SCRIPT = (
    'M=$1; shift; "$M" -t overlay overlay -o "$1" "$2" && "$M" -o bind "$3" "$4" && "$M" -o bind "$5" "$5" '
    '&& "$M" -o bind,remount,ro "$5" && exec /bin/bash --noprofile --norc -c "$6"'
)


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
    desktop, mirror, key, work, mnt = (
        str(get(k)).strip() for k in ("desktop_path", "mirror_dir", "ssh_key", "work_dir", "overlay_mount")
    )
    return {
        "mirror_dir": os.path.expanduser(mirror) if mirror else "",
        "desktop_path": os.path.normpath(desktop) if desktop else "",
        "overlay_mount": os.path.normpath(mnt) if mnt else "",
        "work_dir": os.path.expanduser(work) if work else None,
        "ssh_host": host, "ssh_user": user or getpass.getuser(), "ssh_port": int(get("ssh_port", 22)),
        "ssh_key": os.path.expanduser(key) if key else "", "wol_command": str(get("wol_command")).strip(),
        "ssh_wait_timeout": int(get("ssh_wait_timeout", 90)),
        "inhibit_exec": str(get("inhibit_exec", "inhibit-exec")).strip(),
        "allowlist": allow or DEFAULT_ALLOWLIST,
        "syncthing_url": str(get("syncthing_url")).strip().rstrip("/"),
        "syncthing_api_key": str(get("syncthing_api_key")).strip(),
        "syncthing_folder": str(get("syncthing_folder")).strip(),
        "desktop_device_id": str(get("desktop_device_id")).strip(),
        "sync_wait_timeout": int(get("sync_wait_timeout", 120)),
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


def _syncthing(cfg: dict[str, Any], path: str, method: str = "GET", timeout: float = 10, **params: Any) -> dict:
    query = urllib.parse.urlencode({"folder": cfg["syncthing_folder"], **params}, doseq=True)
    req = urllib.request.Request(
        f"{cfg['syncthing_url']}{path}?{query}", method=method, headers={"X-API-Key": cfg["syncthing_api_key"]}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    return json.loads(body) if body.strip() else {}


def _check_desktop_device(cfg: dict[str, Any]) -> None:
    dev, folder = cfg["desktop_device_id"], cfg["syncthing_folder"]
    if dev == _syncthing(cfg, "/rest/system/status")["myID"]:
        raise EnvironmentConnectionError(f"desktop_device_id {dev} is the Pi's own Syncthing ID; set the desktop's ID")
    shared = _syncthing(cfg, f"/rest/config/folders/{urllib.parse.quote(folder, safe='')}")["devices"]
    if dev not in {d["deviceID"] for d in shared}:
        raise EnvironmentConnectionError(f"desktop_device_id {dev} is not a device of Syncthing folder {folder!r}")


def _wait_desktop_synced(cfg: dict[str, Any]) -> None:
    """Pi->desktop barrier: the desktop device must have everything the Pi's Syncthing has."""
    deadline = time.monotonic() + cfg["sync_wait_timeout"]
    while True:
        try:
            _check_desktop_device(cfg)  # completion for the Pi's own ID is always 100: never accept it
            c = _syncthing(cfg, "/rest/db/completion", device=cfg["desktop_device_id"])
            if c["completion"] == 100 and c["needItems"] == 0 and c.get("needDeletes", 0) == 0:
                return
            state = f"completion {c['completion']}%, {c['needItems']} items, {c.get('needDeletes', 0)} deletes pending"
        except (OSError, ValueError, KeyError) as e:
            state = f"Syncthing API error: {e}"
        if time.monotonic() >= deadline:
            raise EnvironmentConnectionError(
                f"Desktop not in sync with the Pi mirror after {cfg['sync_wait_timeout']}s ({state}); "
                "refusing to run on a stale desktop"
            )
        time.sleep(1)


def _rmtree(path: Path | str, ignore_errors: bool = True) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        for root, dirs, _ in os.walk(path):
            for d in dirs:
                entry = os.path.join(root, d)
                if not os.path.islink(entry):
                    with contextlib.suppress(OSError):
                        os.chmod(entry, 0o700)
    shutil.rmtree(path, ignore_errors=ignore_errors)


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        _rmtree(path, ignore_errors=False)
    elif os.path.lexists(path):
        os.unlink(path)


def _opaque(path: str) -> bool:
    for ns in ("trusted", "user"):  # user.* when the overlay was mounted unprivileged (userxattr)
        with contextlib.suppress(OSError):
            if os.getxattr(path, f"{ns}.overlay.opaque", follow_symlinks=False) == b"y":
                return True
    return False


def _isdir(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def _install(tmp: str, dst: str) -> None:
    """Put the finished *tmp* at *dst*; a dir on either side is swapped in via a temp name, then removed."""
    if not (os.path.lexists(dst) and (_isdir(tmp) or _isdir(dst))):
        os.replace(tmp, dst)
        return
    old = tmp[:-4] + "-old.tmp"
    os.rename(dst, old)
    try:
        os.rename(tmp, dst)
    except OSError:
        os.rename(old, dst)
        raise
    _remove(old)


def _commit(upper: str, lower: str, changed: list[str] | None, rel: str = "") -> None:
    """Apply an overlay upper dir onto its lower dir; append the top-most changed paths to *changed*.

    New content is built under a Syncthing temp name next to the target and then renamed over it, so a
    failure leaves every path either old or new. Dir modes are set after their children (read-only dirs)."""
    with os.scandir(upper) as entries:
        entries = list(entries)
    for entry in entries:
        src, dst, r = entry.path, os.path.join(lower, entry.name), os.path.join(rel, entry.name)
        st = entry.stat(follow_symlinks=False)
        kind, mode = stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode)
        whiteout = kind == stat.S_IFCHR and st.st_rdev == 0
        if not whiteout and kind not in (stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK):
            continue  # fifos, sockets, devices: Syncthing doesn't sync them either
        merge = kind == stat.S_IFDIR and _isdir(dst) and not _opaque(src)
        record = not merge or stat.S_IMODE(os.stat(dst).st_mode) != mode
        if record and changed is not None:
            changed.append(r)
        if whiteout:
            _remove(dst)
            continue
        # Syncthing never scans or syncs ".syncthing.*.tmp" names (its own temp files).
        tgt = dst if merge else os.path.join(lower, f".syncthing.sw-{uuid.uuid4().hex}.tmp")
        try:
            if kind == stat.S_IFDIR:
                if not merge:
                    os.mkdir(tgt, 0o700)
                elif not os.access(dst, os.W_OK | os.X_OK):
                    os.chmod(dst, 0o700)
                _commit(src, tgt, None if record else changed, r)
            elif kind == stat.S_IFLNK:
                os.symlink(os.readlink(src), tgt)
            else:
                shutil.copyfile(src, tgt)
            if kind != stat.S_IFLNK:
                os.chmod(tgt, mode)
            os.utime(tgt, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
            if not merge:
                _install(tgt, dst)
        except BaseException:
            if not merge:
                with contextlib.suppress(OSError):
                    _remove(tgt)
            raise


class _DesktopPaths:
    """Report cwds under overlay_mount (`pwd -P` behind the desktop_path symlink) as desktop_path."""

    _cfg: dict[str, Any]

    def _parse_cwd_marker(self, result: dict) -> None:
        super()._parse_cwd_marker(result)
        cwd, mnt = result.get("cwd") or "", self._cfg["overlay_mount"]
        if mnt and (cwd == mnt or cwd.startswith(mnt + "/")):
            result["cwd"] = self._cfg["desktop_path"] + cwd[len(mnt):]


class DesktopEnvironment(_DesktopPaths, SSHEnvironment):
    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int) -> None:
        self._cfg = cfg
        self._wake_lock = threading.Lock()
        self._synced = False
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
            if dead or not self._synced:
                _wait_desktop_synced(self._cfg)
                self._synced = True
        return super().execute(command, cwd=cwd, **kwargs)


class PiEnvironment(_DesktopPaths, BaseEnvironment):
    uses_host_filesystem = False
    cleanup_stops_processes = False

    def __init__(self, cfg: dict[str, Any], cwd: str, timeout: int) -> None:
        self._cfg = cfg
        self._desktop: DesktopEnvironment | None = None
        self._lock = threading.RLock()
        self._commit_lock = threading.Lock()  # concurrent commands: one commit at a time
        self._unscanned: set[str] = set()
        self._work_root = Path(tempfile.mkdtemp(prefix="sleepwalk-", dir=cfg["work_dir"]))
        desktop = cfg["desktop_path"]
        super().__init__(cwd=_resolve_cwd(cwd, desktop), timeout=timeout, persist_env=False)

        # The overlay is mounted at overlay_mount (AppArmor allows mount targets under /mnt only);
        # desktop_path is a symlink to it, so commands see the desktop's paths.
        os.makedirs(cfg["overlay_mount"], exist_ok=True)
        os.makedirs(os.path.dirname(desktop), exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.symlink(cfg["overlay_mount"], desktop)
        if not os.path.islink(desktop) or os.readlink(desktop) != cfg["overlay_mount"]:
            _rmtree(self._work_root)
            raise EnvironmentConnectionError(
                f"desktop_path {desktop} exists and is not a symlink to overlay_mount {cfg['overlay_mount']}"
            )
        bin_dir, env_sh = self._work_root / "bin", self._work_root / "env.sh"
        for d in (bin_dir, self._work_root / "tmp", self._work_root / "flag"):
            d.mkdir()
        env_sh.write_text(_BASH_ENV, encoding="utf-8")

        path_dirs = [*os.environ.get("PATH", "").split(":"), *_SYS_BIN_DIRS]
        search = ":".join(dict.fromkeys(d for d in path_dirs if d and _is_sys_path(d)))
        for name in cfg["allowlist"]:
            if "/" in name or (bin_dir / name).is_symlink():
                continue
            target = shutil.which(name, path=search)
            if target and _is_sys_path(os.path.realpath(target)):
                (bin_dir / name).symlink_to(target)

        self._unshare = [shutil.which("unshare") or "unshare", "--mount", "--propagation", "private",
                         "--pid", "--fork", "--kill-child"]
        self._overlay_opts = "redirect_dir=off,metacopy=off"  # keep every change fully inside upper
        if os.geteuid() != 0:  # unprivileged: user namespace, user.* overlay xattrs
            self._unshare.insert(1, "--map-root-user")
            self._overlay_opts += ",userxattr"
        self._env = {
            "PATH": str(bin_dir), "HOME": desktop, "TMPDIR": self.get_temp_dir(),
            "LANG": os.environ.get("LANG", "C.UTF-8"), "BASH_ENV": str(env_sh),
            "_SW_CNF": str(self._work_root / "flag" / "cnf"),
        }

    def get_temp_dir(self) -> str:
        return str(self._work_root / "tmp")

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: str | None = None):
        cmd_dir = Path(tempfile.mkdtemp(prefix="cmd-", dir=self._work_root))
        upper, work, flag_dir = cmd_dir / "u", cmd_dir / "w", cmd_dir / "f"
        for d in (upper, work, flag_dir):
            d.mkdir()
        opts = f"lowerdir={self._cfg['mirror_dir']},upperdir={upper},workdir={work},{self._overlay_opts}"
        argv = [
            *self._unshare, "--", "/bin/sh", "-c", _NS_SCRIPT, "sh", shutil.which("mount") or "/bin/mount",
            opts, self._cfg["overlay_mount"], str(flag_dir), str(self._work_root / "flag"), self._cfg["mirror_dir"],
            cmd_string,
        ]
        try:
            proc = _popen_bash(argv, stdin_data, env=self._env)
        except BaseException:
            _rmtree(cmd_dir)
            raise
        proc._sw_cmd = _CmdRun(root=cmd_dir, upper=upper, cnf=flag_dir / "cnf")
        return proc

    def _wait_for_process(self, proc, *args, **kwargs) -> dict:
        cmd: _CmdRun | None = getattr(proc, "_sw_cmd", None)
        try:
            res = super()._wait_for_process(proc, *args, **kwargs)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                if proc.poll() is None:
                    proc.wait(timeout=2)
            rc = res.get("returncode")
            if cmd is None:
                return res
            if res.get("hermes_interrupted") or res.get("hermes_timed_out"):
                res["output"] = res.get("output", "") + "\n[sleepwalk: command did not finish; its file changes were discarded]"
                return res
            if cmd.cnf.is_file() or rc == 127 or (rc == 126 and self._cwd_marker in res.get("output", "")):
                res["_sw_switch"] = True
                return res
            changed: list[str] = []
            error = scan_error = None
            with self._commit_lock:
                try:
                    _commit(str(cmd.upper), self._cfg["mirror_dir"], changed)
                except OSError as e:
                    error = e
            if changed:
                with self._lock:
                    self._unscanned.update(changed)
                try:
                    self._flush_scans()
                except (OSError, ValueError) as e:
                    scan_error = f"Syncthing scan failed ({e}); retried before the next command"
            if error is not None:
                raise EnvironmentConnectionError(
                    f"Committing Pi changes to {self._cfg['mirror_dir']} failed ({error}); the command ran, but only "
                    f"some of its changes reached the mirror (each path is old or new){'; ' + scan_error if scan_error else ''}"
                ) from error
            if scan_error:
                res["output"] = res.get("output", "") + f"\n[sleepwalk: {scan_error}]"
            return res
        finally:
            if cmd is not None:
                _rmtree(cmd.root)

    def _flush_scans(self) -> None:
        with self._lock:
            subs = sorted(self._unscanned)
            for i in range(0, len(subs), 50):
                _syncthing(self._cfg, "/rest/db/scan", "POST", timeout=600, sub=subs[i:i + 50])
            self._unscanned.difference_update(subs)

    def _mirror_stale(self) -> str:
        try:
            self._flush_scans()
            need = _syncthing(self._cfg, "/rest/db/status")["needTotalItems"]
        except (OSError, ValueError, KeyError) as e:
            return f"Syncthing API unusable: {e}"
        return f"mirror still needs {need} items" if need else ""

    def _switch(self, cwd: str) -> DesktopEnvironment:
        with self._lock:
            if self._desktop is None:
                try:
                    self._flush_scans()
                except (OSError, ValueError) as e:
                    raise EnvironmentConnectionError(f"Syncthing scan of Pi changes failed ({e}); not switching") from e
                if not _port_open(self._cfg["ssh_host"], self._cfg["ssh_port"]):
                    _wake_and_wait(self._cfg)
                self._desktop = DesktopEnvironment(self._cfg, cwd=cwd, timeout=self.timeout)
            return self._desktop

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        if self._desktop is None and not _BG_RE.search(command):
            awake = _port_open(self._cfg["ssh_host"], self._cfg["ssh_port"])  # never edit under a live desktop
            stale = "desktop is awake" if awake else self._mirror_stale()
            if stale:
                logger.info("sleepwalk: switching to desktop: %s", stale)
            else:
                prev_cwd = self.cwd
                # A command handed to the background mid-run could not be committed: keep it foreground.
                pi_kwargs = {k: v for k, v in kwargs.items() if k != "yield_handler"}
                res = super().execute(command, cwd=cwd, **pi_kwargs)
                if not res.pop("_sw_switch", False):
                    return res
                self.cwd = prev_cwd
        desktop = self._switch(self.cwd)
        res = desktop.execute(command, cwd=cwd or self.cwd, **kwargs)
        self.cwd = desktop.cwd
        return res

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
        return "Overlay on the Pi's Syncthing mirror, committed back; wakes the desktop via WoL when needed."

    @property
    def default_cwd(self) -> str | None:
        return _load_cfg(self._ctx)["desktop_path"] or None

    def is_available(self) -> bool:
        c = _load_cfg(self._ctx)
        return bool(
            shutil.which("unshare") and shutil.which("mount") and c["mirror_dir"] and os.path.isdir(c["mirror_dir"])
            and c["desktop_path"] and os.path.isabs(c["desktop_path"]) and c["ssh_host"]
            and c["overlay_mount"] and os.path.isabs(c["overlay_mount"])
            and c["syncthing_url"] and c["syncthing_folder"] and c["desktop_device_id"]
        )

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default", **kwargs: Any):
        cfg = _load_cfg(self._ctx)
        if _port_open(cfg["ssh_host"], cfg["ssh_port"]):
            return DesktopEnvironment(cfg, cwd or cfg["desktop_path"], timeout)
        return PiEnvironment(cfg, cwd, timeout)


def register(ctx: Any) -> None:
    ctx.register_terminal_environment_provider(SleepwalkProvider(ctx))
