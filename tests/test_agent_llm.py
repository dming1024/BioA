import json

import pytest

from bioa.agent.llm import (
    DisabledProvider,
    LLMError,
    OpenAICompatProvider,
    get_llm_provider,
)
from bioa.core.config import Settings


def test_disabled_provider_always_raises():
    with pytest.raises(LLMError):
        DisabledProvider().complete_json("system", "user")


def test_disabled_settings_yield_no_provider():
    assert get_llm_provider(Settings(env="test", llm_provider="disabled")) is None


def test_provider_requires_base_url_and_model():
    assert get_llm_provider(Settings(env="test", llm_provider="openai")) is None
    settings = Settings(
        env="test",
        llm_provider="openai",
        llm_base_url="http://llm.local/v1",
        llm_model="deepseek-chat",
        llm_api_key="secret",
        llm_timeout_sec=12.5,
    )
    provider = get_llm_provider(settings)
    assert isinstance(provider, OpenAICompatProvider)
    assert provider.timeout == 12.5


def test_timeout_defaults_to_60():
    assert Settings(env="test").llm_timeout_sec == 60.0


def test_openai_compat_request_shape(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": "{\"skill\": null}"}}]}
            ).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = req.data
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    provider = OpenAICompatProvider(
        base_url="http://llm.local/v1/", model="m", api_key="k", timeout=5
    )
    out = provider.complete_json("SYS", "USR")

    assert out == '{"skill": null}'
    assert captured["url"] == "http://llm.local/v1/chat/completions"
    assert captured["timeout"] == 5
    body = json.loads(captured["body"])
    assert body["model"] == "m"
    assert body["temperature"] == 0
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["messages"][1] == {"role": "user", "content": "USR"}
    assert captured["headers"]["authorization"] == "Bearer k"


def test_openai_compat_wraps_transport_errors(monkeypatch):
    import urllib.error

    def fake_urlopen(req, timeout=None):
        raise urllib.error.URLError("boom")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    provider = OpenAICompatProvider(base_url="http://x/v1", model="m", api_key="")
    with pytest.raises(LLMError):
        provider.complete_json("s", "u")


def test_openai_compat_wraps_malformed_shape(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"unexpected": True}).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: FakeResponse())
    provider = OpenAICompatProvider(base_url="http://x/v1", model="m", api_key="")
    with pytest.raises(LLMError):
        provider.complete_json("s", "u")


def test_openai_compat_rejects_null_content(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": None}}]}).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: FakeResponse())
    provider = OpenAICompatProvider(base_url="http://x/v1", model="m", api_key="")
    with pytest.raises(LLMError):
        provider.complete_json("s", "u")


def test_openai_compat_omits_auth_header_when_api_key_empty(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": "{}"}}]}
            ).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    provider = OpenAICompatProvider(base_url="http://x/v1", model="m", api_key="")
    out = provider.complete_json("s", "u")

    assert out == "{}"
    assert "authorization" not in captured["headers"]
