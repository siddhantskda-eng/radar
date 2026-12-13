"""Typed configuration: config.yaml, overridden by RADAR_-prefixed env vars.

Secrets (API keys, passwords, the link-signing secret) are loaded separately by
`Secrets` from .env or the environment, and are never part of `Settings`, so they
cannot leak into the DB, logs or emails by serializing the config.
"""

from __future__ import annotations

import os
import re
from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from radar.enums import DigestFrequency, EventType, Weekday

DEFAULT_CONFIG_PATH = Path("config.yaml")
CONFIG_PATH_ENV = "RADAR_CONFIG"


def config_path() -> Path:
    """The config file in use: $RADAR_CONFIG, else ./config.yaml."""
    return Path(os.environ.get(CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH))


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScheduleConfig(_Section):
    tick_minutes: int = Field(5, ge=1, le=60)
    high_priority_hours: float = Field(6, gt=0)
    default_hours: float = Field(24, gt=0)
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        return _check_timezone(v)


class Weights(_Section):
    """Event type weights, 0 (ignore) to 3 (critical)."""

    feature: int = Field(3, ge=0, le=3)
    partnership: int = Field(3, ge=0, le=3)
    pricing: int = Field(3, ge=0, le=3)
    campaign: int = Field(2, ge=0, le=3)
    expansion: int = Field(2, ge=0, le=3)
    funding: int = Field(1, ge=0, le=3)
    hiring: int = Field(1, ge=0, le=3)
    other: int = Field(0, ge=0, le=3)

    def for_type(self, event_type: EventType) -> int:
        return int(getattr(self, event_type.value))


class ScoringConfig(_Section):
    type: float = Field(0.35, ge=0)
    overlap: float = Field(0.35, ge=0)
    credibility: float = Field(0.10, ge=0)
    priority: float = Field(0.10, ge=0)
    novelty: float = Field(0.10, ge=0)
    rescore_days: int = Field(30, ge=1)

    @model_validator(mode="after")
    def _sums_to_one(self) -> ScoringConfig:
        total = self.type + self.overlap + self.credibility + self.priority + self.novelty
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"scoring weights must sum to 1.0, got {total:.4f}")
        return self


class AlertsConfig(_Section):
    instant_threshold: int = Field(70, ge=0, le=100)
    digest_floor: int = Field(30, ge=0, le=100)
    daily_cap: int = Field(5, ge=0)
    instant_max_age_hours: int = Field(48, ge=1)

    @model_validator(mode="after")
    def _floor_below_threshold(self) -> AlertsConfig:
        if self.digest_floor >= self.instant_threshold:
            raise ValueError("alerts.digest_floor must be below alerts.instant_threshold")
        return self


class DigestConfig(_Section):
    frequency: DigestFrequency = DigestFrequency.WEEKLY
    day: Weekday = Weekday.MON
    time: str = "08:00"
    send_empty: bool = False

    @field_validator("time")
    @classmethod
    def _valid_time(cls, v: str) -> str:
        if not re.fullmatch(r"\d{2}:\d{2}", v):
            raise ValueError("digest.time must be HH:MM")
        time.fromisoformat(v)  # raises on 25:00 and similar
        return v


class BaselineConfig(_Section):
    catch_up_days: int = Field(30, ge=0)


class DetectConfig(_Section):
    min_chars: int = Field(40, ge=0)
    ignore_patterns: list[str] = Field(
        default_factory=lambda: [r"©\s*\d{4}", r"\b\d{1,3}(,\d{3})+\s+(customers|users)\b"]
    )

    @field_validator("ignore_patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid ignore pattern {pattern!r}: {exc}") from exc
        return v


class ClusterConfig(_Section):
    window_days: int = Field(14, ge=1)
    similarity: float = Field(0.85, gt=0, le=1)
    similarity_with_entity: float = Field(0.78, gt=0, le=1)
    compatible_types: list[EventType] = Field(
        default_factory=lambda: [EventType.FEATURE, EventType.CAMPAIGN, EventType.PARTNERSHIP]
    )


class ModelsConfig(_Section):
    """OpenAI model IDs. Left empty on purpose: confirm current IDs at build time."""

    small: str | None = None
    balanced: str | None = None
    embedding: str | None = None


