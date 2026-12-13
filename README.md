# hermes-sleepwalk

A Hermes terminal backend that lets an always-on Pi work while the desktop sleeps,
and wakes the desktop only when a command actually needs it.

- Hermes runs on the Pi (gateway, Telegram, memory).
- A session starts on the Pi against a mirror of the desktop's files.
- Reading and editing happen there, in a sandbox that never touches the mirror.
- The first command the Pi can't run wakes the desktop (WoL), replays the session's
  edits onto it, and moves the session there over SSH. One way: it never comes back.

## Why it works

- **An asleep desktop doesn't change.** Sync the mirror right before suspend and it is exact.
- **The Pi only writes into an overlay.** The overlay's upper dir is the complete changeset,
  and the lower dir (the mirror) is the base to check conflicts against. No two-way sync.
- **The allowlist decides where a command runs**: anything not on the Pi's minimal PATH
  is "command not found" (exit 127) and goes to the desktop.

## Phases

### Pi phase (desktop asleep)

- Backend runs commands with `bwrap`:
  - the mirror (`lower`) overlaid at the desktop's own path, so paths match on both sides;
  - a per-session upper dir, plus a per-command layer on top;
  - `PATH` = a dir of symlinks to the allowlisted tools only;
  - no network (`--unshare-net`).
- `uses_host_filesystem = False`, so Hermes' file tools also go through `execute()`
  and their writes land in the overlay.
- Per command:
  - background commands (`terminal(background=true)` or trailing `&`) trigger the transition
    immediately without running in the sandbox;
  - "needs desktop" = exit 127 **or** a flag file written by a sandbox `command_not_found_handle`
    (loaded via `BASH_ENV`, catching masked failures like `cargo build || true` or `foo | cat`);
  - otherwise → merge the command layer into the session layer, return the output;
  - needs desktop → discard the command layer (no half-run writes, so nothing runs twice)
    and transition.
- **Overlay layer merging (unprivileged)**: `bwrap` stacks `--overlay-src` bottom-to-top
  (`mirror`, then `session_upper`, then per-command upper/work) with `userxattr`.
  Deletions produce `char(0,0)` whiteouts and replaced directories carry `user.overlay.opaque=y`.
  Because the per-command and per-session upper dirs live on the same filesystem, merging via
  `os.rename()` moves `char(0,0)` whiteouts directly without needing `CAP_MKNOD` (Linux ≥ 5.8
  also permits unprivileged `mknod` for `0,0`). When a command recreates a directory over an
  earlier whiteout/non-dir, overlayfs does not set `user.overlay.opaque=y` on the command layer,
  so the merger sets it whenever the mirror has a directory there to keep lower entries hidden.

Allowlist (measured on Hermes' file tools + session bootstrap):
`bash sh cat ls rg find sort awk grep tr xargs mktemp mv wc head tail sed cut base64 sha256sum stat chmod mkdir rm readlink dirname`.
(`rm`, `readlink`, and `dirname` were added for atomic symlink writes, `fetch_realpath`, and basic file removal.)

### Transition

1. Send WoL (`wol_command`), wait until SSH answers (`ssh_wait_timeout`).
2. Replay the session layer onto the desktop (over a transport command prefix such as `ssh desk --`, using `python3` on the target):
   - for each changed file, symlink, or replaced/deleted directory subtree: compare the mirror's
     version (base) with the desktop's current one;
     equal or absent on both → apply; any mismatch → **conflict**, abort, apply nothing, and
     report all conflicts to the agent;
   - overlay whiteouts and opaque directory replacements → deletes, with the same base check.
3. Switch the session to SSH for good, then run the command that triggered the wake.

### Desktop phase (SSH)

- Every command is prefixed with `inhibit-exec`, which takes a logind `idle` block inhibitor and
  passes its fd to the whole process tree. The desktop can't idle-suspend while anything the
  agent started is alive, `nohup` background jobs included; it releases when the last one exits.
- `terminal.persistent_shell: false`: only the cwd carries over (Hermes puts it in each
  command), so there is no shell state to hand over at the transition.

## Layout & setup

- `inhibit-exec` — standalone `uv run --script` (deps: `jeepney`). Put on `PATH` on the desktop
  (e.g. `/usr/local/bin/inhibit-exec`, since non-login SSH shells often omit `~/.local/bin`), or
  point `inhibit_exec` at its full path.
- `sleepwalk/` — Hermes terminal backend plugin (`kind: backend`, requires Hermes `>=0.23` for
  `uses_host_filesystem = False` and `plugins.isolation: in_process`).
  Configure via `plugins.entries.sleepwalk.settings` (see `sleepwalk/plugin.yaml`) or `SLEEPWALK_*`
  env vars: `mirror_dir`, `desktop_path`, `ssh_host`, `ssh_user`, `ssh_port`, `ssh_key`,
  `wol_command`, `ssh_wait_timeout`, `inhibit_exec`, `allowlist`.

## Desktop side

- `inhibit-exec` (this repo) on `PATH` (or full path via `inhibit_exec` setting).
- `python3` on `PATH` (used by the replay transport).
- A systemd hook before `sleep.target` that rsyncs the workspace to the Pi's mirror,
  excluding build outputs. Plus a periodic backup as a safety net.
- WoL enabled on the NIC.
- Never let the mirror sync run while a Pi command is running: overlayfs treats lower-dir
  changes under a live mount as undefined. A lock around the sync is enough, since every
  mount only lives for one command.

## Known gaps

- Two Pi sessions at once share the mirror but have separate upper dirs; their replays can
  conflict with each other (the base check catches it).
- A desktop that crashed instead of suspending leaves a stale mirror; the base check catches it.
- Absolute paths (`/usr/bin/python`) bypass the allowlist and run on the Pi.
- Directory renames inside the overlay fall back to copy (EXDEV); slower, not broken.
- Hermes' V4A `*** Delete File:` patch operation invokes `python3` internally, so it wakes the
  desktop; `read_file`, `write_file`, `patch` (replace), and `search_files` all stay on the Pi.

## Status

Milestone 1 implemented and tested locally (`inhibit-exec`, `bwrap` overlay runner, conflict-checked
replay with transport seam, and the `sleepwalk` Hermes backend plugin). Live Pi + desktop SSH/WoL
testing next.
