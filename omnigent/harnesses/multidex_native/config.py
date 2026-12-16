"""Configuration for MultiDex's local provider inside a full Codex runtime.

MultiDex is not an authless replacement for Codex. Its one installed binary
keeps the normal OpenAI/ChatGPT provider available and adds explicitly
configured OpenAI-compatible providers. Each custom model is routed only to
its declared provider; every other model keeps its normal Codex provider and
authentication lifecycle.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

from omnigent.models.legacy_model_aliases import (
    CANONICAL_LOCAL_MODEL,
    FLASH_1214_DEFAULT_EFFORT,
    canonical_model_id,
)
from omnigent.models.model_fallbacks import (
    MULTIDEX_DEEPSEEK_DEEPINFRA,
    MULTIDEX_DEEPSEEK_LITHOS,
    MULTIDEX_DEEPSEEK_OPENROUTER,
    MULTIDEX_DEEPSEEK_SAIL,
    MULTIDEX_DEEPSEEK_WAFER,
)

MULTIDEX_CONFIG_ROOT = Path.home() / ".local" / "share" / "multidex"
MULTIDEX_CONFIG_PATH = MULTIDEX_CONFIG_ROOT / "config.toml"
MULTIDEX_MODELS_PATH = MULTIDEX_CONFIG_ROOT / "models.toml"
MULTIDEX_BINARY = Path.home() / ".local" / "bin" / "codex"

# Codex counts the parent in V2's total. V1 counts only child agents.
MULTIDEX_SUBAGENT_CONFIG_OVERRIDES = (
    "features.multi_agent_v2.max_concurrent_threads_per_session=9",
    "agents.max_concurrent_threads_per_session=8",
)

MULTIDEX_MODEL = CANONICAL_LOCAL_MODEL
(WAFER_MODEL,) = MULTIDEX_DEEPSEEK_WAFER.model_ids
SAIL_VARIANT_LABELS = {"asap": "ASAP", "balanced": "Balanced", "flex": "Flex"}
SAIL_MODELS = dict(zip(MULTIDEX_DEEPSEEK_SAIL.model_ids, SAIL_VARIANT_LABELS, strict=True))
WAFER_US_BASE_URL = "https://us.pass.wafer.ai/v1"
SAIL_BASE_URL = "https://api.sailresearch.com/v1"
DEEPINFRA_BASE_URL = "https://api.deepinfra.com/v1/openai"
DEEPINFRA_AUTO_MODEL, DEEPINFRA_FLEX_MODEL, DEEPINFRA_PRIORITY_MODEL = (
    MULTIDEX_DEEPSEEK_DEEPINFRA.model_ids
)
DEEPINFRA_VARIANT_LABELS = {"auto": "Auto", "flex": "Flex", "priority": "Priority"}
DEEPSEEK_MODEL_LABEL = "DeepSeek v4.1 Flash"
#: The provider id of MultiDex's own on-box endpoint.
DEEPSEEK_LOCAL_PROVIDER = "multidex"
#: Default reasoning for every hosted DeepSeek v4.1 Flash provider.
DEEPSEEK_HOSTED_DEFAULT_EFFORT = "high"
DEEPSEEK_SELECTOR_MODELS = {
    MULTIDEX_MODEL: ("multidex", "regular"),
    WAFER_MODEL: ("wafer", "regular"),
    **{model: ("sail", variant) for model, variant in SAIL_MODELS.items()},
    DEEPINFRA_AUTO_MODEL: ("deepinfra", "auto"),
    DEEPINFRA_FLEX_MODEL: ("deepinfra", "flex"),
    DEEPINFRA_PRIORITY_MODEL: ("deepinfra", "priority"),
    **dict.fromkeys(MULTIDEX_DEEPSEEK_OPENROUTER.model_ids, ("openrouter", "regular")),
    **{
        model: ("lithos", variant)
        for model, variant in zip(
            MULTIDEX_DEEPSEEK_LITHOS.model_ids, ("regular", "fast", "ultra"), strict=True
        )
    },
}


def deepseek_default_reasoning_effort(provider: str | None) -> str:
    """Default to High for every Flash 1214 route."""
    if provider in {"multidex", "wafer", "sail", "deepinfra", "openrouter"}:
        return FLASH_1214_DEFAULT_EFFORT
    return DEEPSEEK_HOSTED_DEFAULT_EFFORT


MULTIDEX_RUNTIME_CAPABILITIES_FILE = "multidex-runtime-capabilities.json"
# MultiDex rejects any other non-default field on its built-in gateway
# providers (``openrouter``, ``lithos``). An unsupported key aborts the whole
# config load, so Codex falls back to built-in defaults and neither the hooks
# nor the MCP server load: the terminal exits with status 1 before starting a
# thread.
#
# The gateway credential channel is ``auth``, a command whose stdout Codex
# sends as the bearer token. ``env_key`` and ``experimental_bearer_token`` are
# each rejected by some MultiDex release, while ``auth`` is accepted by all of
# them, so :func:`multidex_provider_config_overrides` embeds the registered
# literal token in an auth command rather than writing either field.
#
# OpenRouter and Lithos emit ``wire_api`` and ``requires_openai_auth`` only at
# their defaults. Wafer uses its built-in values and a literal bearer token.
MULTIDEX_BUILTIN_PROVIDER_OVERRIDE_FIELDS = frozenset(
    {
        "provider",
        "base_url",
        "auth",
        "experimental_bearer_token",
        "http_headers",
        "wire_api",
        "requires_openai_auth",
    }
)

# Built-in gateway providers accept only the limited override fields above.
MULTIDEX_BUILTIN_PROVIDER_IDS = frozenset({"openrouter", "lithos", "wafer", "sail", "deepinfra"})

# The variable older MultiDex builds read a built-in gateway's bearer from.
#
# Those builds define ``openrouter``/``lithos`` with this ``env_key`` by
# default, and their credential resolution checks the environment before the
# table's ``auth`` command, so the variable is still the effective credential
# there. Builds that dropped the default ``env_key`` read ``auth`` instead and
# never consult it. Emitting ``auth`` *and* forwarding this name covers both:
# one of the two channels always resolves, and neither build rejects the table.
MULTIDEX_BUILTIN_PROVIDER_ENV_KEYS: dict[str, str] = {
    "openrouter": "OPENROUTER_API_KEY",
    "lithos": "LITHOS_API_KEY",
}

# How long the generated auth command may take. It only prints a string that is
# already in the session config, so it never performs I/O or network work.
_MULTIDEX_AUTH_TIMEOUT_MS = 15000


def multidex_model_picker_row(
    config: MultiDexConfig, model_registration: MultiDexModelRegistration | None = None
) -> dict[str, object]:
    """Return the capability-complete picker row for MultiDex's local model.

    The upstream Codex account catalog does not include a bearer-authenticated
    custom provider. Omnigent therefore adds this row beside the account rows.
    Keep the MultiDex model's supported effort ladder here rather than
    fabricating an id-only row: the web client intentionally hides its effort
    control when a model has no ``supportedReasoningEfforts`` metadata.

    This mirrors MultiDex's bundled ``ModelInfo`` for DeepSeek
    v4.1-Flash-1017. The model accepts ``off``, ``low``, ``high``, and
    ``max``; in particular, do not offer Codex's generic ``medium`` value
    because the endpoint rejects it. Expose disabled thinking as ``none`` in
    Omnigent; the native settings boundary translates it to the advertised
    provider spelling.
    """
    model = model_registration or next(
        (item for item in multidex_models(config) if item.model == config.local_model), None
    )
    if model is None:
        return {
            "id": config.local_model,
            "model": config.local_model,
            "displayName": config.local_model,
        }
    row: dict[str, object] = {
        "id": model.model,
        "model": model.model,
        "displayName": DEEPSEEK_MODEL_LABEL
        if model.model in DEEPSEEK_SELECTOR_MODELS or model.model_family == "ds-v4.1-flash-1017"
        else model.display_name,
    }
    if model.model not in DEEPSEEK_SELECTOR_MODELS and model.model_family != "ds-v4.1-flash-1017":
        return row
    if model.model == WAFER_MODEL or model.model == DEEPINFRA_FLEX_MODEL:
        row["speed"] = 1.0
    elif model.model == DEEPINFRA_PRIORITY_MODEL:
        row["speed"] = 1.1
    row.update(
        {
            "defaultReasoningEffort": deepseek_default_reasoning_effort(model.provider),
            "supportedReasoningEfforts": [
                {
                    "reasoningEffort": "none",
                    "description": "Disable thinking for the fastest responses",
                },
                {
                    "reasoningEffort": "low",
                    "description": "Fast responses with lighter reasoning",
                },
                {
                    "reasoningEffort": "high",
                    "description": "Greater reasoning depth for complex work",
                },
                {
                    "reasoningEffort": "max",
                    "description": "Maximum reasoning depth for difficult work",
                },
            ],
        }
    )
    if model.provider == "deepinfra":
        levels = row["supportedReasoningEfforts"]
        assert isinstance(levels, list)
        levels[0] = {"reasoningEffort": "none", "description": "Disable thinking"}
        levels.insert(
            2,
            {"reasoningEffort": "medium", "description": "Balanced reasoning depth"},
        )
    return row


def with_multidex_model_picker_row(
    rows: Sequence[Mapping[str, object]], config: MultiDexConfig | None
) -> list[dict[str, object]]:
    """Normalize native picker rows and add optional provider registrations.

    A live app-server row or a previously written host catalog can already
    contain the local model. Replace it with the capability-complete row so
    stale id-only rows cannot suppress the effort UI. The local model leads the
    MultiDex picker, and any upstream row marked default is demoted so the
    session starts on the configured local endpoint.
    Built-in provider rows need grouping and canonical effort values even
    without a local registration.
    """
    registered_rows: list[dict[str, object]] = []
    models = multidex_models(config) if config is not None else ()
    # Lithos has no confirmed 1214 checkpoint.
    disabled_ids = frozenset(MULTIDEX_DEEPSEEK_LITHOS.model_ids)
    models = tuple(item for item in models if item.model not in disabled_ids)
    registered_ids = {item.model for item in models} | disabled_ids
    for item in models:
        source = next(
            (row for row in rows if row.get("id") == item.model or row.get("model") == item.model),
            {},
        )
        row = dict(source)
        row.update({"id": item.model, "model": item.model})
        family = item.model_family
        if item.model in DEEPSEEK_SELECTOR_MODELS:
            family = "ds-v4.1-flash-1017"
        row.update(
            {
                "modelFamily": family or item.model,
                "modelLabel": item.model_label
                or (DEEPSEEK_MODEL_LABEL if family == "ds-v4.1-flash-1017" else item.display_name),
                "providerId": item.provider,
                "variant": item.variant,
            }
        )
        if item.display_name != item.model or not row.get("displayName"):
            row["displayName"] = item.display_name
        if family == "ds-v4.1-flash-1017" and config is not None:
            fallback = multidex_model_picker_row(config, item)
            if item.model == MULTIDEX_MODEL or item.provider == "deepinfra":
                row.update(fallback)
            else:
                for key, value in fallback.items():
                    row.setdefault(key, value)
        if family == "ds-v4.1-flash-1017":
            # Host catalogs from older MultiDex builds may still say Max.
            row["defaultReasoningEffort"] = deepseek_default_reasoning_effort(
                DEEPSEEK_LOCAL_PROVIDER if item.model == MULTIDEX_MODEL else item.provider
            )
        if item.model == MULTIDEX_MODEL:
            row["isDefault"] = True
        if family == "ds-v4.1-flash-1017":
            row["displayName"] = DEEPSEEK_MODEL_LABEL
        if item.model == WAFER_MODEL or item.model == DEEPINFRA_FLEX_MODEL:
            row["speed"] = 1.0
        elif item.model == DEEPINFRA_PRIORITY_MODEL:
            row["speed"] = 1.1
        if any(
            source.get("isDefault") is True
            and (source.get("id") == item.model or source.get("model") == item.model)
            for source in rows
        ):
            row["isDefault"] = True
        registered_rows.append(row)
    remaining_rows = [
        dict(row)
        for row in rows
        if row.get("id") not in registered_ids and row.get("model") not in registered_ids
    ]
    for row in remaining_rows:
        model_id = str(row.get("model") or row.get("id") or "")
        if model_id in DEEPSEEK_SELECTOR_MODELS:
            provider, variant = DEEPSEEK_SELECTOR_MODELS[model_id]
            row.update(
                {
                    "modelFamily": "ds-v4.1-flash-1017",
                    "modelLabel": DEEPSEEK_MODEL_LABEL,
                    "displayName": DEEPSEEK_MODEL_LABEL,
                    "providerId": provider,
                    "variant": variant,
                }
            )
            if model_id in (WAFER_MODEL, DEEPINFRA_FLEX_MODEL):
                row["speed"] = 1.0
            elif model_id == DEEPINFRA_PRIORITY_MODEL:
                row["speed"] = 1.1
            row["defaultReasoningEffort"] = deepseek_default_reasoning_effort(provider)
    if any(row.get("isDefault") is True for row in registered_rows):
        for row in remaining_rows:
            row.pop("isDefault", None)
    picker_rows = [*registered_rows, *remaining_rows]
    for row in picker_rows:
        if row.get("providerId") == "deepinfra":
            label = DEEPINFRA_VARIANT_LABELS.get(str(row.get("variant", "")))
            if label is not None:
                row["variantLabel"] = label
        if row.get("providerId") == "sail":
            label = SAIL_VARIANT_LABELS.get(str(row.get("variant", "")))
            if label is not None:
                row["variantLabel"] = label
        # Omnigent stores disabled reasoning as ``none``; ``off`` is a reset
        # alias in its session API, but an explicit native MultiDex effort.
        if row.get("defaultReasoningEffort") == "off":
            row["defaultReasoningEffort"] = "none"
        levels = row.get("supportedReasoningEfforts")
        if isinstance(levels, list):
            row["supportedReasoningEfforts"] = [
                {**level, "reasoningEffort": "none"}
                if isinstance(level, dict) and level.get("reasoningEffort") == "off"
                else level
                for level in levels
            ]
    return picker_rows


@dataclass(frozen=True)
class MultiDexModelRegistration:
    """One explicitly mapped custom model and its provider credential."""

    model: str
    provider: str
    display_name: str
    base_url: str
    discover_capabilities: bool = False
    provider_config: dict[str, object] = field(default_factory=dict)
    model_family: str | None = None
    model_label: str | None = None
    variant: str = "regular"


@dataclass(frozen=True)
class MultiDexConfig:
    """Named OpenAI-compatible providers and models added to Codex."""

    local_model: str
    provider: str
    base_url: str
    models: tuple[MultiDexModelRegistration, ...] = ()


def multidex_models(config: MultiDexConfig) -> tuple[MultiDexModelRegistration, ...]:
    """Return configured models, adapting old one-model registrations."""
    configured = getattr(config, "models", ())
    if configured:
        return configured
    return (
        MultiDexModelRegistration(
            model=config.local_model,
            provider=getattr(config, "provider", "multidex"),
            display_name=(
                MULTIDEX_MODEL if config.local_model == MULTIDEX_MODEL else config.local_model
            ),
            base_url=getattr(config, "base_url", ""),
            discover_capabilities=config.local_model == MULTIDEX_MODEL,
        ),
    )


def multidex_runtime_provider_id(provider: str) -> str:
    """Map a MultiDex config name into a private Codex provider namespace."""
    # These endpoint ids are also inferred by MultiDex during live switches.
    # Other registrations must not shadow official or gateway providers.
    if provider in {"multidex", "wafer", "sail", "deepinfra", "openrouter", "lithos"}:
        return provider
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", provider).strip("-_")[:24] or "provider"
    digest = hashlib.sha256(provider.encode("utf-8")).hexdigest()[:10]
    return f"omnigent-multidex-{slug}-{digest}"


def multidex_registration_bearer_token(
    registration: MultiDexModelRegistration,
) -> str | None:
    """Return the provider's literal config token, when one is declared."""
    token = registration.provider_config.get("experimental_bearer_token")
    return token if isinstance(token, str) and token.strip() else None


