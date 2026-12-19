"""Environment-driven configuration for KiranaCredit micro-lending platform."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DAYS_PER_RETENTION_YEAR = 365


@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    app_version: str = os.getenv("APP_VERSION", "1.0.0")
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    db_path: str = os.getenv("KIRANA_DB_PATH", str(PROJECT_ROOT / "data" / "kirana_credit.db"))
    api_key: str = os.getenv("KIRANA_API_KEY", "dev-local-api-key")
    retention_years: int = int(os.getenv("RETENTION_YEARS", "7"))

    @property
    def retention_days(self) -> int:
        # Enforce minimum 7-year regulatory retention window (2,555+ days).
        return max(7, self.retention_years) * DAYS_PER_RETENTION_YEAR
