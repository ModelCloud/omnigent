"""Normalize retired DeepSeek model IDs from configuration and saved sessions."""

from __future__ import annotations

from omnigent.models.model_fallbacks import (
    MULTIDEX_DEEPSEEK_DEEPINFRA,
    MULTIDEX_DEEPSEEK_OPENROUTER,
    MULTIDEX_DEEPSEEK_SAIL,
    MULTIDEX_DEEPSEEK_WAFER,
)

CANONICAL_LOCAL_MODEL = "DS v4.1 Flash 1214"
FLASH_1214_DEFAULT_EFFORT = "high"

#: Retired id -> canonical id. Keys are matched case-insensitively on the
#: stripped value; values are the exact spelling the live runtime uses.
LEGACY_MODEL_ALIASES: dict[str, str] = {
    **{
        model.lower().replace("1214", "1017"): model
        for model in (
            *MULTIDEX_DEEPSEEK_WAFER.model_ids,
            *MULTIDEX_DEEPSEEK_SAIL.model_ids,
            *MULTIDEX_DEEPSEEK_DEEPINFRA.model_ids,
            *MULTIDEX_DEEPSEEK_OPENROUTER.model_ids,
        )
    },
    "ds v4.1 flash 1017": CANONICAL_LOCAL_MODEL,
    "qb/dsv4.1-flash": CANONICAL_LOCAL_MODEL,
    "qb/ds-v4.1-flash": CANONICAL_LOCAL_MODEL,
    "qb/dsv4.1-flash-1017": CANONICAL_LOCAL_MODEL,
}

_ALIAS_LOOKUP: dict[str, str] = {
    key.strip().lower(): value for key, value in LEGACY_MODEL_ALIASES.items()
}


def canonical_model_id(model: str | None) -> str | None:
    """Map a retired model id to its canonical spelling.

    :param model: Model id read from config, argv, or a persisted session.
    :returns: The canonical id when *model* is a known retired spelling,
        otherwise *model* unchanged. ``None`` passes through so callers can
        use this on optional config values without a guard.
    """
    if model is None:
        return None
    return _ALIAS_LOOKUP.get(model.strip().lower(), model)


def is_legacy_model_id(model: str | None) -> bool:
    """Whether *model* is a retired spelling this module can rewrite."""
    if model is None:
        return False
    return model.strip().lower() in _ALIAS_LOOKUP
