"""Runtime configuration for BioA.

All relative paths are resolved against the BioA project root (the directory
that contains ``bioa/`` and ``skills/``) instead of the current working
directory.  That is what makes the installed ``BioA`` command safe to launch
from anywhere.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _env_files() -> tuple[str, ...]:
    """Load ``<BioA>/.env`` regardless of where BioA was started from."""
    return (str(PROJECT_ROOT / ".env"),)


def _resolve_under_root(value: str) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return str(path.resolve())


def _normalize_database_url(url: str) -> str:
    """Anchor relative SQLite URLs at the BioA root, not the caller's cwd."""
    if not url.startswith("sqlite:///"):
        return url
    raw_path = url[len("sqlite:///") :]
    if raw_path.startswith(":memory:") or raw_path.startswith("file:"):
        return url
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return "sqlite:///" + str(path.resolve())


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BIOA_", env_file=_env_files(), extra="ignore"
    )

    env: str = "dev"
    database_url: str = "sqlite:///data/bioa.db"
    data_dir: str = "data"
    skills_dir: str = "skills"
    community_skills_dir: str = "data/community_skills"
    # Optional compatibility override; normal data roots are confirmed in chat.
    allowed_data_roots: str = ""
    llm_provider: str = "disabled"  # ollama | openai | deepseek | disabled
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_timeout_sec: float = 60.0
    log_level: str = "INFO"
    # Output location: "project" writes user-facing results into
    # <data_root>/<results_dirname>; "app" keeps the legacy installation
    # workspace layout.
    output_mode: str = "project"
    results_dirname: str = "BioA_results"
    # Optional explicit output directory (absolute or relative to data_root);
    # overrides <data_root>/<results_dirname> when set.
    output_dir: str = ""
    # Environment / package management
    pkg_backend: str = "auto"  # auto | conda | rscript
    auto_install_r_packages: bool = True
    env_root: str = "envs"  # Mamba-managed per-profile analysis environments
    analysis_env_backend: str = "auto"  # auto | legacy | mamba
    analysis_env_autocreate: bool = True
    # Background job orchestration: bounded global concurrency + optional
    # admission guard (0 disables the memory threshold check).
    max_concurrent_jobs: int = 2
    min_free_memory_mb: int = 0
    # TUI preferences
    ui_theme: str = "dark"  # dark | light

    @model_validator(mode="after")
    def _anchor_paths(self) -> "Settings":
        self.data_dir = _resolve_under_root(self.data_dir)
        self.skills_dir = _resolve_under_root(self.skills_dir)
        self.community_skills_dir = _resolve_under_root(self.community_skills_dir)
        self.env_root = _resolve_under_root(self.env_root)
        self.database_url = _normalize_database_url(self.database_url)
        return self

    def allowed_root_list(self) -> list[str]:
        return [p for p in self.allowed_data_roots.split(":") if p]

    @property
    def llm_enabled(self) -> bool:
        return self.llm_provider.lower() in ("openai", "deepseek", "ollama") and bool(
            self.llm_base_url and self.llm_model
        )

    @property
    def model_label(self) -> str:
        if self.llm_enabled:
            return self.llm_model
        return "规则模式"


@lru_cache
def get_settings() -> Settings:
    return Settings()
