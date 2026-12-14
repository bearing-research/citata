"""Settings, all from the environment (put secrets in .env, which git ignores)."""

from __future__ import annotations

import datetime as dt
import math
import os
import tomllib
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from citata_trial import i18n


class ConfigError(RuntimeError):
    """A setting is missing or malformed."""


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as err:
        raise ConfigError(f"bad setting TRIAL_TZ={name!r}: not an IANA time zone name") from err


# The testers' day, for the daily limit and the default as_of (TRIAL_TZ, an IANA zone name).
TZ = _zone(os.environ.get("TRIAL_TZ") or "Asia/Shanghai")


@dataclass(frozen=True)
class Site:
    """What a deployment says to its model and its testers, from a TOML file named by TRIAL_SITE (kept with the
    deployment, not in this repository). A field left out (None) falls back to the app's language's default
    (i18n.SITE_DEFAULTS); starters have no default."""

    instructions: str | None = None  # the model's system prompt
    answer_now: str | None = None  # added to it for an answer's last model calls, when the tools are withdrawn
    starters: tuple[str, ...] = ()  # example questions on the home page
    ask_label: str | None = None
    question_placeholder: str | None = None  # 搜条文: the question box
    search_placeholder: str | None = None  # 搜条文: the search words box
    where_placeholder: str | None = None  # 没找到: where the answer is
    warning: str | None = None  # under every form
    footer: str | None = None

    def get(self, name: str, lang: str) -> str:
        value = getattr(self, name)
        return value if value is not None else i18n.SITE_DEFAULTS[lang][name]


def _lang(value: str) -> str:
    if value not in ("auto", *i18n.LANGS):
        raise ConfigError(f"TRIAL_LANG must be auto, {' or '.join(i18n.LANGS)}, not {value!r}")
    return value


def load_site(path: str | Path) -> Site:
    """A Site from a TOML file; keys left out keep their defaults, unknown keys are refused."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"cannot read TRIAL_SITE {path}: {err}") from err
    known = {f.name: f.type for f in fields(Site)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ConfigError(f"unknown keys in {path}: {', '.join(unknown)}")
    for key, value in data.items():
        ok = (
            isinstance(value, list) and all(isinstance(v, str) for v in value)
            if key == "starters"
            else isinstance(value, str)
        )
        if not ok:
            raise ConfigError(f"{key} in {path} must be {'a list of strings' if key == 'starters' else 'a string'}")
    if "instructions" in data and not data["instructions"].strip():
        raise ConfigError(f"instructions in {path} is empty")
    if "starters" in data:
        data["starters"] = tuple(data["starters"])
    return Site(**data)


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
    # False for models that refuse a forced tool call (tool_choice "required"), such as Claude Sonnet and Opus 5.5
    # through Anthropic's OpenAI-compatible endpoint: the answer tool is then offered with tool_choice "auto"
    forced_tool_choice: bool = True
    # USD per million input and output tokens (TRIAL_MODEL_PRICE "2,10"); None: Pydantic AI's own price list
    # (genai-prices), which knows the large providers' models but not every model at every provider
    model_price: tuple[Decimal, Decimal] | None = None
    daily_limit: int = 30  # 问答 questions per tester per day
    # the most tokens one model reply may have (sent as max_tokens): a provider's default can be short enough to cut
    # an answer with many citations. 0: none sent, the provider's default applies. A reasoning model's thinking counts
    # against it: deepseek-v4.1-flash once ran to 13,728 tokens, and was cut at 8192 before it wrote its answer
    max_tokens: int = 32768
    # model calls one answer may make (a bound on cost and on loops); the last three are kept for answering (an
    # answer and its two retries), without the knowledge base's tools, so a question that needs much reading still
    # gets an answer from what was read
    max_model_calls: int = 20
    max_running: int = 4  # answers running at once, all testers together; the rest wait their turn
    shutdown_grace: float = 60.0  # seconds a stopping app gives running answers to finish before it cancels them
    db_pool: int = 20  # connections per database (trial, citata) the app keeps for pages and searches; running
    # answers have their own, one per database each, and each one's tool server opens one more to citata
    citata_cmd: str = "citata"  # the citata command, which runs the MCP server
    secure_cookies: bool = True  # False only for local development over http
    base_url: str = "http://localhost:8000"  # where invite links point
    site: Site = field(default_factory=Site)  # the prompt and the pages' wording (TRIAL_SITE)
    lang: str = "auto"  # zh, en, or auto: Chinese when every corpus is Chinese (TRIAL_LANG)

    @property
    def day(self) -> dt.date:
        return self.as_of or _today()


def _positive(name: str, value: str) -> int:
    n = int(value)
    if n < 1:
        raise ValueError(f"{name} must be at least 1: {value!r}")
    return n


def _at_least(least: int, name: str, value: str) -> int:
    n = int(value)
    if n < least:
        raise ValueError(f"{name} must be at least {least}: {value!r}")
    return n


def _count(name: str, value: str) -> int:
    n = int(value)
    if n < 0:
        raise ValueError(f"{name} must be 0 or more: {value!r}")
    return n


def _seconds(name: str, value: str) -> float:
    n = float(value)
    if not math.isfinite(n) or n < 0:
        raise ValueError(f"{name} must be a number of seconds, 0 or more: {value!r}")
    return n


def _price(value: str) -> tuple[Decimal, Decimal] | None:
    if not value.strip():
        return None
    parts = value.split(",")
    try:
        prices = tuple(Decimal(x.strip()) for x in parts)
    except InvalidOperation:
        prices = ()
    if len(prices) != 2 or any(not x.is_finite() or x < 0 for x in prices):
        raise ValueError(f"TRIAL_MODEL_PRICE must be two prices, input,output (USD per million tokens): {value!r}")
    return prices[0], prices[1]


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
            forced_tool_choice=e.get("TRIAL_MODEL_FORCED_TOOL_CHOICE", "1").lower() not in ("0", "false", "no"),
            model_price=_price(e.get("TRIAL_MODEL_PRICE", "")),
            daily_limit=int(e.get("TRIAL_DAILY_LIMIT", "30")),
            max_tokens=_count("TRIAL_MODEL_MAX_TOKENS", e.get("TRIAL_MODEL_MAX_TOKENS", "32768")),
            max_model_calls=_at_least(4, "TRIAL_MAX_MODEL_CALLS", e.get("TRIAL_MAX_MODEL_CALLS", "20")),
            max_running=_positive("TRIAL_MAX_RUNNING", e.get("TRIAL_MAX_RUNNING", "4")),
            db_pool=_positive("TRIAL_DB_POOL", e.get("TRIAL_DB_POOL", "20")),
            shutdown_grace=_seconds("TRIAL_SHUTDOWN_GRACE", e.get("TRIAL_SHUTDOWN_GRACE", "60")),
            citata_cmd=e.get("TRIAL_CITATA_CMD", "citata"),
            secure_cookies=e.get("TRIAL_SECURE_COOKIES", "1").lower() not in ("0", "false", "no"),
            base_url=e.get("TRIAL_BASE_URL", "http://localhost:8000").rstrip("/"),
            site=load_site(e["TRIAL_SITE"]) if e.get("TRIAL_SITE") else Site(),
            lang=_lang(e.get("TRIAL_LANG") or "auto"),
        )
    except ValueError as err:
        raise ConfigError(f"bad setting: {err}") from err
