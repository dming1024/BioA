"""LLM provider abstraction for planning, tool calling and structured JSON.

Only an OpenAI-compatible chat endpoint is supported (OpenAI, DeepSeek,
ollama's OpenAI shim). The transport uses the standard library so no extra
dependency is required. A disabled/absent provider is represented by ``None``
from :func:`get_llm_provider`; callers fall back to deterministic rules.

Two calling styles are supported:
- ``complete_with_tools`` — native OpenAI-compatible function/tool calling
  (preferred for skill selection and argument extraction).
- ``complete_json`` — legacy strict-JSON completion (used for interpretation
  and as a fallback for providers that do not support tool calling).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from bioa.core.config import Settings, get_settings


class LLMError(RuntimeError):
    """Raised when an LLM call fails for any reason (transport, HTTP, shape)."""


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str = ""


@dataclass(frozen=True)
class ToolResponse:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMProvider(Protocol):
    def complete_json(self, system: str, user: str) -> str:
        """Return the raw assistant message content (expected to be JSON)."""
        ...

    def complete_with_tools(
        self,
        system: str,
        user: str,
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
    ) -> ToolResponse:
        """Call the model with native tool/function definitions."""
        ...


@dataclass(frozen=True)
class DisabledProvider:
    """Explicitly-unavailable provider. Always raises so callers can degrade."""

    def complete_json(self, system: str, user: str) -> str:
        raise LLMError("LLM provider is disabled")

    def complete_with_tools(
        self,
        system: str,
        user: str,
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
    ) -> ToolResponse:
        raise LLMError("LLM provider is disabled")


@dataclass(frozen=True)
class OpenAICompatProvider:
    base_url: str
    model: str
    api_key: str = ""
    timeout: float = 60.0

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        from bioa.agent.progress import emit_progress

        emit_progress("llm", "调用模型", detail=f"{self.model}")
        url = self.base_url.rstrip("/") + "/chat/completions"
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", "bioa/0.2")
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        attempts = 3
        last_exc: Exception | None = None
        payload: Any = None
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise LLMError(f"LLM request failed: {exc}") from exc
        if last_exc is not None and payload is None:
            raise LLMError(f"LLM request failed: {last_exc}") from last_exc
        if not isinstance(payload, dict):
            raise LLMError("malformed LLM response: payload is not an object")
        emit_progress("llm", "模型已返回", detail=f"{self.model}")
        return payload

    def complete_json(self, system: str, user: str) -> str:
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        payload = self._post(body)
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"malformed LLM response: {exc}") from exc
        if not isinstance(content, str):
            raise LLMError(
                f"malformed LLM response: content is not a string ({type(content).__name__})"
            )
        return content

    def complete_with_tools(
        self,
        system: str,
        user: str,
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
    ) -> ToolResponse:
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "tools": tools,
            "tool_choice": tool_choice,
        }
        payload = self._post(body)
        try:
            message = payload["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"malformed LLM response: {exc}") from exc
        if not isinstance(message, dict):
            raise LLMError("malformed LLM response: message is not an object")

        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise LLMError(
                f"malformed LLM response: content is not a string ({type(content).__name__})"
            )

        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise LLMError("malformed LLM response: tool_calls is not a list")
        calls: list[ToolCall] = []
        for item in raw_calls:
            if not isinstance(item, dict):
                raise LLMError("malformed LLM response: tool call is not an object")
            fn = item.get("function")
            if not isinstance(fn, dict):
                raise LLMError("malformed LLM response: tool call missing function")
            name = fn.get("name")
            if not isinstance(name, str) or not name.strip():
                raise LLMError("malformed LLM response: tool call missing name")
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, str):
                text = raw_args.strip() or "{}"
                try:
                    args = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise LLMError(
                        f"malformed LLM tool call arguments for {name!r}: {exc}"
                    ) from exc
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                raise LLMError(
                    f"malformed LLM tool call arguments for {name!r}: "
                    f"expected JSON string or object"
                )
            if not isinstance(args, dict):
                raise LLMError(
                    f"malformed LLM tool call arguments for {name!r}: not an object"
                )
            calls.append(
                ToolCall(
                    name=name.strip(),
                    arguments=args,
                    call_id=str(item.get("id") or ""),
                )
            )

        if content is None and not calls:
            raise LLMError("malformed LLM response: no content and no tool_calls")
        return ToolResponse(content=content, tool_calls=calls)


def get_llm_provider(
    settings: Settings | None = None,
) -> LLMProvider | None:
    """Return a provider, or ``None`` when LLM use is disabled/misconfigured."""
    settings = settings or get_settings()
    kind = settings.llm_provider.lower()
    if kind in ("openai", "deepseek", "ollama"):
        if settings.llm_base_url and settings.llm_model:
            return OpenAICompatProvider(
                base_url=settings.llm_base_url,
                model=settings.llm_model,
                api_key=settings.llm_api_key,
                timeout=settings.llm_timeout_sec,
            )
    return None