class TokenPrice(_Section):
    """USD per 1M tokens. `cached_input` defaults to the input price when not given."""

    input: float = Field(ge=0)
    output: float = Field(0, ge=0)
    cached_input: float | None = Field(None, ge=0)


class LimitsConfig(_Section):
    max_usd_per_run: float = Field(2, ge=0)
    max_usd_per_month: float = Field(25, ge=0)
    concurrency: int = Field(8, ge=1)
    per_host_rps: float = Field(1, gt=0)
    max_competitors: int = Field(10, ge=1)


class FetchConfig(_Section):
    js_hosts: list[str] = Field(default_factory=list)
    user_agent: str = "RadarBot/1.0 (+https://github.com/<you>/radar)"


class DiscoveryConfig(_Section):
    max_tool_calls: int = Field(10, ge=0, le=30)  # per competitor, for the agent
    max_proposals: int = Field(15, ge=1, le=50)
    sitemap_urls: int = Field(500, ge=0)


class NewsConfig(_Section):
    """Google News RSS search settings for the news source discovery adds."""

    language: str = "en-US"
    country: str = "US"
    days: int = Field(7, ge=1, le=30)

    @field_validator("language")
    @classmethod
    def _language(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", v):
            raise ValueError("news.language must look like en-US or en")
        return v

    @field_validator("country")
    @classmethod
    def _country(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Z]{2}", v):
            raise ValueError("news.country must be a two-letter code such as US")
        return v


class RetentionConfig(_Section):
    snapshot_days: int = Field(90, ge=1)
    event_days: int = Field(730, ge=1)


class SenderConfig(_Section):
    name: str = "Radar"
    contact: str = ""
    postal_address: str = ""


class SmtpConfig(_Section):
    host: str = ""
    port: int = Field(587, ge=1, le=65535)
    username: str = ""
    starttls: bool = True


class EmailConfig(_Section):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    transport: Literal["smtp", "resend"] = "smtp"
    from_address: str = Field("alerts@your-domain.com", alias="from")
    sender: SenderConfig = Field(default_factory=SenderConfig)
    public_base_url: str = "http://localhost:8600"
    ui_url: str = "http://localhost:8501"  # the web UI, for links in system emails
    dkim_selector: str | None = None
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)

    @field_validator("from_address")
    @classmethod
    def _looks_like_email(cls, v: str) -> str:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v):
            raise ValueError(f"email.from is not an email address: {v!r}")
        return v

    @field_validator("public_base_url", "ui_url")
    @classmethod
    def _http_url(cls, v: str, info: ValidationInfo) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError(f"email.{info.field_name} must start with http:// or https://")
        return v.rstrip("/")

    @property
    def sender_domain(self) -> str:
        return self.from_address.rsplit("@", 1)[1].lower()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RADAR_",
        env_nested_delimiter="__",
        extra="forbid",
    )

    data_dir: Path = Path("data")
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    weights: Weights = Field(default_factory=Weights)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    baseline: BaselineConfig = Field(default_factory=BaselineConfig)
    detect: DetectConfig = Field(default_factory=DetectConfig)
    cluster: ClusterConfig = Field(default_factory=ClusterConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    prices_usd_per_1m_tokens: dict[str, TokenPrice] = Field(default_factory=dict)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    fetch: FetchConfig = Field(default_factory=FetchConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    news: NewsConfig = Field(default_factory=NewsConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    email: EmailConfig = Field(default_factory=lambda: EmailConfig.model_validate({}))

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Highest priority first: explicit arguments, then RADAR_* env vars, then the YAML file.
        yaml_source = YamlConfigSettingsSource(settings_cls, yaml_file=config_path())
        return (init_settings, env_settings, yaml_source)

    # Derived paths under data_dir.
    @property
    def db_path(self) -> Path:
        return self.data_dir / "radar.db"

    @property
    def profile_path(self) -> Path:
        return self.data_dir / "profile.md"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"


class Secrets(BaseSettings):
    """Secrets from .env or the environment. Unprefixed, matching .env.example."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: SecretStr | None = None
    link_secret: SecretStr | None = None
    smtp_password: SecretStr | None = None
    resend_api_key: SecretStr | None = None
    imap_password: SecretStr | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v


def _check_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown time zone {name!r}; use an IANA name such as UTC") from exc
    return name
