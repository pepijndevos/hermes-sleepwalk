# hermes-sleepwalk

A small Hermes terminal backend plugin: run read-only work on an always-on Pi against a local
mirror in `bwrap`, and wake the desktop (WoL) + switch to `inhibit-exec`-wrapped SSH on the first
write, missing command, or background job.

## How it works

1. **Phase at environment creation (no persisted state):** quick TCP connect to the desktop's SSH
   port. If it answers → **Desktop phase** directly; otherwise → **Pi phase**.
2. **Pi phase (read-only cache):** `uses_host_filesystem = False`, so Hermes' file tools go through
   `execute()` too. Each command runs in `bwrap` (`--unshare-net --unshare-pid --die-with-parent
   --new-session --clearenv`) with the mirror overlaid at `desktop_path` using a fresh throwaway
   upper dir, a per-session temp dir bound at `/tmp`, `--remount-ro /` after the mounts, and `PATH`
   restricted to symlinks for the allowlist.
   - Read-only rationale: once you modify files you'll want to run them, so the Pi never keeps
     edits or replays a changeset.
   - **Switch triggers:** if the command exits 127, exits 126 (e.g. missing exec bit or wrong-arch
     binary, excluding the wrapper's own failed `cd`), trips `command_not_found_handle` or a
     missing-command `command -v`/`type`/`hash` lookup (catching masked misses like `foo || true`
     and `execute_code`'s `command -v python3`), or leaves the throwaway upper dir non-empty, its
     output and upper dir are discarded and the session switches one-way to the desktop and re-runs
     the command there. Interrupted commands (`hermes_interrupted`) do not switch.
   - **Writes outside `desktop_path`:** `/` is remounted read-only after mounting `/tmp` and
     `desktop_path`, so writes outside `desktop_path` fail loudly (`Read-only file system`) and do
     not wake the desktop (`/dev` and `/dev/shm` remain writable, and writes there are lost).
   - **`/tmp` lifetime:** `/tmp` is backed by a per-session directory under the Pi work root, so
     files written there (including Hermes spill files) survive across Pi commands in the same
     session, but do **not** survive the switch to the desktop.
   - **Background jobs:** Hermes `background=true` commands switch immediately. Inline `&` jobs
     inside a Pi command are killed when the command exits (`--unshare-pid`) and any later writes
     they would have made are lost.
   - Throwaway upper/work dirs are always deleted (non-symlink directories are chmodded before
     removal, never symlinks).
3. **Switch (under a lock, once):** run `wol_command`, wait for the desktop's SSH port, create the
   desktop environment, and swap it in.
4. **Desktop phase (SSH):** Hermes' `SSHEnvironment` with `sync_files=False`, `persistent=False`,
   `-o ServerAliveInterval=5 -o ServerAliveCountMax=2`, and every SSH command prefixed with
   `inhibit-exec --` so logind holds an `idle` block inhibitor for the entire process tree (`nohup`
   jobs included) until the last descendant exits. Before each command (under a lock), a cheap
   `true` check runs over SSH; on exit 255 or timeout, stale ControlMaster sockets are unlinked
   and, if the SSH port is closed, WoL runs and waits for it. The command itself then runs once
   and is never re-run.

## Mirror & stale-write notes

- **Keeping the mirror fresh is the owner's job** (e.g. a periodic sync on the Pi running more
  often than the desktop's idle timeout). This plugin only reads the mirror.
- **Preserve file modes when syncing:** the mirror sync should preserve permissions (e.g.
  `rsync -a`, or `rclone` with `--metadata`/`-M` on SFTP); otherwise scripts lose their execute
  bit and trigger unnecessary exit-126 switches.
- **Hermes write guards (`file_tools_read_tracking.py` / `file_tools_write_guards.py`):** on host
  files, `write_file` refuses to overwrite a file whose mtime/SHA-256 changed since `read_file`
  (`_stale_overwrite_blocker`). However, those guards `stat()` the controller host (the Pi) and
  skip recording `full_write_baselines` when `uses_host_filesystem = False` — so when `desktop_path`
  does not exist on the Pi they are a no-op (mirror-vs-desktop drift is not caught by `write_file`,
  though `patch` still fails if `old_string` no longer matches), and if the exact `desktop_path`
  *does* exist locally on the Pi, `write_file` falsely refuses overwrites of existing files.

## Setup & config

- Put `inhibit-exec` on `PATH` on the desktop (requires `uv`; depends on `jeepney`), or set
  `inhibit_exec` to its full path.
- Install `ripgrep` (`rg`) system-wide on the Pi (e.g. `apt install ripgrep`): only binaries in
  system directories are exposed in the Pi sandbox, so without a system `rg` every first search
  wakes the desktop.
- Configure via `plugins.entries.sleepwalk.settings` (see `sleepwalk/plugin.yaml`) or `SLEEPWALK_*`
  env vars (env takes precedence): `mirror_dir`, `desktop_path`, `ssh_host` (`host` or `user@host`;
  resolvable hostname/IP for TCP probes), `ssh_user`, `ssh_port` (22), `ssh_key`, `wol_command`,
  `ssh_wait_timeout` (90), `inhibit_exec` (`inhibit-exec`), `allowlist`.
- Default allowlist:
  `bash sh cat ls rg find sort awk grep tr xargs mktemp mv wc head tail sed cut base64 sha256sum stat chmod mkdir rm readlink dirname uname`.

## Hermes internals used

- Public plugin API: `agent.terminal_env_provider.TerminalEnvironmentProvider`,
  `tools.environments.base.BaseEnvironment`.
- Non-public / protected Hermes internals:
  - `ProcessRegistry.spawn_via_env` command shape (`nohup ... hermes_bg_`) to detect
    `background=true` — **most fragile** (a format change silently breaks immediate switching).
  - `SSHEnvironment._build_ssh_command` (inject `ServerAlive*` options and `inhibit-exec --`)
  - `SSHEnvironment._run_ssh` (pre-command `true` health check in `DesktopEnvironment.execute`)
  - `SSHEnvironment._control_sockets` (unlink stale ControlMaster and sibling `SendEnv` sockets
    when the health check fails)
  - `tools.environments.base_output._popen_bash` (spawn `bwrap` with Hermes' async stdin piping)
  - `BaseEnvironment._wait_for_process` (check dirty/cnf flags and clean up overlay dirs; marked
    "not overridden" in Hermes)
  - `BaseEnvironment._run_bash` (documented subclass hook)
  - `tools.environments.ssh.SSHEnvironment` (subclassed for desktop execution)
  - `tools.environments.base.EnvironmentConnectionError` (raised on WoL/SSH wake failure)
