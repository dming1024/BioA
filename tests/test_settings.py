from pathlib import Path

from bioa.core.config import Settings


def test_allowed_roots_default_empty():
    s = Settings()
    assert s.allowed_root_list() == []


def test_allowed_roots_from_colon(monkeypatch):
    monkeypatch.setenv("BIOA_ALLOWED_DATA_ROOTS", "/home/user/data:/mnt/data")
    s = Settings()
    assert s.allowed_root_list() == ["/home/user/data", "/mnt/data"]


def test_llm_defaults_disabled():
    s = Settings()
    assert s.llm_provider == "disabled"


def test_paths_are_anchored_at_project_root():
    from bioa.core.config import PROJECT_ROOT
    s = Settings()
    assert Path(s.data_dir) == PROJECT_ROOT / "data"
    assert Path(s.skills_dir) == PROJECT_ROOT / "skills"
    assert s.database_url == f"sqlite:///{PROJECT_ROOT / 'data' / 'bioa.db'}"


def test_llm_enabled_requires_base_url_and_model():
    assert Settings(env="test", llm_provider="openai").llm_enabled is False
    s = Settings(
        env="test",
        llm_provider="openai",
        llm_base_url="https://example.test/v1",
        llm_model="demo-model",
    )
    assert s.llm_enabled is True
    assert s.model_label == "demo-model"
    assert Settings(env="test", llm_provider="disabled").model_label == "规则模式"
