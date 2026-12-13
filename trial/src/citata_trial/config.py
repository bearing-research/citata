"""Settings, all from the environment (put secrets in .env, which git ignores)."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

# The testers' day, for the daily limit and the default as_of (TRIAL_TZ, an IANA zone name).
TZ = ZoneInfo(os.environ.get("TRIAL_TZ") or "Asia/Shanghai")


class ConfigError(RuntimeError):
    """A setting is missing or malformed."""


def _today() -> dt.date:
    return dt.datetime.now(TZ).date()


@dataclass(frozen=True)
class Settings:
    trial_dsn: str = ""  # the trial app's own database (testers, questions, judgements)
    kb_dsn: str = ""  # the citata database, read only through citata
    as_of: dt.date | None = None  # the day answers are given for; None: today in TZ
    model: str = ""  # the model's name at the provider, e.g. a Qwen model
    model_base_url: str = ""  # an OpenAI-compatible endpoint
    model_api_key: str = field(default="", repr=False)
    daily_limit: int = 30  # 问答 questions per tester per day
    citata_cmd: str = "citata"  # the citata command, which runs the MCP server
    secure_cookies: bool = True  # False only for local development over http
    base_url: str = "http://localhost:8000"  # where invite links point

    @property
    def day(self) -> dt.date:
        return self.as_of or _today()


def from_env() -> Settings:
    e = os.environ
    as_of = e.get("TRIAL_AS_OF")
    try:
        return Settings(
            trial_dsn=e.get("TRIAL_DSN", ""),
            kb_dsn=e.get("CITATA_DSN", ""),
            as_of=dt.date.fromisoformat(as_of) if as_of else None,
            model=e.get("TRIAL_MODEL", ""),
            model_base_url=e.get("TRIAL_MODEL_BASE_URL", ""),
            model_api_key=e.get("TRIAL_MODEL_API_KEY", ""),
            daily_limit=int(e.get("TRIAL_DAILY_LIMIT", "30")),
            citata_cmd=e.get("TRIAL_CITATA_CMD", "citata"),
            secure_cookies=e.get("TRIAL_SECURE_COOKIES", "1").lower() not in ("0", "false", "no"),
            base_url=e.get("TRIAL_BASE_URL", "http://localhost:8000").rstrip("/"),
        )
    except ValueError as err:
        raise ConfigError(f"bad setting: {err}") from err
