"""Typed configuration loaded from ``config/settings.yaml`` + environment.

* Static values (risk thresholds, stream names, ports) → YAML.
* Secrets (API keys, DB passwords) → environment variables only.

YAML supports ``${VAR:-default}`` interpolation; anything resolved to an empty
string falls back to its default. The :class:`Settings` object is cached via
:func:`get_settings` so the whole app reads one consistent snapshot.
"""

from __future__ import annotations

import os
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_PATTERN = re.compile(r"\$\{(?P<name>[A-Z0-9_]+)(?::-(?P<default>[^}]*))?\}")


# ---------------------------------------------------------------------------
# Sub-configs
# ---------------------------------------------------------------------------


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AppConfig(_Frozen):
    env: str = "dev"
    log_level: str = "INFO"
    json_logs: bool = False
    timezone: str = "UTC"

    @field_validator("env")
    @classmethod
    def _validate_env(cls, v: str) -> str:
        if v not in {"dev", "staging", "prod"}:
            raise ValueError(f"invalid env: {v}")
        return v


class RetryConfig(_Frozen):
    max_attempts: int = 5
    initial_backoff_seconds: float = 0.5
    max_backoff_seconds: float = 30.0


class ConnectorCircuitBreakerConfig(_Frozen):
    failure_threshold: int = 5
    recovery_seconds: float = 60.0


class AlpacaConfig(_Frozen):
    paper: bool = True


class BinanceConfig(_Frozen):
    # Both are simulated. Real money is not an option on purpose.
    environment: Literal["demo", "testnet"] = "demo"
    quote_asset: str = "USDT"


class IOLConfig(_Frozen):
    polling_interval_seconds: float = 5.0


class BrokerConfig(_Frozen):
    primary: str = "alpaca"
    heartbeat_interval_seconds: float = 30.0
    retry: RetryConfig = Field(default_factory=RetryConfig)
    circuit_breaker: ConnectorCircuitBreakerConfig = Field(
        default_factory=ConnectorCircuitBreakerConfig
    )
    alpaca: AlpacaConfig = Field(default_factory=AlpacaConfig)
    binance: BinanceConfig = Field(default_factory=BinanceConfig)
    iol: IOLConfig = Field(default_factory=IOLConfig)


class RedisStreamsConfig(_Frozen):
    market_data: str = "stream:market_data"
    signals: str = "stream:signals"
    orders: str = "stream:orders"
    fills: str = "stream:fills"
    news: str = "stream:news"


class RedisConfig(_Frozen):
    url: str = "redis://localhost:6379/0"
    streams: RedisStreamsConfig = Field(default_factory=RedisStreamsConfig)
    consumer_group: str = "apex"


class PostgresConfig(_Frozen):
    host: str = "localhost"
    port: int = 5432
    db: str = "apex"
    user: str = "apex"
    password: SecretStr = SecretStr("apex")
    pool_min: int = 2
    pool_max: int = 10
    statement_timeout_ms: int = 5000

    def dsn(self) -> str:
        return (
            f"postgresql://{self.user}:{self.password.get_secret_value()}"
            f"@{self.host}:{self.port}/{self.db}"
        )


class DataFeedsConfig(_Frozen):
    symbols: list[str] = Field(default_factory=lambda: ["AAPL"])
    ohlcv_batch_window_ms: int = 100


class RiskRules(_Frozen):
    max_position_size_pct: Decimal = Decimal("0.05")
    max_total_exposure_pct: Decimal = Decimal("0.70")
    max_drawdown_pct: Decimal = Decimal("0.20")
    max_open_positions: int = 3
    max_consecutive_losses: int = 4
    cooldown_after_loss_minutes: int = 15

    @field_validator(
        "max_position_size_pct", "max_total_exposure_pct", "max_drawdown_pct"
    )
    @classmethod
    def _validate_pct(cls, v: Decimal) -> Decimal:
        if not (Decimal("0") < v < Decimal("1")):
            raise ValueError(f"pct must be in (0, 1): got {v}")
        return v

    @field_validator("max_open_positions", "max_consecutive_losses")
    @classmethod
    def _validate_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("must be positive")
        return v


