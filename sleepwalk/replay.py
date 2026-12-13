"""Replay an overlay session upper layer onto a target root with base-conflict checking.

Compares the mirror's version (base) of every affected path against the target's
current version before applying anything. If any path differs, nothing is applied
and all conflicts are reported.

Transport seam: ``transport`` is a command prefix (e.g. ``()`` locally or
``("ssh", "desk", "--")`` over SSH). Both the base-inspection pass and the apply
pass run ``[*transport, "python3", "-"]`` with a self-contained script on stdin,
avoiding shell-quoting differences between local and SSH transports.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .overlay import is_opaque_dir, is_whiteout


@dataclass(frozen=True)
class ReplayConflict:
    path: str
    reason: str
    mirror_state: str
    target_state: str

    def __str__(self) -> str:
        return f"{self.path}: {self.reason} (mirror={self.mirror_state}, target={self.target_state})"


@dataclass
class ReplayResult:
    ok: bool
    copied: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    dirs_created: list[str] = field(default_factory=list)
    conflicts: list[ReplayConflict] = field(default_factory=list)

    def format_conflicts(self) -> str:
        if not self.conflicts:
            return ""
        lines = [f"Replay aborted due to {len(self.conflicts)} conflict(s):"]
        for c in self.conflicts:
            lines.append(f"  - {c}")
        return "\n".join(lines)


class ReplayTransportError(RuntimeError):
    """Raised when the target transport command fails."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _local_fingerprint(path: Path) -> dict[str, Any]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"kind": "absent"}
    if stat.S_ISLNK(st.st_mode):
        return {"kind": "symlink", "target": os.readlink(path)}
    if stat.S_ISDIR(st.st_mode):
        return {"kind": "dir"}
    if stat.S_ISREG(st.st_mode):
        return {"kind": "file", "sha256": _sha256_file(path)}
    return {"kind": f"other:{oct(stat.S_IFMT(st.st_mode))}"}


def _describe_fp(fp: dict[str, Any]) -> str:
    kind = fp.get("kind", "unknown")
    if kind == "file":
        return f"file:{fp['sha256'][:12]}"
    if kind == "symlink":
        return f"symlink->{fp['target']}"
    return kind


def _local_subtree_fingerprints(root: Path, rel_dir: str) -> dict[str, dict[str, Any]]:
    """Fingerprint *rel_dir* and every descendant under *root*."""
    base = root / rel_dir
    out: dict[str, dict[str, Any]] = {rel_dir: _local_fingerprint(base)}
    if out[rel_dir]["kind"] != "dir":
        return out
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            out[rel] = _local_fingerprint(full)
    return out


