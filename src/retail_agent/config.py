from pathlib import Path

from pydantic import AliasChoices, Field, PositiveInt, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(f"Missing or invalid environment variables: {', '.join(missing)}")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    google_cloud_project: str
    google_api_key: SecretStr
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    # The SDK's current name first; LANGFUSE_HOST is its older one.
    langfuse_base_url: str | None = Field(
        default=None, validation_alias=AliasChoices("LANGFUSE_BASE_URL", "LANGFUSE_HOST")
    )
    data_dir: Path = Path("data")
    query_max_bytes: PositiveInt = 10_000_000_000
    query_timeout_s: float = Field(default=120.0, ge=10, le=600)
    result_max_chars: PositiveInt = 100_000
    result_max_rows: PositiveInt = 2_000
    gemini_model: str = "gemini-4-hydrogen"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"
    agent_max_model_calls: PositiveInt = 30
    agent_max_queries: PositiveInt = 20
    agent_timeout_s: float = Field(default=900.0, gt=0, le=7200)
    agent_max_saved_reports: PositiveInt = 5
    model_timeout_s: float = Field(default=300.0, ge=60)
    # Attempts count the first call, so 2 means one retry after a network or provider error.
    model_attempts: PositiveInt = 2
    # Thinking counts toward this limit too.
    model_max_output_tokens: PositiveInt = 65_536
    report_max_title_chars: PositiveInt = 200
    report_max_body_chars: PositiveInt = 100_000
    report_max_listed: PositiveInt = 200
    deletion_max_shown: PositiveInt = 20

    @property
    def secrets(self) -> tuple[str, ...]:
        """Values that must never appear in a log, a trace or a message to the model."""
        return (self.google_cloud_project, self.google_api_key.get_secret_value())

    @property
    def langfuse_keys(self) -> tuple[str, str] | None:
        """The public and secret key of a Langfuse to send traces to, when both are set."""
        if self.langfuse_public_key and self.langfuse_secret_key:
            return self.langfuse_public_key, self.langfuse_secret_key.get_secret_value()
        return None


def load_settings(env_file: str | None = ".env") -> Settings:
    try:
        # pydantic-settings fills the fields from the environment at runtime.
        return Settings(_env_file=env_file)  # pyright: ignore[reportCallIssue]
    except ValidationError as error:
        names = [str(item["loc"][0]).upper() for item in error.errors()]
        raise ConfigError(names) from None
