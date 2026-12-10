"""Settings: secrets/URLs from environment (.env), behaviour from config.yaml."""
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FRONTDESK_", env_file=".env", extra="ignore")
    env: str = "dev"
    database_url: str = "sqlite:///data/dev.db"
    key_file: str = "secrets/master.key"
    jwt_secret_file: str = "secrets/jwt.secret"
    cookie_secure: bool = False
    session_minutes: int = 480
    max_upload_mb: int = 5
    max_zip_mb: int = 50
    max_bulk_files: int = 50
    public_rate_per_min: int = 30
    config_file: str = "config.yaml"
    scheduler: bool = True

    def path(self, p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else ROOT / q

    @property
    def yaml(self) -> dict:
        return yaml.safe_load(self.path(self.config_file).read_text())

    def validate_for_run(self) -> None:
        if self.env == "production" and self.database_url.startswith("sqlite"):
            raise RuntimeError("Production needs Postgres. Set FRONTDESK_DATABASE_URL.")
        if self.env == "production" and not self.cookie_secure:
            raise RuntimeError("Production needs FRONTDESK_COOKIE_SECURE=true (HTTPS).")


@lru_cache
def get_settings() -> Settings:
    return Settings()


def cfg(section: str) -> dict:
    return get_settings().yaml[section]