def multidex_provider_env_keys(config: MultiDexConfig) -> tuple[str, ...]:
    """Return the ``env_key`` names this registration's providers authenticate with.

    Built-in gateway providers (``openrouter``, ``lithos``) contribute the name
    their older MultiDex builds resolve the bearer from (see
    ``MULTIDEX_BUILTIN_PROVIDER_ENV_KEYS``): their session table carries
    ``auth``, but a build that still defines the built-in with a default
    ``env_key`` reads the environment first, so the value has to be there.

    Custom providers may still declare ``env_key``. For either kind the name is
    only useful if its value reaches the Codex process, and Codex children run
    with a filtered environment, so the launcher forwards these names
    explicitly.

    :param config: Loaded MultiDex registration.
    :returns: Sorted, de-duplicated environment variable names, e.g.
        ``("LITHOS_API_KEY", "MY_GATEWAY_KEY")``.
    """
    names: set[str] = set()
    for model in multidex_models(config):
        if model.provider in MULTIDEX_BUILTIN_PROVIDER_ENV_KEYS:
            names.add(MULTIDEX_BUILTIN_PROVIDER_ENV_KEYS[model.provider])
            continue
        env_key = model.provider_config.get("env_key")
        if isinstance(env_key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_key):
            names.add(env_key)
    return tuple(sorted(names))