def _plan_changes(mirror_dir: Path, session_upper: Path) -> dict[str, Any]:
    """Walk *session_upper* and build the check list and apply operations."""
    # Paths whose single-entry fingerprint must match mirror vs target:
    check_paths: set[str] = set()
    # Directories whose entire subtree on target must match mirror (deletions / opaque replacements / dir->file):
    check_subtrees: set[str] = set()
    # Ancestor directories that must be dirs (or absent) on target so writes can land:
    must_be_dir_or_absent: set[str] = set()

    # Ordered operations for apply:
    # - {"op": "delete", "path": rel}
    # - {"op": "mkdir", "path": rel, "mode": int}
    # - {"op": "file", "path": rel, "mode": int, "b64": str}
    # - {"op": "symlink", "path": rel, "target": str}
    ops: list[dict[str, Any]] = []

    def _emit_new_tree(u_dir: Path, rel_dir: str) -> None:
        st = os.lstat(u_dir)
        ops.append({"op": "mkdir", "path": rel_dir, "mode": stat.S_IMODE(st.st_mode)})
        for name in sorted(os.listdir(u_dir)):
            child_u = u_dir / name
            child_rel = f"{rel_dir}/{name}"
            if is_whiteout(child_u):
                continue
            cst = os.lstat(child_u)
            if stat.S_ISDIR(cst.st_mode):
                _emit_new_tree(child_u, child_rel)
            elif stat.S_ISLNK(cst.st_mode):
                ops.append({"op": "symlink", "path": child_rel, "target": os.readlink(child_u)})
            elif stat.S_ISREG(cst.st_mode):
                data = child_u.read_bytes()
                ops.append({
                    "op": "file",
                    "path": child_rel,
                    "mode": stat.S_IMODE(cst.st_mode),
                    "b64": base64.b64encode(data).decode("ascii"),
                })

    def _walk(u_dir: Path, rel_prefix: str) -> None:
        for name in sorted(os.listdir(u_dir)):
            u = u_dir / name
            rel = name if not rel_prefix else f"{rel_prefix}/{name}"
            m = mirror_dir / rel
            m_fp = _local_fingerprint(m)

            if is_whiteout(u):
                if m_fp["kind"] == "dir":
                    check_subtrees.add(rel)
                else:
                    check_paths.add(rel)
                ops.append({"op": "delete", "path": rel})
                continue

            u_st = os.lstat(u)
            if stat.S_ISDIR(u_st.st_mode):
                if is_opaque_dir(u):
                    if m_fp["kind"] == "dir":
                        check_subtrees.add(rel)
                    else:
                        check_paths.add(rel)
                    ops.append({"op": "delete", "path": rel})
                    _emit_new_tree(u, rel)
                elif m_fp["kind"] == "dir":
                    must_be_dir_or_absent.add(rel)
                    ops.append({"op": "mkdir", "path": rel, "mode": stat.S_IMODE(u_st.st_mode)})
                    _walk(u, rel)
                elif m_fp["kind"] == "absent":
                    must_be_dir_or_absent.add(rel)
                    _emit_new_tree(u, rel)
                else:
                    # Mirror had a file/symlink; session replaced it with a directory.
                    check_paths.add(rel)
                    ops.append({"op": "delete", "path": rel})
                    _emit_new_tree(u, rel)
            elif stat.S_ISLNK(u_st.st_mode):
                if m_fp["kind"] == "dir":
                    check_subtrees.add(rel)
                    ops.append({"op": "delete", "path": rel})
                else:
                    check_paths.add(rel)
                ops.append({"op": "symlink", "path": rel, "target": os.readlink(u)})
            elif stat.S_ISREG(u_st.st_mode):
                if m_fp["kind"] == "dir":
                    check_subtrees.add(rel)
                    ops.append({"op": "delete", "path": rel})
                else:
                    check_paths.add(rel)
                data = u.read_bytes()
                ops.append({
                    "op": "file",
                    "path": rel,
                    "mode": stat.S_IMODE(u_st.st_mode),
                    "b64": base64.b64encode(data).decode("ascii"),
                })

    if session_upper.is_dir():
        _walk(session_upper, "")

    return {
        "check_paths": sorted(check_paths),
        "check_subtrees": sorted(check_subtrees),
        "must_be_dir_or_absent": sorted(must_be_dir_or_absent),
        "ops": ops,
    }


