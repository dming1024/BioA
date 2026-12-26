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
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from bioa.agent.progress import (
    emit_progress,
    emit_stream_delta,
    emit_stream_end,
    emit_stream_start,
    emit_usage,
    has_progress_listener,
)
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


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _usage_from_dict(usage: Any) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None
    prompt = _as_int(usage.get("prompt_tokens", usage.get("input_tokens", 0)))
    completion = _as_int(
        usage.get("completion_tokens", usage.get("output_tokens", 0))
    )
    total = _as_int(usage.get("total_tokens"))
    if total == 0:
        total = prompt + completion
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def _emit_usage_from_payload(payload: Any, model: str) -> None:
    if not isinstance(payload, dict):
        return
    usage = _usage_from_dict(payload.get("usage"))
    if usage is None:
        return
    emit_usage(
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        total_tokens=usage["total_tokens"],
        model=model,
    )


def _decode_json_string_prefix(fragment: str) -> str:
    """Decode the longest valid prefix of a JSON string body (no quotes)."""
    out: list[str] = []
    i = 0
    n = len(fragment)
    while i < n:
        ch = fragment[i]
        if ch == '"':
            break
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            break
        nxt = fragment[i + 1]
        simple = {
            '"': '"',
            "\\": "\\",
            "/": "/",
            "b": "\b",
            "f": "\f",
            "n": "\n",
            "r": "\r",
            "t": "\t",
        }
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
            continue
        if nxt == "u":
            if i + 6 > n:
                break
            hex_digits = fragment[i + 2 : i + 6]
            try:
                code = int(hex_digits, 16)
            except ValueError:
                break
            i += 6
            # Combine UTF-16 surrogate pairs emitted by JSON encoders.
            if (
                0xD800 <= code <= 0xDBFF
                and i + 6 <= n
                and fragment[i : i + 2] == "\\u"
            ):
                try:
                    low = int(fragment[i + 2 : i + 6], 16)
                except ValueError:
                    low = 0
                if 0xDC00 <= low <= 0xDFFF:
                    code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                    i += 6
            out.append(chr(code))
            continue
        out.append(nxt)
        i += 2
    return "".join(out)


class _PartialJSONStringExtractor:
    """Incrementally pull one string field out of streamed JSON text.

    Used to surface ``answer``/``summary`` tokens while an OpenAI-compatible
    provider is still streaming a strict-JSON reply or tool-call arguments.
    """

    def __init__(self, keys: tuple[str, ...] = ("answer", "summary")) -> None:
        self._keys = keys
        self._start: int | None = None
        self._emitted = ""

    def update(self, accumulated: str) -> str:
        if self._start is None:
            for key in self._keys:
                match = re.search(rf'"{re.escape(key)}"\s*:\s*"', accumulated)
                if match:
                    self._start = match.end()
                    break
            if self._start is None:
                return ""
        decoded = _decode_json_string_prefix(accumulated[self._start :])
        if not decoded:
            return ""
        if decoded.startswith(self._emitted):
            fresh = decoded[len(self._emitted) :]
            self._emitted = decoded
            return fresh
        return ""


def _iter_stream_lines(resp: Any):
    """Yield decoded lines from a streaming HTTP response or test double."""
    readline = getattr(resp, "readline", None)
    if callable(readline):
        while True:
            line = readline()
            if not line:
                break
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            yield line.rstrip("\r\n")
        return
    data = resp.read()
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    for line in str(data).splitlines():
        yield line