def multidex_builtin_provider_auth(
    provider: str, provider_config: Mapping[str, object]
) -> dict[str, object]:
    """Build the command-backed ``auth`` table for a MultiDex built-in provider.

    ``openrouter`` and ``lithos`` accept only ``provider``, ``base_url``,
    ``auth``, ``http_headers``, ``wire_api`` and ``requires_openai_auth``.
    ``auth`` is the one credential channel every MultiDex release accepts,
    unlike ``env_key`` and ``experimental_bearer_token``.

    The literal ``experimental_bearer_token`` from MultiDex's own registration
    is embedded into the command, so builds that read it need nothing from the
    environment. :func:`multidex_provider_env_keys` additionally forwards the
    variable older builds resolve first, since ``auth`` is written for both.

    :param provider: Provider name, e.g. ``"openrouter"``.
    :param provider_config: The MultiDex registration table for that provider.
    :returns: A ``{command, args, timeout_ms}`` table ready for the config.
    :raises ValueError: The registration carries no usable literal token, which
        :func:`load_multidex_config` normally rejects before reaching here.
    """
    token = provider_config.get("experimental_bearer_token")
    if not isinstance(token, str) or not token.strip():
        raise ValueError(f"MultiDex built-in provider {provider!r} has no bearer token")
    return {
        "command": "sh",
        "args": ["-c", f"printf %s {shlex.quote(token.strip())}"],
        "timeout_ms": _MULTIDEX_AUTH_TIMEOUT_MS,
    }


