"""Skills Omnigent exposes to every agent through normal host-skill discovery.

Distinct from :mod:`omnigent.resources.skills`, which is the *framework* pool:
each skill there is offered only to agents that have the tool group it drives
(``gadget`` needs ``gadgets``, ``workflow`` needs ``journal``, and so on). A
skill in this package is unconditional, so it must be deployment-agnostic and
useful to any agent — see :mod:`omnigent.spec.builtin_skills`.
"""
