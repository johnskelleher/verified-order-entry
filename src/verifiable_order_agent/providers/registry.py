"""Configurable model selector & credential registry for all supported providers."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

from verifiable_order_agent.providers.anthropic import AnthropicProvider
from verifiable_order_agent.providers.base import ModelProvider, ProviderConfigError
from verifiable_order_agent.providers.gemini import GeminiProvider
from verifiable_order_agent.providers.mock import MockOrderProvider
from verifiable_order_agent.providers.openai_compatible import OpenAICompatibleProvider

logger = logging.getLogger(__name__)

KEYRING_SERVICE = "verifiable-order-agent-providers"


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    display_name: str
    default_model: str
    models: tuple[str, ...]
    env_var: str
    requires_api_key: bool
    base_url: str = ""

    def to_public_dict(self, *, key_configured: bool) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "default_model": self.default_model,
            "models": list(self.models),
            "env_var": self.env_var,
            "requires_api_key": self.requires_api_key,
            "key_configured": key_configured,
        }


PROVIDER_CATALOG: dict[str, ProviderSpec] = {
    "mock": ProviderSpec(
        provider_id="mock",
        display_name="Mock / Replay (Offline, No Key)",
        default_model="mock-deterministic-v1",
        models=("mock-deterministic-v1", "mock-unsafe-v1"),
        env_var="",
        requires_api_key=False,
    ),
    "openai": ProviderSpec(
        provider_id="openai",
        display_name="OpenAI",
        default_model="gpt-4.1",
        models=("gpt-4.1", "gpt-4.1-mini", "gpt-4o", "o4-mini"),
        env_var="OPENAI_API_KEY",
        requires_api_key=True,
        base_url="https://api.openai.com/v1",
    ),
    "anthropic": ProviderSpec(
        provider_id="anthropic",
        display_name="Anthropic (Claude)",
        default_model="claude-sonnet-4-5",
        models=("claude-sonnet-4-5", "claude-opus-4-1", "claude-3-5-haiku-latest"),
        env_var="ANTHROPIC_API_KEY",
        requires_api_key=True,
        base_url="https://api.anthropic.com/v1",
    ),
    "gemini": ProviderSpec(
        provider_id="gemini",
        display_name="Google Gemini",
        default_model="gemini-2.5-pro",
        models=("gemini-2.5-pro", "gemini-2.5-flash"),
        env_var="GEMINI_API_KEY",
        requires_api_key=True,
        base_url="https://generativelanguage.googleapis.com/v1beta",
    ),
    "grok": ProviderSpec(
        provider_id="grok",
        display_name="SpaceXSI Grok",
        default_model="grok-3",
        models=("grok-3", "grok-3-mini", "grok-2-vision-1212"),
        env_var="XAI_API_KEY",
        requires_api_key=True,
        base_url="https://api.x.ai/v1",
    ),
}


def _default_keyring() -> Any | None:
    try:
        import keyring

        return keyring
    except Exception:  # pragma: no cover
        return None


class ProviderRegistry:
    """Resolves API keys (keychain or env) and instantiates configured providers."""

    def __init__(
        self,
        *,
        keyring_backend: Any | None = None,
        use_system_keyring: bool = False,
        env: dict[str, str] | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        if keyring_backend is not None:
            self._keyring = keyring_backend
        elif use_system_keyring:
            self._keyring = _default_keyring()
        else:
            self._keyring = None
        self._env = env if env is not None else dict(os.environ)
        self._http_client = http_client
        self._ephemeral_keys: dict[str, str] = {}

    def get_spec(self, provider_id: str) -> ProviderSpec:
        key = provider_id.strip().lower()
        if key not in PROVIDER_CATALOG:
            known = ", ".join(sorted(PROVIDER_CATALOG))
            raise ProviderConfigError(f"Unknown provider '{provider_id}'. Expected one of: {known}")
        return PROVIDER_CATALOG[key]

    def resolve_api_key(self, provider_id: str, *, explicit_key: str | None = None) -> str:
        spec = self.get_spec(provider_id)
        if not spec.requires_api_key:
            return ""
        if explicit_key and explicit_key.strip():
            return explicit_key.strip()
        if spec.provider_id in self._ephemeral_keys:
            return self._ephemeral_keys[spec.provider_id]
        if self._keyring is not None:
            try:
                stored = self._keyring.get_password(KEYRING_SERVICE, spec.provider_id)
                if stored and str(stored).strip():
                    return str(stored).strip()
            except Exception:
                logger.debug("Keychain lookup failed for %s", spec.provider_id)
        env_val = self._env.get(spec.env_var, "").strip() if spec.env_var else ""
        return env_val

    def has_api_key(self, provider_id: str) -> bool:
        spec = self.get_spec(provider_id)
        if not spec.requires_api_key:
            return True
        return bool(self.resolve_api_key(provider_id))

    def save_api_key(
        self, provider_id: str, api_key: str, *, persist_in_keychain: bool = True
    ) -> None:
        spec = self.get_spec(provider_id)
        if not spec.requires_api_key:
            raise ProviderConfigError(f"Provider '{spec.provider_id}' does not use an API key.")
        clean = api_key.strip()
        if len(clean) < 12:
            raise ProviderConfigError("API key looks too short (minimum 12 characters).")
        self._ephemeral_keys[spec.provider_id] = clean
        if persist_in_keychain and self._keyring is not None:
            self._keyring.set_password(KEYRING_SERVICE, spec.provider_id, clean)

    def delete_api_key(self, provider_id: str) -> None:
        spec = self.get_spec(provider_id)
        self._ephemeral_keys.pop(spec.provider_id, None)
        if self._keyring is not None:
            try:
                self._keyring.delete_password(KEYRING_SERVICE, spec.provider_id)
            except Exception:
                logger.debug("Keychain delete skipped for %s", spec.provider_id)

    def list_providers(self) -> list[dict[str, Any]]:
        return [
            spec.to_public_dict(key_configured=self.has_api_key(spec.provider_id))
            for spec in PROVIDER_CATALOG.values()
        ]

    def create_provider(
        self,
        provider_id: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
    ) -> ModelProvider:
        spec = self.get_spec(provider_id)
        selected_model = (model or spec.default_model).strip()
        if not selected_model:
            raise ProviderConfigError(f"Model name cannot be empty for provider '{spec.provider_id}'.")

        if spec.provider_id == "mock":
            return MockOrderProvider(model=selected_model)

        resolved_key = self.resolve_api_key(spec.provider_id, explicit_key=api_key)
        if not resolved_key:
            raise ProviderConfigError(
                f"No API key configured for '{spec.display_name}'. "
                f"Set {spec.env_var} or save one via the Model Selector."
            )

        if spec.provider_id in ("openai", "grok"):
            return OpenAICompatibleProvider(
                provider_id=spec.provider_id,
                model=selected_model,
                api_key=resolved_key,
                base_url=spec.base_url,
                client=self._http_client,
            )
        if spec.provider_id == "anthropic":
            return AnthropicProvider(
                model=selected_model,
                api_key=resolved_key,
                base_url=spec.base_url,
                client=self._http_client,
            )
        if spec.provider_id == "gemini":
            return GeminiProvider(
                model=selected_model,
                api_key=resolved_key,
                base_url=spec.base_url,
                client=self._http_client,
            )

        raise ProviderConfigError(f"Unsupported provider '{spec.provider_id}'.")
