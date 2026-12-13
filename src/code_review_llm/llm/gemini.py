from __future__ import annotations

import os
import time
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from code_review_llm.domain import CallStatus
from code_review_llm.llm.base import ProviderResponse, compute_usage

_SKIP_SCHEMA_KEYS = frozenset({"$defs", "additionalProperties", "title", "default"})


def _build_gemini_response_schema(schema_cls: type[BaseModel]) -> dict[str, Any]:
    raw = schema_cls.model_json_schema()
    defs = raw.get("$defs", {})

    def _clean(node: Any) -> Any:
        if isinstance(node, list):
            return [_clean(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref_name = str(node["$ref"]).rsplit("/", 1)[-1]
            resolved = _clean(defs.get(ref_name, {}))
            if isinstance(resolved, dict) and "description" in node and "description" not in resolved:
                resolved["description"] = node["description"]
            return resolved
        if "anyOf" in node:
            variants = node["anyOf"]
            non_null = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
            has_null = len(non_null) < len(variants)
            if len(non_null) == 1:
                cleaned = _clean(non_null[0])
                if isinstance(cleaned, dict):
                    if has_null:
                        cleaned["nullable"] = True
                    if "description" in node and "description" not in cleaned:
                        cleaned["description"] = node["description"]
                return cleaned
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in _SKIP_SCHEMA_KEYS:
                continue
            if k == "properties" and isinstance(v, dict):
                out["properties"] = {pk: _clean(pv) for pk, pv in v.items()}
            elif k == "exclusiveMinimum" and isinstance(v, (int, float)):
                out["minimum"] = v + 1 if isinstance(v, int) else v
            elif k == "exclusiveMaximum" and isinstance(v, (int, float)):
                out["maximum"] = v - 1 if isinstance(v, int) else v
            else:
                out[k] = _clean(v)
        return out

    cleaned_root = _clean(raw)
    return cleaned_root if isinstance(cleaned_root, dict) else {}


class GeminiProvider:
    provider_name = "gemini"

    def __init__(self, api_key: str | None = None, client: Any = None) -> None:
        self._api_key = api_key or os.environ.get("GEMINI_API_KEY") or ""
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self._api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        self._client = genai.Client(api_key=self._api_key)
        return self._client

    def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[BaseModel],
        model_name: str = "gemini-2.5-flash",
        temperature: float = 0.1,
        max_output_tokens: int = 4096,
        timeout_seconds: int = 60,
    ) -> ProviderResponse:
        t0 = time.perf_counter()
        try:
            client = self._get_client()
            cfg = types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                response_schema=_build_gemini_response_schema(schema_cls),
                http_options=types.HttpOptions(timeout=max(1000, int(timeout_seconds) * 1000)),
            )
            resp = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=cfg,
            )
        except genai_errors.APIError as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            code = getattr(exc, "code", None)
            if code in (408, 504):
                return ProviderResponse(
                    call_status=CallStatus.TIMEOUT,
                    resolved_model_name=model_name,
                    latency_ms=ms,
                    error_detail=str(exc),
                    retryable=True,
                    provider_name=self.provider_name,
                )
            retryable = code in (429, 500, 502, 503)
            return ProviderResponse(
                call_status=CallStatus.PROVIDER_ERROR,
                resolved_model_name=model_name,
                latency_ms=ms,
                error_detail=str(exc),
                retryable=retryable,
                provider_name=self.provider_name,
            )
        except TimeoutError as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            return ProviderResponse(
                call_status=CallStatus.TIMEOUT,
                resolved_model_name=model_name,
                latency_ms=ms,
                error_detail=str(exc),
                retryable=True,
                provider_name=self.provider_name,
            )
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            return ProviderResponse(
                call_status=CallStatus.PROVIDER_ERROR,
                resolved_model_name=model_name,
                latency_ms=ms,
                error_detail=str(exc),
                retryable=False,
                provider_name=self.provider_name,
            )

        ms = int((time.perf_counter() - t0) * 1000)
        usage = getattr(resp, "usage_metadata", None)
        in_tok, out_tok, u_src = compute_usage(
            getattr(usage, "prompt_token_count", None) if usage else None,
            getattr(usage, "candidates_token_count", None) if usage else None,
        )
        raw_text = getattr(resp, "text", None) or ""
        if not raw_text.strip():
            return ProviderResponse(
                call_status=CallStatus.SCHEMA_ERROR,
                resolved_model_name=model_name,
                raw_text=raw_text,
                input_tokens=in_tok,
                output_tokens=out_tok,
                usage_source=u_src,
                latency_ms=ms,
                error_detail="Empty or safety-refused Gemini response",
                retryable=False,
                provider_name=self.provider_name,
            )
        try:
            parsed = schema_cls.model_validate_json(raw_text)
        except ValidationError as exc:
            return ProviderResponse(
                call_status=CallStatus.SCHEMA_ERROR,
                resolved_model_name=model_name,
                raw_text=raw_text,
                input_tokens=in_tok,
                output_tokens=out_tok,
                usage_source=u_src,
                latency_ms=ms,
                error_detail=f"Schema validation failed: {exc.error_count()} errors",
                retryable=False,
                provider_name=self.provider_name,
            )
        return ProviderResponse(
            call_status=CallStatus.SUCCESS,
            resolved_model_name=getattr(resp, "model_version", None) or model_name,
            parsed=parsed,
            raw_text=raw_text,
            input_tokens=in_tok,
            output_tokens=out_tok,
            usage_source=u_src,
            latency_ms=ms,
            provider_name=self.provider_name,
        )
