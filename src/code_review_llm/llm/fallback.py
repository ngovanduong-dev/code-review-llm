from __future__ import annotations

import os

from pydantic import BaseModel

from code_review_llm.domain import CallStatus
from code_review_llm.llm.base import LLMProvider, ProviderResponse
from code_review_llm.llm.gemini import GeminiProvider
from code_review_llm.llm.openai_compat import OpenAICompatProvider
from code_review_llm.llm.replay import ReplayProvider

DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "replay": "replay-v1",
    "gemini": "gemini-2.5-flash",
    "groq": "llama-3.3-70b-versatile",
    "openrouter": "meta-llama/llama-3.3-70b-instruct:free",
    "cerebras": "llama-3.3-70b",
}

_AUTO_PRIORITY: tuple[tuple[str, str], ...] = (
    ("gemini", "GEMINI_API_KEY"),
    ("groq", "GROQ_API_KEY"),
    ("cerebras", "CEREBRAS_API_KEY"),
    ("openrouter", "OPENROUTER_API_KEY"),
)


class FallbackProvider:
    def __init__(self, entries: list[tuple[LLMProvider, str]]) -> None:
        if not entries:
            raise ValueError("FallbackProvider requires at least one provider entry")
        self._entries = entries
        self.provider_name = entries[0][0].provider_name

    def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[BaseModel],
        model_name: str = "",
        temperature: float = 0.1,
        max_output_tokens: int = 4096,
        timeout_seconds: int = 60,
    ) -> ProviderResponse:
        last_resp: ProviderResponse | None = None
        tried: set[tuple[str, str]] = set()
        for idx, (provider, default_model) in enumerate(self._entries):
            eff_model = (model_name or default_model) if idx == 0 else default_model
            if (
                idx > 0
                and provider.provider_name == "gemini"
                and (provider.provider_name, eff_model) in tried
            ):
                eff_model = "gemini-2.5-flash" if eff_model != "gemini-2.5-flash" else "gemini-3.5-flash-lite"
            tried.add((provider.provider_name, eff_model))
            resp = provider.generate_structured(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_cls=schema_cls,
                model_name=eff_model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                timeout_seconds=timeout_seconds,
            )
            if not resp.provider_name:
                resp = ProviderResponse(
                    call_status=resp.call_status,
                    resolved_model_name=resp.resolved_model_name,
                    parsed=resp.parsed,
                    raw_text=resp.raw_text,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    usage_source=resp.usage_source,
                    latency_ms=resp.latency_ms,
                    error_detail=resp.error_detail,
                    retryable=resp.retryable,
                    provider_name=provider.provider_name,
                )
            if resp.call_status == CallStatus.SUCCESS:
                return resp
            last_resp = resp
        assert last_resp is not None
        return last_resp


def _build_single_provider(name: str) -> LLMProvider:
    low = name.strip().lower()
    if low == "replay":
        return ReplayProvider()
    if low == "gemini":
        return GeminiProvider()
    if low == "groq":
        return OpenAICompatProvider(
            provider_name="groq",
            base_url="https://api.groq.com/openai/v1",
            env_var="GROQ_API_KEY",
        )
    if low == "openrouter":
        return OpenAICompatProvider(
            provider_name="openrouter",
            base_url="https://openrouter.ai/api/v1",
            env_var="OPENROUTER_API_KEY",
        )
    if low == "cerebras":
        return OpenAICompatProvider(
            provider_name="cerebras",
            base_url="https://api.cerebras.ai/v1",
            env_var="CEREBRAS_API_KEY",
        )
    raise ValueError(f"Unknown provider: {name}")


def _auto_entries_for_provider(provider_name: str) -> list[tuple[LLMProvider, str]]:
    if provider_name == "gemini":
        preferred = os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip()
        if preferred == "gemini-3.5-flash-lite":
            models = ("gemini-3.5-flash-lite", "gemini-2.5-flash")
        else:
            models = ("gemini-2.5-flash", "gemini-3.5-flash-lite")
        return [(_build_single_provider("gemini"), m) for m in models]
    return [(_build_single_provider(provider_name), DEFAULT_PROVIDER_MODELS[provider_name])]


def build_provider_from_spec(provider_spec: str) -> LLMProvider | None:
    low = provider_spec.strip().lower()
    if low in ("none", ""):
        return None
    if low == "auto":
        configured = [p for p, env_var in _AUTO_PRIORITY if os.environ.get(env_var, "").strip()]
        if not configured:
            configured = ["gemini", "groq", "cerebras"]
        entries: list[tuple[LLMProvider, str]] = []
        for p in configured:
            entries.extend(_auto_entries_for_provider(p))
        if len(entries) == 1:
            return entries[0][0]
        return FallbackProvider(entries)
    if "," in low:
        parts = [p.strip() for p in low.split(",") if p.strip()]
        if not parts:
            return None
        if len(parts) == 1:
            return _build_single_provider(parts[0])
        return FallbackProvider([(_build_single_provider(p), DEFAULT_PROVIDER_MODELS[p]) for p in parts])
    return _build_single_provider(low)
