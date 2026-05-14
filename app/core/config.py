from functools import lru_cache
import os

from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/app_db"


class Settings(BaseSettings):
    app_name: str = "DataFlow API"
    app_version: str = "0.1.0"
    debug: bool = False
    database_url: str = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)

    model_config = SettingsConfigDict(env_file=".env", env_prefix="DATAFLOW_")


@lru_cache
def get_settings() -> Settings:
    return Settings()