class RiskCircuitBreakerConfig(_Frozen):
    auto_reset: bool = False
    drift_alert_usd: Decimal = Decimal("10.0")


class VarConfig(_Frozen):
    confidence_level: Decimal = Decimal("0.95")
    horizon_days: int = 1


class RiskConfig(_Frozen):
    rules: RiskRules = Field(default_factory=RiskRules)
    circuit_breaker: RiskCircuitBreakerConfig = Field(
        default_factory=RiskCircuitBreakerConfig
    )
    var: VarConfig = Field(default_factory=VarConfig)


class StrategyConfig(_Frozen):
    model_config = ConfigDict(extra="allow", frozen=True)
    enabled: bool = False


class LearningRegimeConfig(_Frozen):
    adx_trending_threshold: Decimal = Decimal("25")
    adx_ranging_threshold: Decimal = Decimal("20")
    atr_volatile_z_threshold: Decimal = Decimal("2.0")
    # The HMM ignores the thresholds above; see learning/regime.py.
    use_hmm: bool = False


class LearningConfig(_Frozen):
    retrain_interval_hours: int = 6
    min_training_samples: int = 500
    oos_accuracy_threshold: Decimal = Decimal("0.55")
    holdout_pct: Decimal = Decimal("0.20")
    regime: LearningRegimeConfig = Field(default_factory=LearningRegimeConfig)


class AIResearchConfig(_Frozen):
    enabled: bool = False
    openai_api_key: SecretStr = SecretStr("")
    fmp_api_key: SecretStr = SecretStr("")
    min_catalyst_score: int = 75
    min_confidence: Decimal = Decimal("0.65")
    openai_model: str = "gpt-4o-mini"
    request_timeout_seconds: float = 20.0
    earnings_provider: str = "fmp"
    news_provider: str = "alpaca"
    # Anthropic key shared by signal filter (and optionally TradingAgents)
    anthropic_api_key: SecretStr = SecretStr("")
    # LLM signal confirmation filter — one call per ENTER signal per day
    # provider: "anthropic" (Claude) or "openai" (Groq/OpenAI-compatible)
    signal_filter_enabled: bool = True
    signal_filter_provider: str = "anthropic"
    signal_filter_model: str = "claude-haiku-4-5-20251001"
    signal_filter_base_url: str = ""   # override for Groq: https://api.groq.com/openai/v1
    signal_filter_timeout_seconds: float = 10.0
    groq_api_key: SecretStr = SecretStr("")
    # TradingAgents (disabled — replaced by signal_filter)
    tradingagents_enabled: bool = False
    tradingagents_deep_model: str = "claude-sonnet-4-6"
    tradingagents_quick_model: str = "claude-haiku-4-5-20251001"
    tradingagents_timeout_seconds: int = 150

    @field_validator("min_catalyst_score")
    @classmethod
    def _validate_score(cls, v: int) -> int:
        if not (0 <= v <= 100):
            raise ValueError("min_catalyst_score must be in [0, 100]")
        return v

    @field_validator("min_confidence")
    @classmethod
    def _validate_confidence(cls, v: Decimal) -> Decimal:
        if not (Decimal("0") <= v <= Decimal("1")):
            raise ValueError("min_confidence must be in [0, 1]")
        return v


class MonitoringConfig(_Frozen):
    prometheus_port: int = 9091
    dashboard_port: int = 8000
    # Binds the dashboard to localhost by default — operators must opt in to
    # exposing it publicly (then front it with a reverse proxy + TLS).
    dashboard_host: str = "127.0.0.1"
    # Bearer token required on /status /positions /orders /signals /news /metrics
    # and /ws. Empty string disables auth (only safe when bound to loopback).
    dashboard_token: SecretStr = SecretStr("")
    reconciler_interval_seconds: int = 60
    # Equity cache freshness inside ExecutionEngine. Tight default prevents
    # stale buying-power drift from landing us on wrong-sized orders.
    account_cache_ttl_seconds: float = 1.0