def multidex_provider_config_overrides(config: MultiDexConfig) -> tuple[str, ...]:
    """Serialize declared providers for the session-private Codex config.

    The provider tables are merged into the user's normal Codex config so a
    running thread can switch in either direction. Runtime IDs are namespaced
    to prevent a MultiDex provider named ``openai`` or ``gateway`` from
    replacing the user's official or gateway provider.
    """
    import tomlkit

    providers: dict[str, dict[str, object]] = {}
    for model in multidex_models(config):
        runtime_id = multidex_runtime_provider_id(model.provider)
        provider_config = dict(model.provider_config)
        provider_config.setdefault("name", model.provider)
        provider_config.update(
            {
                "base_url": model.base_url,
                "wire_api": "responses",
                "requires_openai_auth": False,
            }
        )
        provider_config.pop("env_key", None)
        if model.provider in MULTIDEX_BUILTIN_PROVIDER_IDS:
            # Built-ins have no stable credential field across MultiDex
            # releases, but ``auth`` is always accepted, so route the literal
            # token through a command and drop every other non-default field.
            # Older builds still resolve their default ``env_key`` first; the
            # launcher forwards that variable alongside this table.
            if model.provider in {"wafer", "sail", "deepinfra"}:
                provider_config.pop("auth", None)
                provider_config.pop("wire_api", None)
                provider_config.pop("requires_openai_auth", None)
            else:
                provider_config["auth"] = multidex_builtin_provider_auth(
                    model.provider, model.provider_config
                )
                provider_config.pop("experimental_bearer_token", None)
            if model.provider == "sail":
                provider_config["http_headers"] = {"X-Sail-Service-Tier": "asap"}
            provider_config = {
                key: value
                for key, value in provider_config.items()
                if key in MULTIDEX_BUILTIN_PROVIDER_OVERRIDE_FIELDS
            }
        if model.provider == "multidex":
            provider_config.setdefault("supports_responses_continuation", True)
            # Lite stores the response a ``previous_response_id`` names, so a
            # continuation may omit unchanged ``tools``. Only this provider is
            # Lite-backed; the flag is inert without continuation.
            provider_config.setdefault("inherits_tools_on_continuation", True)
        existing = providers.get(runtime_id)
        if existing is not None and existing != provider_config:
            raise ValueError(f"MultiDex provider {model.provider!r} has inconsistent settings")
        providers[runtime_id] = provider_config

    document = tomlkit.document()
    document["model_providers"] = providers
    return (tomlkit.dumps(document),)


