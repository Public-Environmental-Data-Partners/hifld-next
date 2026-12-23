"""Resource budgets for a feature-server process, including concurrent queries."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class QuerySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FEATURE_SERVER_")

    query_concurrency: int = Field(default=1, ge=1)
    query_memory_mib: int = Field(default=256, ge=1)
    query_spill_mib: int = Field(default=256, ge=1)