class TelegramConfig(_Frozen):
    enabled: bool = False
    bot_token: SecretStr = SecretStr("")
    chat_id: str = ""

    @field_validator("chat_id", mode="before")
    @classmethod
    def _coerce_chat_id(cls, v: Any) -> str:
        return str(v) if v else ""


class AlertsConfig(_Frozen):
    on_circuit_breaker: bool = True
    on_reconciler_drift: bool = True
    on_model_degradation: bool = True


class NotificationsConfig(_Frozen):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)


# ---------------------------------------------------------------------------
# Top-level Settings
# ---------------------------------------------------------------------------


class Settings(BaseSettings):
    """Runtime configuration aggregate.

    The YAML file is the source of truth for shape; environment variables can
    override sensitive values (``POSTGRES_PASSWORD``, ``ALPACA_API_KEY`` etc.)
    via interpolation or direct env overrides below.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    app: AppConfig = Field(default_factory=AppConfig)
    broker: BrokerConfig = Field(default_factory=BrokerConfig)
    redis: RedisConfig = Field(default_factory=RedisConfig)
    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    data_feeds: DataFeedsConfig = Field(default_factory=DataFeedsConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    strategies: dict[str, StrategyConfig] = Field(default_factory=dict)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    ai_research: AIResearchConfig = Field(default_factory=AIResearchConfig)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)

    # -- Secrets (env-only) -------------------------------------------------
    alpaca_api_key: SecretStr = SecretStr("")
    alpaca_api_secret: SecretStr = SecretStr("")
    binance_api_key: SecretStr = SecretStr("")
    binance_api_secret: SecretStr = SecretStr("")

    # -- Runtime flags ------------------------------------------------------
    dry_run: bool = False
    kill_switch: bool = False


# ---------------------------------------------------------------------------
# YAML loading
# ---------------------------------------------------------------------------


def _expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR:-default}`` in YAML strings."""
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name = match.group("name")
            default = match.group("default") or ""
            return os.environ.get(name, default)
        return _ENV_PATTERN.sub(replace, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def _coerce_yaml_types(value: Any) -> Any:
    """Post-expansion type coercion for strings that look like bool/int/float."""
    if isinstance(value, dict):
        return {k: _coerce_yaml_types(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_coerce_yaml_types(v) for v in value]
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "false"}:
            return lowered == "true"
        # Try int / float. Don't coerce arbitrary strings — we'd mangle paths.
        try:
            if "." not in value and lowered.lstrip("-").isdigit():
                return int(value)
        except ValueError:
            pass
        try:
            return float(value) if _looks_like_float(value) else value
        except ValueError:
            return value
    return value


def _looks_like_float(value: str) -> bool:
    if value.count(".") != 1:
        return False
    left, right = value.split(".")
    return left.lstrip("-").isdigit() and right.isdigit()


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text()) or {}
    return _coerce_yaml_types(_expand_env(raw))


@lru_cache(maxsize=1)
def get_settings(yaml_path: str | None = None) -> Settings:
    """Return the cached :class:`Settings` singleton.

    The YAML path defaults to ``config/settings.yaml`` next to this module.
    Pass an explicit path in tests if needed. ``APEX_PROFILE`` names a file in
    ``config/profiles`` whose values go on top.
    """
    default_path = Path(__file__).with_name("settings.yaml")
    yaml_data = _load_yaml(Path(yaml_path) if yaml_path else default_path)
    profile = os.environ.get("APEX_PROFILE", "").strip()
    if profile:
        yaml_data = _deep_merge(yaml_data, _load_yaml(_profile_path(profile)))
    return Settings(**yaml_data)


def _profile_path(profile: str) -> Path:
    folder = Path(__file__).with_name("profiles")
    available = {p.stem: p for p in folder.glob("*.yaml")}
    if profile not in available:
        raise ValueError(f"unknown APEX_PROFILE {profile!r}, available: {sorted(available)}")
    return available[profile]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """``override`` on top of ``base``. Lists are replaced, not joined."""
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        merged[key] = (
            _deep_merge(current, value)
            if isinstance(current, dict) and isinstance(value, dict)
            else value
        )
    return merged