@dataclass(frozen=True)
class MultiDexRuntimeCapabilities:
    """Live context limits advertised by the selected MultiDex model."""

    context_window: int
    max_prompt_tokens: int | None


def load_multidex_config(
    path: Path = MULTIDEX_CONFIG_PATH,
    *,
    models_path: Path = MULTIDEX_MODELS_PATH,
    require_token: bool = True,
) -> MultiDexConfig:
    """Read and validate MultiDex's additive local-provider registration.

    ``config.toml`` may select either ``openai`` or the local provider as its
    default.  Both provider definitions remain in the same file so a resumed
    conversation can switch models without losing the MultiDex login state.
    """
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"MultiDex config is missing: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"MultiDex config is invalid TOML: {exc}") from exc

    providers = document.get("model_providers", {})
    if not isinstance(providers, dict):
        raise ValueError("MultiDex config requires [model_providers.<provider>]")
    try:
        model_document = tomllib.loads(models_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # Read pre-migration installations without changing their user data.
        model_document = {
            "models": {MULTIDEX_MODEL: {"provider": "multidex"}} if "multidex" in providers else {}
        }
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"MultiDex model registry is invalid TOML: {exc}") from exc
    declared_models = model_document.get("models")
    if not isinstance(declared_models, dict):
        raise ValueError("MultiDex models.toml requires [models.<model-id>] entries")
    declared_models = dict(declared_models)
    for model_id, registration in tuple(declared_models.items()):
        if not isinstance(registration, dict) or registration.get("provider") not in (
            "multidex",
            "wafer",
            "sail",
            "deepinfra",
            "openrouter",
        ):
            continue
        canonical = canonical_model_id(model_id)
        if canonical is not None and canonical != model_id:
            registration = declared_models.pop(model_id)
            display_name = registration.get("display_name")
            if isinstance(display_name, str) and canonical_model_id(display_name) == canonical:
                registration = {**registration, "display_name": canonical}
            declared_models.setdefault(canonical, registration)
    # Adding the configured Lithos provider opts into its three native variants.
    # Keep the provider/model mapping explicit even before the first model/list.
    if isinstance(providers.get("lithos"), dict):
        for model_id, (provider_id, variant) in DEEPSEEK_SELECTOR_MODELS.items():
            if provider_id == "lithos":
                declared_models.setdefault(
                    model_id,
                    {
                        "provider": "lithos",
                        "model_family": "ds-v4.1-flash-1017",
                        "model_label": DEEPSEEK_MODEL_LABEL,
                        "variant": variant,
                    },
                )
    if isinstance(providers.get("wafer"), dict):
        declared_models.setdefault(
            WAFER_MODEL,
            {
                "provider": "wafer",
                "model_family": "ds-v4.1-flash-1017",
                "model_label": DEEPSEEK_MODEL_LABEL,
                "variant": "regular",
            },
        )
    if isinstance(providers.get("sail"), dict):
        for model_id, variant in SAIL_MODELS.items():
            declared_models.setdefault(
                model_id,
                {
                    "provider": "sail",
                    "model_family": "ds-v4.1-flash-1017",
                    "model_label": DEEPSEEK_MODEL_LABEL,
                    "variant": variant,
                },
            )
    if isinstance(providers.get("deepinfra"), dict):
        for model_id, (provider_id, variant) in DEEPSEEK_SELECTOR_MODELS.items():
            if provider_id == "deepinfra":
                declared_models.setdefault(
                    model_id,
                    {
                        "provider": provider_id,
                        "model_family": "ds-v4.1-flash-1017",
                        "model_label": DEEPSEEK_MODEL_LABEL,
                        "variant": variant,
                    },
                )
    if not declared_models:
        raise ValueError("MultiDex models.toml requires [models.<model-id>] entries")

    registered: list[MultiDexModelRegistration] = []
    for model_id, model in declared_models.items():
        if not isinstance(model_id, str) or not model_id.strip() or not isinstance(model, dict):
            raise ValueError("MultiDex model entries must be named tables")
        provider_name = model.get("provider")
        provider = providers.get(provider_name) if isinstance(provider_name, str) else None
        if provider_name == "openrouter" and (provider is None or isinstance(provider, dict)):
            provider = {
                "base_url": "https://openrouter.ai/api/v1",
                "wire_api": "responses",
                "requires_openai_auth": False,
                **(provider or {}),
            }
        if provider_name == "lithos" and (provider is None or isinstance(provider, dict)):
            provider = {
                "base_url": "https://api.lithosai.cloud/v1",
                "wire_api": "responses",
                "requires_openai_auth": False,
                **(provider or {}),
            }
        if provider_name == "wafer" and (provider is None or isinstance(provider, dict)):
            provider = {
                "base_url": WAFER_US_BASE_URL,
                "wire_api": "responses",
                "requires_openai_auth": False,
                **(provider or {}),
            }
        if provider_name == "sail" and (provider is None or isinstance(provider, dict)):
            provider = {
                "base_url": SAIL_BASE_URL,
                "wire_api": "responses",
                "requires_openai_auth": False,
                **(provider or {}),
            }
        if provider_name == "deepinfra" and (provider is None or isinstance(provider, dict)):
            provider = {
                "base_url": DEEPINFRA_BASE_URL,
                "wire_api": "responses",
                "requires_openai_auth": False,
                **(provider or {}),
            }
        if not isinstance(provider, dict):
            raise ValueError(f"MultiDex model {model_id!r} references an unknown provider")
        if "env_key" in provider:
            raise ValueError(
                f"MultiDex provider {provider_name!r} does not support env_key: set "
                "experimental_bearer_token in config.toml so credentials never "
                "travel through the process environment"
            )
        forbidden_provider_fields = {
            "api_key",
            "api_key_command",
            "auth",
            "auth_command",
            "authorization",
            "bearer_token",
            "headers",
            "http_headers",
            "password",
            "secret",
            "token",
        }
        if forbidden_provider_fields.intersection(key.lower() for key in provider):
            raise ValueError(
                f"MultiDex provider {provider_name!r} must use "
                "experimental_bearer_token, not inline credentials"
            )
        base_url = provider.get("base_url")
        if not isinstance(base_url, str):
            raise ValueError(f"MultiDex provider {provider_name!r} base_url must be HTTP(S)")
        if provider_name == "wafer" and base_url.rstrip("/") != WAFER_US_BASE_URL:
            raise ValueError("MultiDex Wafer provider must use the US endpoint")
        if provider_name == "sail" and base_url.rstrip("/") != SAIL_BASE_URL:
            raise ValueError("MultiDex Sail provider must use the Sail API endpoint")
        if provider_name == "deepinfra" and base_url.rstrip("/") != DEEPINFRA_BASE_URL:
            raise ValueError("MultiDex DeepInfra provider must use the DeepInfra API endpoint")
        parsed = urlparse(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"MultiDex provider {provider_name!r} base_url must be HTTP(S)")
        if not isinstance(provider_name, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", provider_name
        ):
            raise ValueError(f"MultiDex model {model_id!r} has an invalid provider name")
        bearer_token = provider.get("experimental_bearer_token")
        if bearer_token is not None and (
            not isinstance(bearer_token, str) or not bearer_token.strip()
        ):
            raise ValueError(
                f"MultiDex provider {provider_name!r} experimental_bearer_token must be a "
                "non-empty string"
            )
        if bearer_token is None:
            raise ValueError(
                f"MultiDex provider {provider_name!r} must set experimental_bearer_token"
            )
        if provider.get("wire_api") != "responses":
            raise ValueError(
                f'MultiDex provider {provider_name!r} must use wire_api = "responses"'
            )
        if provider.get("requires_openai_auth") is not False:
            raise ValueError(
                f"MultiDex provider {provider_name!r} must set requires_openai_auth = false"
            )
        if require_token and bearer_token is None:
            raise ValueError(
                f"MultiDex provider {provider_name!r} has no credential: set "
                "experimental_bearer_token in config.toml"
            )
        registered.append(
            MultiDexModelRegistration(
                model=model_id,
                provider=provider_name,
                display_name=str(model.get("display_name") or model_id),
                base_url=base_url.rstrip("/"),
                discover_capabilities=model.get("discover_capabilities") is True,
                provider_config=dict(provider),
                model_family=str(model["model_family"]) if model.get("model_family") else None,
                model_label=str(model["model_label"]) if model.get("model_label") else None,
                variant=str(
                    model.get("variant")
                    or DEEPSEEK_SELECTOR_MODELS.get(model_id, ("", "regular"))[1]
                ),
            )
        )
    local = next((item for item in registered if item.model == MULTIDEX_MODEL), registered[0])
    return MultiDexConfig(
        local_model=local.model,
        provider=local.provider,
        base_url=local.base_url,
        models=tuple(registered),
    )


