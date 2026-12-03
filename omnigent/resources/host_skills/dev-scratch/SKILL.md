---
name: dev-scratch
description: Use the fast scratch filesystem (/fast) for all development work when it exists — repo clones, model downloads, build and compilation caches, datasets, and temporary artifacts. Also requires every agent session and sub-agent session to work in its own unique clone so concurrent agents never overwrite each other's work.
---

# Fast scratch storage for development

## Rule 1 — put development work on the fast filesystem

If the scratch volume exists, **use it** — do not keep working in `$HOME` or the
default workspace just because that is where the session started. Check once at
the start of the session, and again before any large clone or download:

```bash
SCRATCH="${OMNIGENT_SCRATCH_ROOT:-/fast}"
findmnt -no TARGET,FSTYPE,OPTIONS --target "$SCRATCH" 2>/dev/null
```

Use the scratch root whenever `findmnt` reports a **mounted filesystem**
there. A bare `/fast` directory that lives on the root filesystem is not fast
storage — ignore it and keep working in the normal workspace. If the mount
exists but is read-only or has no free space, say so and fall back to the
normal workspace rather than failing.

When the scratch root is a real mount, it is almost always the fastest local
storage on the box (directly attached NVMe, no network hop, no overlay
indirection). Treat it as the default location for development work and put all
of the following there:

| Workload | Location |
|---|---|
| Repository clones / worktrees | `$SCRATCH/omnigent/<session-id>/repo/<name>` |
| Sub-agent clones | `$SCRATCH/omnigent/<session-id>/agents/<agent-id>/repo/<name>` |
| Model / dataset downloads | `$SCRATCH/omnigent/<session-id>/models` |
| Build output (`target/`, `build/`, `dist/`) | inside the clone |
| Compiler caches (`ccache`, `sccache`, `cargo`, `pip`, `uv`, `npm`, `bazel`) | `$SCRATCH/omnigent/<session-id>/cache/<tool>` |
| Scratch files, logs, benchmark output | `$SCRATCH/omnigent/<session-id>/tmp` |

Point the toolchain at those cache dirs rather than copying the cache:

```bash
export CCACHE_DIR="$S/cache/ccache"
export SCCACHE_DIR="$S/cache/sccache"
export CARGO_TARGET_DIR="$S/cache/cargo-target"
export UV_CACHE_DIR="$S/cache/uv"
export PIP_CACHE_DIR="$S/cache/pip"
export npm_config_cache="$S/cache/npm"
```

## Rule 2 — one unique clone per session and per sub-agent

Never share a working tree between sessions, and never let a sub-agent work in
its parent's tree. Concurrent agents that share a checkout overwrite each
other's edits, stash each other's changes, and corrupt each other's index.

Allocate by identity, not by repo name:

```
$SCRATCH/omnigent/<session-id>/repo/<name>
$SCRATCH/omnigent/<session-id>/agents/<agent-id>/repo/<name>
```

- `<session-id>` is the Omnigent conversation id; `<agent-id>` is the sub-agent
  id. Both are already unique, so the path is unique without inventing a
  counter.
- If your session context does not expose those ids, allocate **one** directory
  for the whole session and reuse it for the rest of the session — never
  re-allocate per command, or you will scatter work across directories:

  ```bash
  WORK=$(mktemp -d "$SCRATCH/omnigent/session-XXXXXXXX")
  echo "$WORK"   # record this path; every later command reuses it
  ```
- Create the directory before cloning; do not clone into a path another session
  already owns.
- Prefer a full `git clone` for isolation. When the upstream is large, speed it
  up without sharing mutable state:

  ```bash
  git clone --reference "$SCRATCH/omnigent/_mirror/<name>.git" <url> <dest>
  ```

  A reference clone shares only the immutable object store; the new clone keeps
  its own refs, index and working tree.
- A `git worktree` is acceptable **only** when each session gets its own branch,
  because worktrees share refs and a `gc` or `branch -D` in one affects the
  others.
- Never `cd` into, `git checkout` in, or delete another session's or
  sub-agent's tree.

## Rule 3 — scratch is not durable

The scratch filesystem is disposable:

- Never keep the only copy of a commit, branch, model or dataset there. Push
  branches to the remote and copy anything irreplaceable out before the session
  ends.
- Deleting a session's directory is always safe for other sessions — it must
  never be shared.
- Clean up your own tree when the work is pushed; leave other sessions' trees
  alone.

## Never do these on the scratch device

- **Never** run `fstrim`, `blkdiscard`, `wipefs`, `mkfs -E discard`, or any
  other DISCARD/TRIM-generating command against the underlying device. Some
  enterprise NVMe firmware (for example Intel Optane D4800X pre-production
  `E201PR02`) hangs or resets the controller on DISCARD and takes the
  filesystem down with it.
- **Never** mount it with `discard`; use `nodiscard` plus periodic `fstrim` on
  hardware that supports it — and only when the operator confirms the device is
  safe.
- **Never** put swap, a database journal, or the only copy of credentials on it.

## Quick check

```bash
S="${OMNIGENT_SCRATCH_ROOT:-/fast}"
findmnt -no TARGET,FSTYPE --target "$S" || { echo "no scratch mount; staying in workspace"; }
WORK="${WORK:-$(mktemp -d "$S/omnigent/session-XXXXXXXX")}"
mkdir -p "$WORK/repo" "$WORK/cache" "$WORK/tmp"
echo "scratch workspace: $WORK"
```
