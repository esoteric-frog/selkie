"""Application configuration loaded from environment variables and .env."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


UNREADABLE_ENV = "Selkie could not read the .env file. Make sure it is a UTF-8 text file that you can open, then start Selkie again."


LLMProvider = Literal[
    "none",
    "openai_compatible",
    "claude_cli",
    "codex_cli",
    "agy_cli",
    "anthropic",
    "openai",
    "gemini",
]


class Settings(BaseSettings):
    """Runtime settings for Selkie."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8-sig",
        extra="ignore",
    )

    db_path: Path = Path("data/selkie.db")
    data_dir: Path = Path("data")
    llm_provider: LLMProvider = "none"
    llm_provider_problem: str | None = None
    cli_timeout_seconds: int = 120
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    gemini_api_key: str | None = None
    llm_model: str | None = None
    custom_api_key: str | None = None
    llm_base_url: str | None = None
    ors_api_key: str | None = None
    gmail_credentials_path: Path = Path("data/gmail_credentials.json")
    gmail_token_path: Path = Path("data/gmail_token.json")

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        # A blank terminal setting means nothing. A blank .env line still clears a value.
        env_settings.env_vars = {
            name: value for name, value in env_settings.env_vars.items() if (value or "").strip()
        }
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    @field_validator("cli_timeout_seconds", mode="before")
    @classmethod
    def _unusable_timeout_uses_default(cls, value: Any) -> int:
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            seconds = 0
        return seconds if 0 < seconds <= 86400 else cls.model_fields["cli_timeout_seconds"].default

    @model_validator(mode="before")
    @classmethod
    def _unknown_provider_turns_ai_off(cls, data: Any) -> Any:
        # An empty line means the default.
        data = {name: value for name, value in data.items() if not (isinstance(value, str) and not value.strip())}
        if "llm_provider" in data and data["llm_provider"] not in get_args(LLMProvider):
            data["llm_provider_problem"] = (
                f"AI is off. LLM_PROVIDER in .env is not a known choice: '{data['llm_provider']}'. "
                "Pick one in Settings and save."
            )
            data["llm_provider"] = "none"
        return data


def env_files(data_dir: Path) -> list[Path]:
    """Every .env file that applies. Saves go to the last one."""
    files = [Path(str(Settings.model_config["env_file"]))]
    if data_dir.is_absolute():
        # Saves go beside an absolute data folder, so read that file too.
        files.append(data_dir.parent / ".env")
    return files


def is_readable_env(path: Path) -> bool:
    try:
        if path.exists():
            path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False
    return True


def get_settings() -> Settings:
    """Return a freshly loaded Settings instance."""
    app_env = env_files(Path("data"))[0]
    settings = Settings(_env_file=app_env if is_readable_env(app_env) else None)
    files = env_files(settings.data_dir)
    readable = [path for path in files if is_readable_env(path)]
    if len(files) > 1:
        settings = Settings(_env_file=tuple(readable))
    if readable != files:
        settings.llm_provider = "none"
        settings.llm_provider_problem = f"AI is off. {UNREADABLE_ENV}"
    return settings