def multidex_model_selected(config: MultiDexConfig, model: str | None) -> bool:
    """Whether ``model`` must route through the configured local provider."""
    return multidex_model_for_selection(config, model) is not None


def multidex_model_for_selection(
    config: MultiDexConfig, model: str | None
) -> MultiDexModelRegistration | None:
    """Return the explicit provider mapping for one selected model."""
    if model is None:
        return None
    selected = canonical_model_id(model.strip())
    registered = next((entry for entry in config.models if entry.model == selected), None)
    if registered is not None:
        return registered
    if not config.models and selected == config.local_model:
        return MultiDexModelRegistration(
            model=config.local_model,
            provider=config.provider,
            display_name=DEEPSEEK_MODEL_LABEL
            if config.local_model == MULTIDEX_MODEL
            else config.local_model,
            base_url=config.base_url,
            discover_capabilities=config.local_model == MULTIDEX_MODEL,
        )
    return None


async def fetch_multidex_runtime_capabilities(
    config: MultiDexConfig,
) -> MultiDexRuntimeCapabilities:
    """Read the local model's live context budget from its provider.

    The endpoint is authoritative: a deployment can reduce its capacity while
    a Codex thread is still alive.  Do not reuse picker or bundled metadata
    for turn admission.  The process is already credential-isolated by the
    MultiDex launcher; this request deliberately sends only its configured
    bearer token and ignores ambient proxy/credential environment settings.
    """
    local = next(
        (item for item in multidex_models(config) if item.model == config.local_model), None
    )
    token = multidex_registration_bearer_token(local) if local is not None else None
    if not token:
        raise ValueError(
            "MultiDex local provider has no credential: set experimental_bearer_token "
            "in config.toml"
        )
    model_url = f"{config.base_url}/models/{quote(config.local_model, safe='')}"
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.get(
                model_url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            response.raise_for_status()
            document = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("MultiDex model capability discovery failed") from exc

    capabilities = document.get("capabilities") if isinstance(document, dict) else None
    if not isinstance(capabilities, dict):
        raise RuntimeError("MultiDex model capability response has no capabilities object")
    context_window = capabilities.get("context_window")
    max_prompt_tokens = capabilities.get("max_prompt_tokens")
    if not isinstance(context_window, int) or context_window <= 0:
        raise RuntimeError("MultiDex model capability response has an invalid context_window")
    if not isinstance(max_prompt_tokens, int) or max_prompt_tokens <= 0:
        max_prompt_tokens = None
    return MultiDexRuntimeCapabilities(
        context_window=context_window,
        max_prompt_tokens=max_prompt_tokens,
    )


def write_multidex_runtime_capabilities(
    codex_home: Path,
    config: MultiDexConfig,
    capabilities: MultiDexRuntimeCapabilities,
) -> None:
    """Atomically publish one freshly-read local context budget to MultiDex.

    The file lives in the session-private ``CODEX_HOME`` shared by Omnigent's
    executor and app-server. MultiDex reads it for each new turn, rather than
    caching a deployment's capacity in the binary or global configuration.
    """
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = codex_home / MULTIDEX_RUNTIME_CAPABILITIES_FILE
    payload = {
        "model": config.local_model,
        "context_window": capabilities.context_window,
    }
    if capabilities.max_prompt_tokens is not None:
        payload["max_prompt_tokens"] = capabilities.max_prompt_tokens
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=codex_home,
        prefix=f".{MULTIDEX_RUNTIME_CAPABILITIES_FILE}.",
        delete=False,
    ) as temporary:
        os.chmod(temporary.name, 0o600)
        json.dump(payload, temporary, separators=(",", ":"))
        temporary.flush()
        os.fsync(temporary.fileno())
        temporary_path = Path(temporary.name)
    os.replace(temporary_path, destination)


def clear_multidex_runtime_capabilities(codex_home: Path) -> None:
    """Discard a stale discovery snapshot after an endpoint lookup failure."""
    with suppress(FileNotFoundError):
        (codex_home / MULTIDEX_RUNTIME_CAPABILITIES_FILE).unlink()
