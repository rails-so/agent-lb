from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings

from app.core.config.settings_defaults import _default_home_dir

DEFAULT_OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"


class OpenRouterSettingsFields(BaseSettings):
    openrouter_credits_url: str = DEFAULT_OPENROUTER_CREDITS_URL
    openrouter_balance_alert_enabled: bool = False
    openrouter_balance_alert_interval_seconds: float = Field(default=900.0, gt=0)
    openrouter_balance_alert_low_usd: float = Field(default=10.0, ge=0.0)
    openrouter_balance_alert_critical_usd: float = Field(default=2.0, ge=0.0)
    openrouter_balance_alert_exhausted_usd: float = Field(default=0.0, ge=0.0)
    openrouter_balance_alert_target: str = ""
    openrouter_balance_alert_critical_target: str = ""
    openrouter_balance_alert_state_path: Path = Field(
        default_factory=lambda: _default_home_dir() / "openrouter-balance-alert-state.json"
    )
