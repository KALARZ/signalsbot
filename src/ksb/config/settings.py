"""Configuration: YAML file for settings; secrets from the encrypted file or the environment.

The YAML file holds no secrets and is validated strictly: an unknown key (a
typo) is an error, not a silently ignored line. Decimal values are read from
the YAML text exactly (``0.3`` stays ``0.3``, never a float).

Risk limits come in two layers. ``risk_limits`` are the values in force and can
later be changed from Telegram (Phase 3), but never above ``risk_hard_caps``;
raising a hard cap requires editing this file on the server.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

from ksb.core.enums import Timeframe

Symbol = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,15}/[A-Z0-9]{2,10}$")]
Percent = Annotated[Decimal, Field(gt=0, le=100)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RiskLimits(_Strict):
    """Limits adjustable at runtime, always within ``risk_hard_caps``. Percentages of equity."""

    risk_per_trade_pct: Annotated[Decimal, Field(gt=0, le=5)] = Decimal("1")
    max_open_risk_pct: Annotated[Decimal, Field(gt=0, le=20)] = Decimal("3")
    max_open_positions: Annotated[int, Field(ge=1, le=50)] = 5
    max_notional_pct: Percent = Decimal("30")
    max_asset_exposure_pct: Percent = Decimal("40")
    daily_loss_limit_pct: Annotated[Decimal, Field(gt=0, le=20)] = Decimal("3")
    weekly_loss_limit_pct: Annotated[Decimal, Field(gt=0, le=30)] = Decimal("6")
    max_drawdown_pct: Annotated[Decimal, Field(gt=0, le=50)] = Decimal("15")
    max_entry_slippage_pct: Annotated[Decimal, Field(gt=0, le=2)] = Decimal("0.5")


DEFAULT_HARD_CAPS = RiskLimits(
    risk_per_trade_pct=Decimal("2"),
    max_open_risk_pct=Decimal("6"),
    max_open_positions=10,
    max_notional_pct=Decimal("50"),
    max_asset_exposure_pct=Decimal("60"),
    daily_loss_limit_pct=Decimal("5"),
    weekly_loss_limit_pct=Decimal("10"),
    max_drawdown_pct=Decimal("25"),
    max_entry_slippage_pct=Decimal("1"),
)


class SizingSettings(_Strict):
    """Fixed parameters of the sizing model and of the signal checks (file only)."""

    fee_rate_pct: Annotated[Decimal, Field(ge=0, le=1)] = Decimal("0.1")
    stop_slippage_pct: Annotated[Decimal, Field(ge=0, le=5)] = Decimal("0.5")
    cash_reserve_pct: Annotated[Decimal, Field(ge=0, le=50)] = Decimal("2")
    min_stop_distance_pct: Annotated[Decimal, Field(gt=0, le=50)] = Decimal("0.3")
    max_stop_distance_pct: Annotated[Decimal, Field(gt=0, le=50)] = Decimal("20")
    max_price_drift_fraction: Annotated[Decimal, Field(gt=0, le=1)] = Decimal("0.25")

    @model_validator(mode="after")
    def _check_range(self) -> SizingSettings:
        if self.min_stop_distance_pct >= self.max_stop_distance_pct:
            raise ValueError("min_stop_distance_pct must be below max_stop_distance_pct")
        return self


class SourceSettings(_Strict):
    enabled: bool = False
    max_age_seconds: Annotated[int, Field(ge=5, le=3600)] = 120


MIN_STRATEGY_SECONDS = 3600  # the bot's own strategies: 1h bars or longer


class StrategySettings(_Strict):
    """A strategy allowed to trade. ``symbols``/``timeframes`` default to the whole basket.

    With ``kind`` it is one of the bot's own strategies (``ksb.strategies``): the engine
    computes its signals at every close of a bar of its single timeframe, with ``params``
    (checked against the strategy's own model when the engine starts). Without ``kind``
    its signals come from outside (TradingView, providers, ``ksb signal inject``).
    """

    enabled: bool = False
    sources: list[str] = Field(default_factory=lambda: ["internal"])
    symbols: list[Symbol] | None = None
    timeframes: list[Timeframe] | None = None
    kind: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,40}$")] | None = None
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_kind(self) -> StrategySettings:
        if self.kind is None:
            if self.params:
                raise ValueError("params need a kind")
            return self
        if self.timeframes is None or len(self.timeframes) != 1:
            raise ValueError(f"strategy of kind {self.kind}: list exactly one timeframe")
        if self.timeframes[0].seconds < MIN_STRATEGY_SECONDS:
            # Backtests execute on hourly bars: a shorter timeframe could not be tested.
            raise ValueError(f"strategy of kind {self.kind}: timeframe of at least 1h")
        if "internal" not in self.sources:
            raise ValueError(f"strategy of kind {self.kind}: its signals have source internal")
        return self

    @property
    def timeframe(self) -> Timeframe | None:
        """The timeframe of one of the bot's own strategies."""
        return self.timeframes[0] if self.kind is not None and self.timeframes else None


class ExecutionSettings(_Strict):
    unknown_grace_seconds: Annotated[float, Field(ge=5, le=300)] = 30
    lookup_backoff_initial_seconds: Annotated[float, Field(gt=0, le=10)] = 0.5
    lookup_backoff_max_seconds: Annotated[float, Field(gt=0, le=60)] = 8
    fills_wait_seconds: Annotated[float, Field(ge=0, le=60)] = 10
    order_poll_seconds: Annotated[float, Field(ge=1, le=300)] = 15
    reconcile_seconds: Annotated[float, Field(ge=10, le=3600)] = 60
    signal_poll_seconds: Annotated[float, Field(gt=0, le=60)] = 2
    heartbeat_seconds: Annotated[float, Field(gt=0, le=60)] = 10
    snapshot_seconds: Annotated[float, Field(ge=30, le=3600)] = 300
    stop_limit_buffer_pct: Annotated[Decimal, Field(gt=0, le=10)] = Decimal("1")
    protection_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    exit_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    trail_min_move_pct: Annotated[Decimal, Field(ge=0, le=10)] = Decimal("0.25")
    circuit_breaker_errors: Annotated[int, Field(ge=1, le=100)] = 5
    circuit_breaker_minutes: Annotated[int, Field(ge=1, le=1440)] = 15
    not_found_watch_minutes: Annotated[int, Field(ge=1, le=1440)] = 15
    request_timeout_seconds: Annotated[float, Field(ge=1, le=60)] = 10
    recv_window_ms: Annotated[int, Field(ge=1000, le=60000)] = 5000


class GuardianSettings(_Strict):
    interval_seconds: Annotated[float, Field(ge=5, le=300)] = 30
    engine_heartbeat_timeout_seconds: Annotated[float, Field(ge=30, le=3600)] = 120
    telegram_heartbeat_timeout_seconds: Annotated[float, Field(ge=30, le=3600)] = 120
    db_timeout_seconds: Annotated[float, Field(ge=30, le=3600)] = 120
    snapshot_seconds: Annotated[float, Field(ge=30, le=3600)] = 300


TRADINGVIEW_IPS = ["52.89.214.238", "34.212.75.30", "54.218.53.128", "52.32.178.7"]


class ApiSettings(_Strict):
    enabled: bool = False
    host: str = "127.0.0.1"
    port: Annotated[int, Field(ge=1, le=65535)] = 8080
    max_body_bytes: Annotated[int, Field(ge=512, le=1_048_576)] = 16384
    rate_limit_per_minute_ip: Annotated[int, Field(ge=1, le=10_000)] = 30
    rate_limit_per_minute_source: Annotated[int, Field(ge=1, le=10_000)] = 60
    tradingview_ip_allowlist: list[str] = Field(default_factory=lambda: list(TRADINGVIEW_IPS))
    enforce_tradingview_ip_allowlist: bool = True


class TelegramSettings(_Strict):
    allowed_user_ids: list[int] = Field(default_factory=list)
    # Local time (report_timezone) of the daily report, "HH:MM" in quotes; null: no report.
    daily_report_time: (
        Annotated[str, StringConstraints(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")] | None
    ) = "08:00"


class PaperSettings(_Strict):
    initial_balance: Annotated[Decimal, Field(gt=0)] = Decimal("10000")
    state_path: str = "data/paper_exchange.json"


class CostSettings(_Strict):
    """Costs of the backtests on top of the fee (``sizing.fee_rate_pct``). Percentages."""

    spread_pct: Annotated[Decimal, Field(ge=0, le=2)] = Decimal("0.05")  # whole bid-ask spread
    slippage_pct: Annotated[Decimal, Field(ge=0, le=2)] = Decimal("0.05")  # market orders
    stop_slippage_pct: Annotated[Decimal, Field(ge=0, le=5)] = Decimal("0.2")  # below a stop


class ResearchSettings(_Strict):
    """Historical data, backtests and walk-forward analysis (``ksb data``, ``ksb backtest``)."""

    data_dir: str = "data/candles"
    reports_dir: str = "reports"
    # History of the same coins in another quote (longer and deeper than the USDC pairs);
    # null: the pairs of the basket themselves.
    history_quote: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,10}$")] | None = "USDT"
    download_from: date = date(2017, 8, 1)
    start: date = date(2018, 1, 1)  # the analysis starts here; earlier bars only warm up
    costs: CostSettings = Field(default_factory=CostSettings)
    in_sample_months: Annotated[int, Field(ge=6, le=72)] = 24
    out_of_sample_months: Annotated[int, Field(ge=1, le=24)] = 6
    min_trades: Annotated[int, Field(ge=1, le=10_000)] = 30  # out-of-sample, for a verdict


class Settings(_Strict):
    """Everything that is not a secret."""

    venue: Literal["binance"] = "binance"
    quote_asset: Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,10}$")] = "USDC"
    symbols: Annotated[list[Symbol], Field(min_length=1)]
    timeframes: list[Timeframe] = Field(
        default_factory=lambda: [Timeframe("1h"), Timeframe("4h"), Timeframe("1d")]
    )
    sources: dict[str, SourceSettings] = Field(
        default_factory=lambda: {
            "internal": SourceSettings(enabled=True, max_age_seconds=300),
            "tradingview": SourceSettings(enabled=False, max_age_seconds=120),
        }
    )
    strategies: dict[str, StrategySettings] = Field(default_factory=dict)
    risk_limits: RiskLimits = Field(default_factory=RiskLimits)
    risk_hard_caps: RiskLimits = DEFAULT_HARD_CAPS
    sizing: SizingSettings = Field(default_factory=SizingSettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    guardian: GuardianSettings = Field(default_factory=GuardianSettings)
    api: ApiSettings = Field(default_factory=ApiSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    paper: PaperSettings = Field(default_factory=PaperSettings)
    research: ResearchSettings = Field(default_factory=ResearchSettings)
    report_timezone: str = "Europe/Rome"

    @model_validator(mode="after")
    def _check_consistency(self) -> Settings:
        wrong = [s for s in self.symbols if s.split("/")[1] != self.quote_asset]
        if wrong:
            raise ValueError(f"symbols not quoted in {self.quote_asset}: {wrong}")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("duplicate symbols")
        check_within_caps(self.risk_limits, self.risk_hard_caps)
        for name, strategy in self.strategies.items():
            extra = set(strategy.symbols or []) - set(self.symbols)
            if extra:
                raise ValueError(f"strategy {name}: symbols outside the basket: {sorted(extra)}")
            if strategy.timeframe is not None and strategy.timeframe not in self.timeframes:
                raise ValueError(f"strategy {name}: {strategy.timeframe} is not in timeframes")
        return self

    def strategy(self, name: str) -> StrategySettings | None:
        return self.strategies.get(name)


ADJUSTABLE_LIMITS = tuple(RiskLimits.model_fields)


def check_within_caps(limits: RiskLimits, caps: RiskLimits) -> None:
    """Raise ``ValueError`` if any limit exceeds its hard cap."""
    over = [
        f"{key}={getattr(limits, key)} > {getattr(caps, key)}"
        for key in ADJUSTABLE_LIMITS
        if getattr(limits, key) > getattr(caps, key)
    ]
    if over:
        raise ValueError("risk limits above the hard caps: " + ", ".join(over))


def effective_limits(
    settings: Settings, overrides: Mapping[str, Any]
) -> tuple[RiskLimits, list[str]]:
    """Apply runtime overrides (from /risk) to the file limits, ignoring any above the caps.

    Returns the limits in force and a list of overrides that were ignored, with the reason.
    """
    values = settings.risk_limits.model_dump()
    ignored: list[str] = []
    for key, raw in overrides.items():
        if key not in values:
            ignored.append(f"{key}: unknown limit")
            continue
        try:
            candidate = RiskLimits.model_validate({**values, key: _decimal_or_int(raw)})
            check_within_caps(candidate, settings.risk_hard_caps)
        except ValueError as exc:
            ignored.append(f"{key}: {exc}")
            continue
        values = candidate.model_dump()
    return RiskLimits.model_validate(values), ignored


def limits_hash(limits: RiskLimits, sizing: SizingSettings) -> str:
    """Fingerprint of the risk configuration used for a decision (stored for the audit trail)."""
    payload = {"limits": limits.model_dump(mode="json"), "sizing": sizing.model_dump(mode="json")}
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _decimal_or_int(raw: Any) -> Any:
    if isinstance(raw, float):
        raise ValueError("float values are not accepted: use strings or integers")
    return raw


class _DecimalSafeLoader(yaml.SafeLoader):
    """YAML loader that reads floats as exact ``Decimal`` values."""


def _construct_decimal(loader: yaml.SafeLoader, node: yaml.Node) -> Decimal:
    text = str(loader.construct_scalar(node)).replace("_", "")  # type: ignore[arg-type]
    return Decimal(text)


_DecimalSafeLoader.add_constructor("tag:yaml.org,2002:float", _construct_decimal)


def load_settings(path: str | Path) -> Settings:
    """Read and validate the YAML settings file."""
    with Path(path).open(encoding="utf-8") as handle:
        data = yaml.load(handle, Loader=_DecimalSafeLoader)  # noqa: S506 - safe loader subclass
    if not isinstance(data, dict):
        raise ValueError(f"{path}: the settings file must contain a mapping")
    return Settings.model_validate(data)


class Secrets(_Strict):
    """Secrets: never logged, never written to repo files.

    They come from the unlocked copy of the encrypted secrets file
    (ksb.security.unlocked) or, in development, from environment variables.
    """

    database_url: SecretStr
    binance_api_key: SecretStr | None = None
    binance_api_secret: SecretStr | None = None
    binance_testnet_api_key: SecretStr | None = None
    binance_testnet_api_secret: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    tradingview_webhook_secret: SecretStr | None = None
    provider_secrets: dict[str, SecretStr] = Field(default_factory=dict)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Secrets:
        """Development: environment variables. The keys of the real account are not read
        here: they come only from the encrypted file, which is never in clear on disk."""
        return cls.from_mapping(os.environ if environ is None else environ, live_keys=False)

    @classmethod
    def from_mapping(cls, env: Mapping[str, str], *, live_keys: bool) -> Secrets:
        """The secrets in ``env`` (names as the environment variables of .env.example)."""
        prefix = "KSB_PROVIDER_"
        providers = {
            key[len(prefix) : -len("_SECRET")].lower(): SecretStr(value)
            for key, value in env.items()
            if key.startswith(prefix) and key.endswith("_SECRET") and value
        }

        def get(name: str) -> SecretStr | None:
            value = env.get(name)
            return SecretStr(value) if value else None

        url = env.get("KSB_DATABASE_URL")
        if not url:
            raise ValueError("KSB_DATABASE_URL is not set")
        return cls(
            database_url=SecretStr(url),
            binance_api_key=get("KSB_BINANCE_API_KEY") if live_keys else None,
            binance_api_secret=get("KSB_BINANCE_API_SECRET") if live_keys else None,
            binance_testnet_api_key=get("KSB_BINANCE_TESTNET_API_KEY"),
            binance_testnet_api_secret=get("KSB_BINANCE_TESTNET_API_SECRET"),
            telegram_bot_token=get("KSB_TELEGRAM_BOT_TOKEN"),
            tradingview_webhook_secret=get("KSB_TRADINGVIEW_WEBHOOK_SECRET"),
            provider_secrets=providers,
        )

    def secret_values(self) -> list[str]:
        """Every secret value, for the log redaction filter."""
        values = [
            item.get_secret_value()
            for item in (
                self.binance_api_key,
                self.binance_api_secret,
                self.binance_testnet_api_key,
                self.binance_testnet_api_secret,
                self.telegram_bot_token,
                self.tradingview_webhook_secret,
            )
            if item is not None
        ]
        values.extend(item.get_secret_value() for item in self.provider_secrets.values())
        password = _url_password(self.database_url.get_secret_value())
        if password:
            values.append(password)
        return [value for value in values if len(value) >= 4]


def _url_password(url: str) -> str | None:
    from sqlalchemy.engine import make_url

    try:
        return make_url(url).password
    except Exception:  # a malformed URL fails later, with a clear error, when connecting
        return None
