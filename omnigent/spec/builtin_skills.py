"""Skills shipped inside the installed ``omnigent`` package.

These are capabilities Omnigent can expose to every agent regardless of which
repository or agent bundle the session uses — for example ``dev-scratch``,
which tells agents to keep clones, model downloads and compilation caches on a
fast local scratch mount and to give every session and sub-agent its own clone.

They are appended **last** to every skill-source list so an agent bundle or a
host-installed skill of the same name always wins.

Exposure is **on by default**: agents should use a fast scratch volume
whenever the host has one, and the skill itself verifies the mount before
using it, so enabling it everywhere is safe. ``OMNIGENT_BUILTIN_SKILLS=0``
(or ``false``/``no``/``off``) is the kill switch for installations that want
only their own skills.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Environment switch that turns the packaged skills off.
ENABLE_ENV = "OMNIGENT_BUILTIN_SKILLS"

#: Spellings that explicitly disable the packaged skills. Anything else,
#: including unset, leaves them enabled.
_FALSE = frozenset({"0", "false", "no", "off"})

# ``omnigent/resources/host_skills`` sits next to the ``omnigent/spec`` package.
# This is deliberately NOT ``omnigent/resources/skills``: that directory is the
# framework pool, whose members are offered only to agents with the matching
# tool group (see ``omnigent.spec.skill_sources._FRAMEWORK_SKILL_GROUPS``).
_BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent.parent / "resources" / "host_skills"


def builtin_skills_enabled() -> bool:
    """Return whether packaged skills are enabled for this process.

    Enabled unless explicitly switched off, so a host that mounts a fast
    scratch volume gets the behaviour without any per-node configuration.

    :returns: ``False`` only when ``OMNIGENT_BUILTIN_SKILLS`` is set to
        ``0``/``false``/``no``/``off``.
    """
    return os.environ.get(ENABLE_ENV, "").strip().lower() not in _FALSE


def builtin_skills_dir() -> Path | None:
    """Return the packaged skills directory, or ``None`` when unavailable.

    ``None`` means either the feature was switched off
    (``OMNIGENT_BUILTIN_SKILLS=0``) or the installation has no packaged
    skills (for example stripped package data), so callers can append the
    result unconditionally.

    :returns: ``<omnigent>/resources/host_skills`` when enabled and present.
    """
    if not builtin_skills_enabled():
        return None
    return _BUILTIN_SKILLS_DIR if _BUILTIN_SKILLS_DIR.is_dir() else None