def _run_remote_python(
    transport: Sequence[str],
    script: str,
    *,
    timeout: int = 120,
) -> str:
    argv = [*transport, "python3", "-"]
    res = subprocess.run(
        argv,
        input=script,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        raise ReplayTransportError(f"replay transport command failed ({argv!r}): {detail}")
    return res.stdout


_INSPECT_TEMPLATE = """\
import hashlib, json, os, stat
from pathlib import Path

PAYLOAD = json.loads({payload_json!r})
root = Path(PAYLOAD["target_root"])

def fp(p):
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return {{"kind": "absent"}}
    if stat.S_ISLNK(st.st_mode):
        return {{"kind": "symlink", "target": os.readlink(p)}}
    if stat.S_ISDIR(st.st_mode):
        return {{"kind": "dir"}}
    if stat.S_ISREG(st.st_mode):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return {{"kind": "file", "sha256": h.hexdigest()}}
    return {{"kind": f"other:{{oct(stat.S_IFMT(st.st_mode))}}"}}

paths_out = {{}}
for rel in PAYLOAD["paths"]:
    paths_out[rel] = fp(root / rel)

subtrees_out = {{}}
for rel in PAYLOAD["subtrees"]:
    base = root / rel
    entries = {{rel: fp(base)}}
    if entries[rel]["kind"] == "dir":
        for dp, dns, fns in os.walk(base, followlinks=False):
            dns.sort()
            fns.sort()
            for n in dns + fns:
                full = Path(dp) / n
                entries[full.relative_to(root).as_posix()] = fp(full)
    subtrees_out[rel] = entries

print(json.dumps({{"paths": paths_out, "subtrees": subtrees_out}}))
"""

_APPLY_TEMPLATE = """\
import base64, json, os, shutil, stat
from pathlib import Path

PAYLOAD = json.loads({payload_json!r})
root = Path(PAYLOAD["target_root"])
root.mkdir(parents=True, exist_ok=True)

def rm_any(p):
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        for dp, dns, _ in os.walk(p):
            for d in dns:
                try:
                    os.chmod(os.path.join(dp, d), 0o700)
                except OSError:
                    pass
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
        shutil.rmtree(p)
    else:
        os.unlink(p)

for op in PAYLOAD["ops"]:
    kind = op["op"]
    target = root / op["path"]
    if kind == "delete":
        rm_any(target)
    elif kind == "mkdir":
        target.mkdir(parents=True, exist_ok=True)
        os.chmod(target, op["mode"])
    elif kind == "symlink":
        target.parent.mkdir(parents=True, exist_ok=True)
        rm_any(target)
        os.symlink(op["target"], target)
    elif kind == "file":
        target.parent.mkdir(parents=True, exist_ok=True)
        rm_any(target)
        data = base64.b64decode(op["b64"])
        tmp = target.parent / f".sleepwalk-tmp-{{os.getpid()}}-{{target.name}}"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, op["mode"])
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
"""


def replay_session(
    mirror_dir: str | os.PathLike[str],
    session_upper: str | os.PathLike[str],
    target_root: str | os.PathLike[str],
    *,
    transport: Sequence[str] = (),
    timeout: int = 120,
) -> ReplayResult:
    """Apply *session_upper* onto *target_root* if every affected path matches *mirror_dir*.

    If any conflict is detected, reports all conflicts and applies nothing.
    """
    mirror = Path(mirror_dir).resolve()
    upper = Path(session_upper).resolve()
    target_str = str(target_root)

    plan = _plan_changes(mirror, upper)
    ops = plan["ops"]
    if not ops:
        return ReplayResult(ok=True)

    inspect_paths = sorted(set(plan["check_paths"]) | set(plan["must_be_dir_or_absent"]))
    inspect_payload = json.dumps({
        "target_root": target_str,
        "paths": inspect_paths,
        "subtrees": plan["check_subtrees"],
    })
    raw_info = _run_remote_python(
        transport,
        _INSPECT_TEMPLATE.format(payload_json=inspect_payload),
        timeout=timeout,
    )
    remote = json.loads(raw_info)
    remote_paths: dict[str, dict[str, Any]] = remote["paths"]
    remote_subtrees: dict[str, dict[str, dict[str, Any]]] = remote["subtrees"]

    conflicts: list[ReplayConflict] = []
    seen_conflict_paths: set[str] = set()

    def _add_conflict(rel: str, reason: str, m_fp: dict[str, Any], t_fp: dict[str, Any]) -> None:
        if rel in seen_conflict_paths:
            return
        seen_conflict_paths.add(rel)
        conflicts.append(ReplayConflict(
            path=rel,
            reason=reason,
            mirror_state=_describe_fp(m_fp),
            target_state=_describe_fp(t_fp),
        ))

    for rel in plan["check_paths"]:
        m_fp = _local_fingerprint(mirror / rel)
        t_fp = remote_paths.get(rel, {"kind": "absent"})
        if m_fp != t_fp:
            _add_conflict(rel, "target differs from mirror base", m_fp, t_fp)

    for rel in plan["must_be_dir_or_absent"]:
        m_fp = _local_fingerprint(mirror / rel)
        t_fp = remote_paths.get(rel, {"kind": "absent"})
        if m_fp["kind"] == "dir" and t_fp["kind"] != "dir":
            _add_conflict(rel, "expected directory on target", m_fp, t_fp)
        elif m_fp["kind"] == "absent" and t_fp["kind"] not in ("absent", "dir"):
            _add_conflict(rel, "non-directory exists at new directory path on target", m_fp, t_fp)

    for rel in plan["check_subtrees"]:
        m_tree = _local_subtree_fingerprints(mirror, rel)
        t_tree = remote_subtrees.get(rel, {rel: {"kind": "absent"}})
        all_keys = sorted(set(m_tree) | set(t_tree))
        for k in all_keys:
            m_fp = m_tree.get(k, {"kind": "absent"})
            t_fp = t_tree.get(k, {"kind": "absent"})
            if m_fp != t_fp:
                _add_conflict(k, "target subtree differs from mirror base", m_fp, t_fp)

    if conflicts:
        conflicts.sort(key=lambda c: c.path)
        return ReplayResult(ok=False, conflicts=conflicts)

    apply_payload = json.dumps({"target_root": target_str, "ops": ops})
    _run_remote_python(
        transport,
        _APPLY_TEMPLATE.format(payload_json=apply_payload),
        timeout=timeout,
    )

    copied = [op["path"] for op in ops if op["op"] in ("file", "symlink")]
    deleted = [op["path"] for op in ops if op["op"] == "delete"]
    dirs_created = [op["path"] for op in ops if op["op"] == "mkdir"]
    return ReplayResult(ok=True, copied=copied, deleted=deleted, dirs_created=dirs_created)
