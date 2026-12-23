"""Configurable LLM/vision provider abstraction with India data-residency guard."""
from __future__ import annotations

import base64
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import get_settings

log = logging.getLogger(__name__)

INDIA_BEDROCK_REGION_PREFIX = "ap-south"


class ProviderError(RuntimeError):
    pass


class ResidencyError(ProviderError):
    pass


@dataclass
class LLMResponse:
    text: str
    provider: str
    model: str
    latency_ms: int = 0
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderInfo:
    name: str
    model: str
    processing_region: str
    data_residency: str
    available: bool
    reason: str = ""


class LLMProvider(ABC):
    name: str = "base"

    @abstractmethod
    def info(self) -> ProviderInfo:
        ...

    @abstractmethod
    def generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[bytes] | None = None,
        json_mode: bool = False,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        ...

    @property
    def available(self) -> bool:
        return self.info().available


class NoneProvider(LLMProvider):
    name = "none"

    def info(self) -> ProviderInfo:
        return ProviderInfo("none", "none", "local", "no external AI calls", True, "LLM disabled")

    def generate(self, prompt: str, **_: Any) -> LLMResponse:
        raise ProviderError("No LLM provider configured")


class OllamaProvider(LLMProvider):
    """Local/Ollama-compatible provider. Operator must host it in India / on-prem."""

    name = "local"

    def __init__(self, base_url: str, model: str, timeout: int):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            "local",
            self.model,
            "operator-configured (must be on-prem / India-hosted)",
            "stays within operator infrastructure",
            True,
        )

    def generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[bytes] | None = None,
        json_mode: bool = False,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        message: dict[str, Any] = {"role": "user", "content": prompt}
        if images:
            message["images"] = [base64.b64encode(img).decode("ascii") for img in images]
        messages.append(message)
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if json_mode:
            payload["format"] = "json"
        start = time.time()
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(f"{self.base_url}/api/chat", json=payload)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            raise ProviderError(f"Local LLM call failed: {exc}") from exc
        text = (data.get("message") or {}).get("content", "")
        return LLMResponse(
            text=text,
            provider="local",
            model=payload["model"],
            latency_ms=int((time.time() - start) * 1000),
            usage={"eval_count": data.get("eval_count"), "prompt_eval_count": data.get("prompt_eval_count")},
        )