@dataclass(frozen=True)
class OpenAICompatProvider:
    base_url: str
    model: str
    api_key: str = ""
    timeout: float = 60.0

    def _request(self, body: dict[str, Any], *, streaming: bool = False) -> urllib.request.Request:
        url = self.base_url.rstrip("/") + "/chat/completions"
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
        )
        request.add_header("Content-Type", "application/json")
        request.add_header(
            "Accept", "text/event-stream" if streaming else "application/json"
        )
        request.add_header("User-Agent", "bioa/0.2")
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        return request

    def _post(
        self, body: dict[str, Any], *, stream_mode: str = "json"
    ) -> dict[str, Any]:
        emit_progress("llm", "调用模型", detail=f"{self.model}")
        if has_progress_listener():
            emitted = {"any": False}
            try:
                payload = self._post_streaming(
                    body, stream_mode=stream_mode, emitted=emitted
                )
            except LLMError:
                if emitted["any"]:
                    raise
                payload = None
            if payload is not None:
                emit_progress("llm", "模型已返回", detail=f"{self.model}")
                return payload
        payload = self._post_plain(body)
        emit_progress("llm", "模型已返回", detail=f"{self.model}")
        return payload

    def _post_plain(self, body: dict[str, Any]) -> dict[str, Any]:
        request = self._request(body)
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
        _emit_usage_from_payload(payload, self.model)
        return payload

    def _post_streaming(
        self,
        body: dict[str, Any],
        *,
        stream_mode: str,
        emitted: dict[str, bool],
    ) -> dict[str, Any] | None:
        stream_body = dict(body)
        stream_body["stream"] = True
        stream_body["stream_options"] = {"include_usage": True}
        request = self._request(stream_body, streaming=True)
        attempts = 3
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    return self._consume_stream(
                        resp, stream_mode=stream_mode, emitted=emitted
                    )
            except LLMError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                last_exc = exc
                if emitted["any"]:
                    raise LLMError(f"LLM stream interrupted: {exc}") from exc
                if attempt + 1 < attempts:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise LLMError(f"LLM request failed: {exc}") from exc
        if last_exc is not None:
            raise LLMError(f"LLM request failed: {last_exc}") from last_exc
        return None

    def _consume_stream(
        self,
        resp: Any,
        *,
        stream_mode: str,
        emitted: dict[str, bool],
    ) -> dict[str, Any]:
        stream_id = f"stream-{time.monotonic_ns()}"
        started: dict[str, bool] = {"value": False}

        def push(piece: str) -> None:
            if not piece:
                return
            if not started["value"]:
                emit_stream_start(stream_id)
                started["value"] = True
            emit_stream_delta(piece, stream_id)
            emitted["any"] = True

        json_extractor = _PartialJSONStringExtractor()
        content_parts: list[str] = []
        tool_calls: dict[int, dict[str, str]] = {}
        tool_extractors: dict[int, _PartialJSONStringExtractor] = {}
        tool_streamed: set[int] = set()
        last_usage: dict[str, int] | None = None
        non_sse_lines: list[str] = []
        saw_sse = False
        for raw_line in _iter_stream_lines(resp):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(":"):
                continue
            if not line.startswith("data:"):
                non_sse_lines.append(line)
                continue
            saw_sse = True
            data_part = line[5:].strip()
            if not data_part:
                continue
            if data_part == "[DONE]":
                break
            try:
                chunk = json.loads(data_part)
            except json.JSONDecodeError:
                continue
            if not isinstance(chunk, dict):
                continue
            usage = _usage_from_dict(chunk.get("usage"))
            if usage is not None:
                last_usage = usage
            choices = chunk.get("choices") or []
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0] if isinstance(choices[0], dict) else {}
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = choice.get("message")
            if not isinstance(delta, dict):
                continue
            content_delta = delta.get("content")
            if isinstance(content_delta, str) and content_delta:
                content_parts.append(content_delta)
                if stream_mode == "json":
                    piece = json_extractor.update("".join(content_parts))
                    push(piece)
                else:
                    push(content_delta)
            raw_calls = delta.get("tool_calls")
            if isinstance(raw_calls, list):
                for position, item in enumerate(raw_calls):
                    if not isinstance(item, dict):
                        continue
                    index = item.get("index", position)
                    try:
                        index = int(index)
                    except (TypeError, ValueError):
                        index = position
                    entry = tool_calls.setdefault(
                        index,
                        {"id": "", "name": "", "arguments": ""},
                    )
                    if isinstance(item.get("id"), str) and item["id"]:
                        entry["id"] = item["id"]
                    fn = item.get("function")
                    if isinstance(fn, dict):
                        if isinstance(fn.get("name"), str) and fn["name"]:
                            entry["name"] = fn["name"]
                        if isinstance(fn.get("arguments"), str):
                            entry["arguments"] += fn["arguments"]
                    if stream_mode == "tools" and entry["arguments"]:
                        extractor = tool_extractors.setdefault(
                            index, _PartialJSONStringExtractor(("answer",))
                        )
                        piece = extractor.update(entry["arguments"])
                        if piece:
                            tool_streamed.add(index)
                            push(piece)

        if not saw_sse and non_sse_lines:
            # Provider returned a plain JSON payload instead of SSE.
            try:
                payload = json.loads("\n".join(non_sse_lines))
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                _emit_usage_from_payload(payload, self.model)
                try:
                    message = payload["choices"][0]["message"]
                except (KeyError, IndexError, TypeError):
                    message = {}
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str) and content:
                    if stream_mode == "json":
                        piece = _PartialJSONStringExtractor().update(content)
                        push(piece)
                    else:
                        push(content)
                elif isinstance(message, dict):
                    for item in message.get("tool_calls") or []:
                        fn = item.get("function") if isinstance(item, dict) else None
                        args = fn.get("arguments") if isinstance(fn, dict) else None
                        if isinstance(args, str):
                            piece = _PartialJSONStringExtractor(("answer",)).update(args)
                            push(piece)
                if started["value"]:
                    emit_stream_end(stream_id)
                emitted["any"] = emitted["any"] or started["value"]
                return payload

        if started["value"]:
            emit_stream_end(stream_id)

        message: dict[str, Any] = {"role": "assistant"}
        full_content = "".join(content_parts)
        if stream_mode == "json" or not tool_calls:
            message["content"] = full_content if full_content else (
                "" if stream_mode == "json" else None
            )
        else:
            message["content"] = full_content or None
        if tool_calls:
            message["tool_calls"] = [
                {
                    "id": tool_calls[idx]["id"],
                    "type": "function",
                    "function": {
                        "name": tool_calls[idx]["name"],
                        "arguments": tool_calls[idx]["arguments"],
                    },
                }
                for idx in sorted(tool_calls)
            ]
        if last_usage is not None:
            emit_usage(
                prompt_tokens=last_usage["prompt_tokens"],
                completion_tokens=last_usage["completion_tokens"],
                total_tokens=last_usage["total_tokens"],
                model=self.model,
            )
        return {"choices": [{"message": message}], "usage": last_usage or {}}

    def complete_json(self, system: str, user: str) -> str:
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        payload = self._post(body, stream_mode="json")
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
        payload = self._post(body, stream_mode="tools")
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
