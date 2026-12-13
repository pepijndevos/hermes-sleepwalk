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
  - exit ≠ 127 → merge the command layer into the session layer, return the output;
  - exit 127 → discard the command layer (no half-run writes, so nothing runs twice)
    and transition.

Allowlist (measured with strace on Hermes' file tools + session bootstrap):
`bash sh cat ls rg find sort awk grep tr xargs mktemp mv wc head tail sed cut base64 sha256sum stat chmod mkdir`.

### Transition

1. Send WoL, wait until SSH answers.
2. Replay the session layer onto the desktop:
   - for each changed file: compare the mirror's version (base) with the desktop's current one;
     equal or absent on both → copy; different → **conflict**, abort and report to the agent;
   - overlay whiteouts → deletes, same base check.
3. Switch the session to SSH for good, then run the command that triggered the wake.

### Desktop phase (SSH)

- Every command is prefixed with `inhibit-exec`, which takes a logind `idle` inhibitor and
  passes its fd to the whole process tree. The desktop can't idle-suspend while anything the
  agent started is alive, `nohup` background jobs included; it releases when the last one exits.
- `terminal.persistent_shell: false`: only the cwd carries over (Hermes puts it in each
  command), so there is no shell state to hand over at the transition.

## Desktop side

- `inhibit-exec` (this repo) on `PATH`.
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

## Status

Work in progress. See the issues.
