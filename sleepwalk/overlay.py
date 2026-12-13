"""Bubblewrap overlay runner for the Pi phase of hermes-sleepwalk.

Runs each command inside an unprivileged bwrap sandbox:
- mirror dir mounted as lower layer at ``desktop_path``
- persistent per-session upper layer stacked above mirror
- disposable per-command upper layer on top
- PATH restricted to symlinks for an allowlist of commands
- network disabled (--unshare-net)
- Hermes' temp dir bind-mounted writable for session artifacts

On exit 127 or a missing-command flag written by ``command_not_found_handle``,
the command layer is discarded and the caller is told the command needs the
desktop. Otherwise the command layer is merged into the session layer.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

# Measured against Hermes' file tools + session bootstrap.
# Includes rm, readlink, dirname beyond the initial strace list so atomic
# symlink writes, fetch_realpath, and basic sandbox file removal work.
DEFAULT_ALLOWLIST: tuple[str, ...] = (
    "bash", "sh", "cat", "ls", "rg", "find", "sort", "awk", "grep", "tr",
    "xargs", "mktemp", "mv", "wc", "head", "tail", "sed", "cut", "base64",
    "sha256sum", "stat", "chmod", "mkdir", "rm", "readlink", "dirname",
)

OPAQUE_XATTR = "user.overlay.opaque"
ORIGIN_XATTR = "user.overlay.origin"
MISSING_FLAG_ENV = "_SLEEPWALK_MISSING_FLAG"

_SYSTEM_RO_DIRS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib64", "/opt")

_BASH_ENV_SCRIPT = f"""\
command_not_found_handle() {{
    if [ -n "${{{MISSING_FLAG_ENV}:-}}" ]; then
        printf '%s\\n' "$1" >> "${{{MISSING_FLAG_ENV}}}" 2>/dev/null || true
    fi
    printf 'bash: %s: command not found\\n' "$1" >&2
    return 127
}}
"""


def is_whiteout(path: str | os.PathLike[str]) -> bool:
    """True for an overlayfs whiteout (character device 0,0)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0


def is_opaque_dir(path: str | os.PathLike[str]) -> bool:
    """True when *path* carries the unprivileged overlayfs ``user.overlay.opaque=y`` xattr."""
    try:
        return os.getxattr(path, OPAQUE_XATTR, follow_symlinks=False) == b"y"
    except OSError:
        return False


def set_opaque_dir(path: str | os.PathLike[str]) -> None:
    os.setxattr(path, OPAQUE_XATTR, b"y", follow_symlinks=False)


def clear_xattr(path: str | os.PathLike[str], name: str) -> None:
    try:
        os.removexattr(path, name, follow_symlinks=False)
    except OSError:
        pass


def rmtree_force(path: str | os.PathLike[str]) -> None:
    """Remove a file, symlink, whiteout, or directory tree (handling 0000 overlay workdirs)."""
    p = str(path)
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(p)
        return

    def _make_writable(dir_path: str) -> None:
        try:
            mode = stat.S_IMODE(os.lstat(dir_path).st_mode)
            if (mode & 0o700) != 0o700:
                os.chmod(dir_path, mode | 0o700)
        except OSError:
            pass

    _make_writable(p)
    for root, dirs, _files in os.walk(p, topdown=True):
        for d in dirs:
            _make_writable(os.path.join(root, d))
    shutil.rmtree(p)


