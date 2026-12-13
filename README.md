# hermes-sleepwalk

A small Hermes terminal backend plugin: run read-only work on an always-on Pi against a local
mirror in `bwrap`, and wake the desktop (WoL) + switch to `inhibit-exec`-wrapped SSH on the first
write, missing command, or background job.

## How it works

1. **Phase at environment creation (no persisted state):** quick TCP connect to the desktop's SSH
   port. If it answers → **Desktop phase** directly; otherwise → **Pi phase**.
2. **Pi phase (read-only cache):** `uses_host_filesystem = False`, so Hermes' file tools go through
   `execute()` too. Each command runs in `bwrap` (`--unshare-net --unshare-pid --die-with-parent
   --clearenv`) with the mirror overlaid at `desktop_path` using a fresh throwaway upper dir,
   Hermes' temp dir writable, and `PATH` restricted to symlinks for the allowlist.
   - Read-only rationale: once you modify files you'll want to run them, so the Pi never keeps
     edits or replays a changeset.
   - If the command exits 127, triggers `command_not_found_handle` (catching masked misses like
     `foo || true`), or leaves the throwaway upper dir non-empty, its output and upper dir are
     discarded and the session switches one-way to the desktop and re-runs the command there.
   - Hermes `background=true` commands switch immediately. Inline `&` jobs inside a Pi command end
     when the command exits (`--unshare-pid`).
   - Throwaway upper/work dirs are always deleted.
3. **Switch (under a lock, once):** run `wol_command`, wait for the desktop's SSH port, create the
   desktop environment, and swap it in.
4. **Desktop phase (SSH):** Hermes' `SSHEnvironment` with `sync_files=False` and `persistent=False`,
   every command prefixed with `inhibit-exec --` so logind holds an `idle` block inhibitor for the
   entire process tree (`nohup` jobs included) until the last descendant exits. If SSH exits 255
   (desktop went back to sleep), WoL, wait for the port, and retry once.

## Mirror & stale-write notes

- **Keeping the mirror fresh is the owner's job** (e.g. a periodic `rclone` pull on the Pi running
  more often than the desktop's idle timeout). This plugin only reads the mirror.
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
- Configure via `plugins.entries.sleepwalk.settings` (see `sleepwalk/plugin.yaml`) or `SLEEPWALK_*`
  env vars (env takes precedence): `mirror_dir`, `desktop_path`, `ssh_host` (`host` or `user@host`;
  resolvable hostname/IP for TCP probes), `ssh_user`, `ssh_port` (22), `ssh_key`, `wol_command`,
  `ssh_wait_timeout` (90), `inhibit_exec` (`inhibit-exec`), `allowlist`.
- Default allowlist:
  `bash sh cat ls rg find sort awk grep tr xargs mktemp mv wc head tail sed cut base64 sha256sum stat chmod mkdir rm readlink dirname`.

## Hermes internals used

- Public plugin API: `agent.terminal_env_provider.TerminalEnvironmentProvider`,
  `tools.environments.base.BaseEnvironment`.
- Non-public / protected Hermes internals:
  - `tools.environments.ssh.SSHEnvironment` (subclassed for desktop execution)
  - `tools.environments.base.EnvironmentConnectionError` (raised on WoL/SSH wake failure)
  - `BaseEnvironment._run_bash`, `BaseEnvironment._wait_for_process` (subclass hooks)
  - `SSHEnvironment._build_ssh_command`, `SSHEnvironment._run_bash` (inject `inhibit-exec --`)
  - `ProcessRegistry.spawn_via_env` command shape (`nohup ... hermes_bg_`) to detect `background=true`