class OpenAICompatibleProvider(LLMProvider):
    """Any OpenAI-compatible endpoint (vLLM/TGI) hosted inside India."""

    name = "openai_compatible"

    def __init__(self, base_url: str, model: str, api_key: str, timeout: int):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            "openai_compatible",
            self.model,
            "operator-configured (must be India-hosted)",
            "stays within operator infrastructure",
            True,
        )

    def generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[bytes] | None = None,
        json_mode: bool = False,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        content: Any = prompt
        if images:
            parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for img in images:
                b64 = base64.b64encode(img).decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
            content = parts
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        start = time.time()
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(f"{self.base_url}/v1/chat/completions", json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            raise ProviderError(f"OpenAI-compatible LLM call failed: {exc}") from exc
        text = data["choices"][0]["message"]["content"]
        return LLMResponse(
            text=text,
            provider="openai_compatible",
            model=payload["model"],
            latency_ms=int((time.time() - start) * 1000),
            usage=data.get("usage") or {},
        )


class BedrockProvider(LLMProvider):
    """Amazon Bedrock in an India region (ap-south-1 Mumbai / ap-south-2 Hyderabad)."""

    name = "bedrock"

    def __init__(self, region: str, model: str, timeout: int):
        self.region = region
        self.model = model
        self.timeout = timeout

    def info(self) -> ProviderInfo:
        in_india = self.region.startswith(INDIA_BEDROCK_REGION_PREFIX)
        if not in_india:
            return ProviderInfo(
                "bedrock",
                self.model,
                self.region,
                "NOT in India",
                False,
                f"Bedrock region '{self.region}' is outside India; configure ap-south-1",
            )
        try:
            import boto3  # type: ignore  # noqa: F401
            available, reason = True, ""
        except Exception:
            available, reason = False, "boto3 is not installed"
        return ProviderInfo(
            "bedrock",
            self.model,
            self.region,
            "India (AWS ap-south region)",
            available,
            reason,
        )

    def generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[bytes] | None = None,
        json_mode: bool = False,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        info = self.info()
        if not info.available:
            raise ProviderError(info.reason or "Bedrock unavailable")
        try:
            import boto3
        except Exception as exc:  # pragma: no cover
            raise ProviderError("boto3 is not installed") from exc
        client = boto3.client("bedrock-runtime", region_name=self.region)
        content: list[dict[str, Any]] = [{"text": prompt}]
        for img in images or []:
            fmt = "png"
            if img.startswith(b"\xff\xd8\xff"):
                fmt = "jpeg"
            content.append({"image": {"format": fmt, "source": {"bytes": img}}})
        messages = [{"role": "user", "content": content}]
        kwargs: dict[str, Any] = {
            "modelId": model or self.model,
            "messages": messages,
            "inferenceConfig": {"temperature": temperature, "maxTokens": max_tokens},
        }
        if system:
            kwargs["system"] = [{"text": system}]
        start = time.time()
        try:
            resp = client.converse(**kwargs)
        except Exception as exc:
            raise ProviderError(f"Bedrock call failed: {exc}") from exc
        parts = resp.get("output", {}).get("message", {}).get("content", [])
        text = "".join(p.get("text", "") for p in parts)
        return LLMResponse(
            text=text,
            provider="bedrock",
            model=kwargs["modelId"],
            latency_ms=int((time.time() - start) * 1000),
            usage=resp.get("usage") or {},
        )


class AnthropicProvider(LLMProvider):
    """Anthropic global API. Blocked by default because processing is outside India."""

    name = "anthropic"

    def __init__(self, api_key: str, model: str, timeout: int, allow_non_india: bool):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.allow_non_india = allow_non_india

    def info(self) -> ProviderInfo:
        if not self.allow_non_india:
            return ProviderInfo(
                "anthropic",
                self.model,
                "global (not verified India-only)",
                "OUTSIDE INDIA",
                False,
                "Blocked by data-residency policy. Use local/bedrock ap-south or set ALLOW_NON_INDIA_AI=true explicitly.",
            )
        if not self.api_key:
            return ProviderInfo("anthropic", self.model, "global", "OUTSIDE INDIA", False, "Missing ANTHROPIC_API_KEY")
        return ProviderInfo("anthropic", self.model, "global", "OUTSIDE INDIA (explicitly allowed)", True)

    def generate(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[bytes] | None = None,
        json_mode: bool = False,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        info = self.info()
        if not info.available:
            raise ResidencyError(info.reason)
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for img in images or []:
            media_type = "image/jpeg" if img.startswith(b"\xff\xd8\xff") else "image/png"
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64.b64encode(img).decode("ascii"),
                    },
                }
            )
        payload: dict[str, Any] = {
            "model": model or self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": "user", "content": content}],
        }
        if system:
            payload["system"] = system
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        start = time.time()
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post("https://api.anthropic.com/v1/messages", json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            raise ProviderError(f"Anthropic call failed: {exc}") from exc
        text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        return LLMResponse(
            text=text,
            provider="anthropic",
            model=payload["model"],
            latency_ms=int((time.time() - start) * 1000),
            usage=data.get("usage") or {},
        )


def build_provider(settings=None) -> LLMProvider:
    settings = settings or get_settings()
    provider = settings.llm_provider
    if provider == "local":
        return OllamaProvider(settings.llm_base_url, settings.llm_model, settings.llm_timeout_seconds)
    if provider == "openai_compatible":
        return OpenAICompatibleProvider(
            settings.llm_base_url, settings.llm_model, settings.llm_api_key, settings.llm_timeout_seconds
        )
    if provider == "bedrock":
        return BedrockProvider(settings.bedrock_region, settings.bedrock_model, settings.llm_timeout_seconds)
    if provider == "anthropic":
        return AnthropicProvider(
            settings.anthropic_api_key,
            settings.anthropic_model,
            settings.llm_timeout_seconds,
            settings.allow_non_india_ai,
        )
    return NoneProvider()


def safe_generate(provider: LLMProvider | None, prompt: str, **kwargs: Any) -> LLMResponse | None:
    if provider is None or not provider.available:
        return None
    try:
        return provider.generate(prompt, **kwargs)
    except ProviderError as exc:
        log.warning("LLM provider call failed: %s", exc)
        return None


def parse_json_response(text: str) -> Any:
    """Extract JSON from an LLM response, tolerating code fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
    start = min([i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0], default=-1)
    if start > 0:
        cleaned = cleaned[start:]
    return json.loads(cleaned)