def _clean_moved_tree(dir_path: str, *, under_opaque: bool, lower_dir: str | None = None) -> None:
    """Strip stale ``user.overlay.origin`` xattrs and drop redundant whiteouts under opaque dirs."""
    clear_xattr(dir_path, ORIGIN_XATTR)
    st = os.lstat(dir_path)
    orig_mode = stat.S_IMODE(st.st_mode)
    if (orig_mode & 0o700) != 0o700:
        os.chmod(dir_path, orig_mode | 0o700)
    try:
        for name in os.listdir(dir_path):
            child = os.path.join(dir_path, name)
            cst = os.lstat(child)
            if is_whiteout(child):
                lo_child = os.path.join(lower_dir, name) if (lower_dir and not under_opaque) else None
                if under_opaque or (lo_child is not None and not os.path.lexists(lo_child)):
                    os.unlink(child)
            elif stat.S_ISDIR(cst.st_mode):
                child_opaque = under_opaque or is_opaque_dir(child)
                lo_child = os.path.join(lower_dir, name) if lower_dir else None
                if child_opaque and lo_child is not None and not (
                    os.path.lexists(lo_child) and not os.path.islink(lo_child) and os.path.isdir(lo_child)
                ):
                    clear_xattr(child, OPAQUE_XATTR)
                _clean_moved_tree(child, under_opaque=child_opaque, lower_dir=lo_child)
            elif not stat.S_ISLNK(cst.st_mode):
                clear_xattr(child, ORIGIN_XATTR)
    finally:
        if (orig_mode & 0o700) != 0o700:
            os.chmod(dir_path, orig_mode)


def merge_upper(src_upper: str | os.PathLike[str], dst_upper: str | os.PathLike[str],
                lower_dir: str | os.PathLike[str]) -> None:
    """Merge per-command *src_upper* into per-session *dst_upper* above *lower_dir*.

    Uses ``os.rename`` (same filesystem) so char(0,0) whiteouts move without
    needing CAP_MKNOD. Preserves opaque directories and promotes a directory
    replacing a whiteout/non-dir to opaque when a lower directory exists.
    """
    _merge_dir(str(src_upper), str(dst_upper), str(lower_dir), under_opaque=False)


def _merge_dir(src_dir: str, dst_dir: str, lower_dir: str, *, under_opaque: bool) -> None:
    src_st = os.lstat(src_dir)
    dst_st = os.lstat(dst_dir)
    src_mode = stat.S_IMODE(src_st.st_mode)
    dst_mode = stat.S_IMODE(dst_st.st_mode)
    if (src_mode & 0o700) != 0o700:
        os.chmod(src_dir, src_mode | 0o700)
    if (dst_mode & 0o700) != 0o700:
        os.chmod(dst_dir, dst_mode | 0o700)

    try:
        for name in os.listdir(src_dir):
            s = os.path.join(src_dir, name)
            d = os.path.join(dst_dir, name)
            lo = os.path.join(lower_dir, name)
            s_st = os.lstat(s)
            d_exists = os.path.lexists(d)
            d_st = os.lstat(d) if d_exists else None
            lo_exists = (not under_opaque) and os.path.lexists(lo)
            lo_is_dir = lo_exists and not os.path.islink(lo) and os.path.isdir(lo)

            if is_whiteout(s):
                if d_exists:
                    rmtree_force(d)
                if lo_exists:
                    os.rename(s, d)
                else:
                    os.unlink(s)
            elif stat.S_ISDIR(s_st.st_mode):
                s_opaque = is_opaque_dir(s)
                if s_opaque:
                    if d_exists:
                        rmtree_force(d)
                    os.rename(s, d)
                    if not lo_is_dir:
                        clear_xattr(d, OPAQUE_XATTR)
                    _clean_moved_tree(d, under_opaque=True)
                elif d_exists and stat.S_ISDIR(d_st.st_mode):
                    child_opaque = under_opaque or is_opaque_dir(d)
                    _merge_dir(s, d, lo, under_opaque=child_opaque)
                    os.chmod(d, stat.S_IMODE(s_st.st_mode))
                elif d_exists:
                    # Replacing a whiteout or non-dir in session upper with a dir:
                    # overlayfs did not mark s opaque because d hid lower, so we must
                    # mark d opaque if lower has a directory here.
                    rmtree_force(d)
                    os.rename(s, d)
                    if lo_is_dir:
                        set_opaque_dir(d)
                    _clean_moved_tree(d, under_opaque=under_opaque or is_opaque_dir(d))
                else:
                    os.rename(s, d)
                    _clean_moved_tree(d, under_opaque=under_opaque, lower_dir=lo)
            else:
                if d_exists:
                    rmtree_force(d)
                os.rename(s, d)
                if not stat.S_ISLNK(s_st.st_mode):
                    clear_xattr(d, ORIGIN_XATTR)
    finally:
        clear_xattr(dst_dir, ORIGIN_XATTR)
        # Keep root session_upper mode untouched; update subdir modes from command upper.


