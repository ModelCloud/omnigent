# Fast scratch storage (`dev-scratch`)

Omnigent ships a `dev-scratch` skill that tells agents to keep development
work on a fast local scratch filesystem and to give every session and sub-agent
its own clone. It is **enabled by default**: agents should use a fast volume
whenever the host has one, and the skill verifies the mount before using it, so
a host without one sees no behaviour change.

Disable it only if an installation wants strictly its own skills:

```bash
export OMNIGENT_BUILTIN_SKILLS=0   # also accepts false / no / off
```

The packaged skill lives in `omnigent/resources/host_skills/` and is appended
**last** to every skill-source list, so an agent bundle or a host-installed
skill of the same name always wins.

`OMNIGENT_SCRATCH_ROOT` overrides the mount point (default `/fast`).

## What the skill asks for

1. **Use the scratch mount for development work.** If `$OMNIGENT_SCRATCH_ROOT`
   (default `/fast`) is a real mounted filesystem, put repo clones, model and
   dataset downloads, build output and compiler caches there instead of in
   `$HOME` or the workspace. A bare `/fast` directory on the root filesystem
   does not count, and a read-only or full mount falls back to the workspace.
2. **One unique clone per session and per sub-agent.** Concurrent agents that
   share a checkout overwrite each other's edits and corrupt each other's
   index. The skill allocates by identity:

   ```
   $SCRATCH/omnigent/<session-id>/repo/<name>
   $SCRATCH/omnigent/<session-id>/agents/<agent-id>/repo/<name>
   ```

3. **Scratch is not durable.** Nothing irreplaceable may live only there, and
   no agent may touch another session's tree.

## Hardware safety

The skill forbids `fstrim`, `blkdiscard`, `wipefs` and `discard` mounts against
the underlying device. Some enterprise NVMe firmware — notably Intel Optane
D4800X pre-production `E201PR02` — hangs or resets the controller on DISCARD
and takes the filesystem down with it.