@dataclass
class OverlayCommand:
    """Prepared per-command overlay workspace and bwrap invocation."""
    cmd_dir: Path
    upper_dir: Path
    work_dir: Path
    flag_dir: Path
    flag_file: Path
    argv: list[str]
    env: dict[str, str]

    def missing_commands(self) -> list[str]:
        if not self.flag_file.is_file():
            return []
        try:
            return [line.strip() for line in self.flag_file.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        except OSError:
            return []


@dataclass
class OverlayResult:
    output: str
    returncode: int
    needs_desktop: bool
    missing_commands: list[str] = field(default_factory=list)


def _is_under_prefixes(path: str, prefixes: Sequence[str]) -> bool:
    norm = os.path.normpath(path)
    for prefix in prefixes:
        p = os.path.normpath(prefix)
        if norm == p or norm.startswith(p + "/"):
            return True
    return False


class OverlaySession:
    """Manages one Pi-phase session: allowlist PATH, session upper layer, and bwrap runs."""

    def __init__(
        self,
        mirror_dir: str | os.PathLike[str],
        desktop_path: str | os.PathLike[str],
        *,
        work_root: str | os.PathLike[str] | None = None,
        allowlist: Iterable[str] = DEFAULT_ALLOWLIST,
        temp_dir: str | os.PathLike[str] | None = None,
        bwrap_bin: str | None = None,
    ) -> None:
        self.mirror_dir = Path(mirror_dir).resolve()
        if not self.mirror_dir.is_dir():
            raise FileNotFoundError(f"mirror_dir does not exist: {self.mirror_dir}")
        self.desktop_path = os.path.normpath(str(desktop_path))
        if not os.path.isabs(self.desktop_path):
            raise ValueError(f"desktop_path must be absolute: {desktop_path!r}")
        self.temp_dir = os.path.normpath(str(temp_dir)) if temp_dir else None
        self.bwrap_bin = bwrap_bin or shutil.which("bwrap")
        if not self.bwrap_bin:
            raise RuntimeError("bwrap is not installed or not on PATH")

        self._owns_work_root = work_root is None
        if work_root is None:
            self.work_root = Path(tempfile.mkdtemp(prefix="sleepwalk-session-"))
        else:
            self.work_root = Path(work_root)
            self.work_root.mkdir(parents=True, exist_ok=True)

        self.session_upper = self.work_root / "session_upper"
        self.runtime_dir = self.work_root / "runtime"
        self.allowlist_bin = self.runtime_dir / "bin"
        self.bash_env_file = self.runtime_dir / "bash_env.sh"
        self.commands_root = self.work_root / "cmds"
        for d in (self.session_upper, self.allowlist_bin, self.commands_root):
            d.mkdir(parents=True, exist_ok=True)

        self.bash_env_file.write_text(_BASH_ENV_SCRIPT, encoding="utf-8")
        self._extra_ro_binds: list[str] = []
        self.resolved_allowlist: dict[str, str] = {}
        self._populate_allowlist(allowlist)

    def _populate_allowlist(self, allowlist: Iterable[str]) -> None:
        search_path = os.environ.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        extra_binds: set[str] = set()
        for name in allowlist:
            name = name.strip()
            if not name or "/" in name:
                continue
            target = shutil.which(name, path=search_path)
            if not target:
                continue
            link = self.allowlist_bin / name
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(target)
            self.resolved_allowlist[name] = target
            for candidate in (target, os.path.realpath(target)):
                if not _is_under_prefixes(candidate, _SYSTEM_RO_DIRS):
                    extra_binds.add(candidate)
        self._extra_ro_binds = sorted(extra_binds)

    def _sandbox_bash(self) -> str:
        if "bash" in self.resolved_allowlist:
            return str(self.allowlist_bin / "bash")
        found = shutil.which("bash")
        if not found:
            raise RuntimeError("bash not found on PATH")
        return found

    def prepare_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        base_env: dict[str, str] | None = None,
    ) -> OverlayCommand:
        cmd_id = uuid.uuid4().hex[:12]
        cmd_dir = self.commands_root / cmd_id
        upper_dir = cmd_dir / "upper"
        work_dir = cmd_dir / "work"
        flag_dir = cmd_dir / "flag"
        for d in (upper_dir, work_dir, flag_dir):
            d.mkdir(parents=True, exist_ok=True)
        flag_file = flag_dir / "missing"

        argv: list[str] = [self.bwrap_bin, "--die-with-parent", "--unshare-net"]
        for entry in _SYSTEM_RO_DIRS:
            if os.path.islink(entry):
                argv.extend(["--symlink", os.readlink(entry), entry])
            elif os.path.isdir(entry):
                argv.extend(["--ro-bind", entry, entry])

        argv.extend(["--dev", "/dev", "--proc", "/proc"])
        if self.temp_dir != "/tmp":
            argv.extend(["--tmpfs", "/tmp"])

        # Bind runtime dir (allowlist symlinks + BASH_ENV) read-only, flag dir writable.
        argv.extend(["--ro-bind", str(self.runtime_dir), str(self.runtime_dir)])
        for extra in self._extra_ro_binds:
            argv.extend(["--ro-bind", extra, extra])
        argv.extend(["--bind", str(flag_dir), str(flag_dir)])

        if self.temp_dir:
            os.makedirs(self.temp_dir, exist_ok=True)
            argv.extend(["--bind", self.temp_dir, self.temp_dir])

        # bwrap stacks --overlay-src bottom-to-top: mirror first, session_upper on top,
        # then the per-command upper/work layer above both.
        argv.extend([
            "--overlay-src", str(self.mirror_dir),
            "--overlay-src", str(self.session_upper),
            "--overlay", str(upper_dir), str(work_dir), self.desktop_path,
        ])

        start_cwd = cwd or self.desktop_path
        argv.extend(["--chdir", start_cwd])

        allowlist_path = str(self.allowlist_bin)
        argv.extend([
            "--setenv", "PATH", allowlist_path,
            "--setenv", "BASH_ENV", str(self.bash_env_file),
            "--setenv", MISSING_FLAG_ENV, str(flag_file),
            "--",
            self._sandbox_bash(), "--noprofile", "--norc", "-c", command,
        ])

        env = dict(os.environ if base_env is None else base_env)
        env["PATH"] = allowlist_path
        env["BASH_ENV"] = str(self.bash_env_file)
        env[MISSING_FLAG_ENV] = str(flag_file)

        return OverlayCommand(
            cmd_dir=cmd_dir,
            upper_dir=upper_dir,
            work_dir=work_dir,
            flag_dir=flag_dir,
            flag_file=flag_file,
            argv=argv,
            env=env,
        )

    def finish_command(self, cmd: OverlayCommand, returncode: int) -> tuple[bool, list[str]]:
        """Commit or discard the per-command layer based on exit code and missing-command flag.

        Returns ``(needs_desktop, missing_commands)``.
        """
        missing = cmd.missing_commands()
        needs_desktop = returncode == 127 or bool(missing)
        try:
            if not needs_desktop:
                merge_upper(cmd.upper_dir, self.session_upper, self.mirror_dir)
        finally:
            rmtree_force(cmd.cmd_dir)
        return needs_desktop, missing

    def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int = 60,
        stdin_data: str | None = None,
        base_env: dict[str, str] | None = None,
    ) -> OverlayResult:
        prepared = self.prepare_command(command, cwd=cwd, base_env=base_env)
        try:
            proc = subprocess.run(
                prepared.argv,
                input=stdin_data,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=prepared.env,
                timeout=timeout,
                check=False,
            )
            needs_desktop, missing = self.finish_command(prepared, proc.returncode)
            return OverlayResult(
                output=proc.stdout,
                returncode=proc.returncode,
                needs_desktop=needs_desktop,
                missing_commands=missing,
            )
        except BaseException:
            rmtree_force(prepared.cmd_dir)
            raise

    def cleanup(self) -> None:
        if self._owns_work_root:
            rmtree_force(self.work_root)
        else:
            for sub in (self.commands_root, self.runtime_dir, self.session_upper):
                rmtree_force(sub)
