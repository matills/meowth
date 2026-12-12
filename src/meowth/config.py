"""Typed configuration loaded from environment variables / .env."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from meowth.models import TradingMode


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runtime
    trading_mode: TradingMode = TradingMode.PAPER
    log_level: str = "INFO"

    # Storage
    duckdb_path: Path = Path("data/meowth.duckdb")
    parquet_backup_dir: Path = Path("backups/parquet")

    # Solana RPC / WS
    solana_rpc_url: str = "https://api.mainnet-beta.solana.com"
    solana_ws_url: str = "wss://api.mainnet-beta.solana.com"

    # Market data & quotes
    jupiter_api_url: str = "https://lite-api.jup.ag/swap/v1"
    dexscreener_api_url: str = "https://api.dexscreener.com"
    rugcheck_api_url: str = "https://api.rugcheck.xyz"
    rugcheck_enabled: bool = True
    rugcheck_max_score: int = Field(default=2000, ge=0)
    birdeye_api_key: SecretStr | None = None

    # Scout deterministic filters & smart wallets
    scout_max_top10_pct: float = Field(default=0.35, gt=0.0, le=1.0)
    scout_max_bundle_pct: float = Field(default=0.20, gt=0.0, le=1.0)
    scout_max_wash_ratio: float = Field(default=15.0, gt=0.0)
    smart_wallets_csv: str = ""

    # Multi-asset optional market adapters
    ccxt_exchange_id: str = "binance"
    alpaca_api_key: SecretStr | None = None
    alpaca_secret_key: SecretStr | None = None
    alpaca_paper: bool = True
    alpaca_data_url: str = "https://data.alpaca.markets"
    alpaca_trading_url: str = "https://paper-api.alpaca.markets"

    # Telegram alerts & kill switch
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    # LLM Analyst, Supervisor & Social Pulse
    llm_provider: str = "none"
    llm_model: str = ""
    llm_api_key: SecretStr | None = None
    llm_daily_budget_usd: float = Field(default=1.0, ge=0.0)
    llm_input_cost_per_1m_usd: float = Field(default=0.10, ge=0.0)
    llm_output_cost_per_1m_usd: float = Field(default=0.40, ge=0.0)
    pulse_interval_minutes: int = Field(default=60, ge=5)

    # Paper account
    paper_initial_capital_sol: float = Field(default=10.0, gt=0.0)
    paper_extra_slippage_bps: int = Field(default=50, ge=0)
    paper_priority_fee_lamports: int = Field(default=5000, ge=0)

    # Deterministic risk limits, TP ladder, cooldowns & kill switches
    risk_max_position_pct: float = Field(default=0.02, gt=0.0, le=1.0)
    risk_max_open_positions: int = Field(default=5, ge=1)
    risk_max_total_exposure_pct: float = Field(default=0.30, gt=0.0, le=1.0)
    risk_stop_loss_pct: float = Field(default=0.20, gt=0.0, lt=1.0)
    risk_take_profit_partial_pct: float = Field(default=0.50, gt=0.0)
    risk_tp1_pct: float = Field(default=1.00, gt=0.0)
    risk_tp1_sell_fraction: float = Field(default=0.50, gt=0.0, lt=1.0)
    risk_tp2_pct: float = Field(default=2.00, gt=0.0)
    risk_tp2_sell_fraction: float = Field(default=0.50, gt=0.0, lt=1.0)
    risk_trailing_stop_pct: float = Field(default=0.25, gt=0.0, lt=1.0)
    risk_max_hold_hours: int = Field(default=24, ge=1)
    risk_min_liquidity_usd: float = Field(default=50_000.0, ge=0.0)
    risk_min_token_age_minutes: int = Field(default=60, ge=0)
    risk_max_price_impact_pct: float = Field(default=0.02, gt=0.0, lt=1.0)
    risk_max_daily_loss_pct: float = Field(default=0.05, gt=0.0, lt=1.0)
    risk_max_drawdown_pct: float = Field(default=0.20, gt=0.0, lt=1.0)
    risk_stale_data_seconds: int = Field(default=60, ge=5)
    risk_max_entries_per_hour: int = Field(default=3, ge=1)
    risk_max_entries_per_day: int = Field(default=6, ge=1)
    risk_token_cooldown_hours: int = Field(default=24, ge=0)

    # On-chain post-entry tripwires
    tripwire_dev_sell_pct: float = Field(default=0.20, gt=0.0, lt=1.0)
    tripwire_dev_min_share: float = Field(default=0.005, ge=0.0, lt=1.0)
    tripwire_top10_peel_pct: float = Field(default=0.25, gt=0.0, lt=1.0)
    tripwire_top10_emptied_count: int = Field(default=3, ge=1)
    tripwire_lp_drop_pct: float = Field(default=0.30, gt=0.0, lt=1.0)
    tripwire_poll_seconds: int = Field(default=20, ge=5)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def smart_wallets(self) -> list[str]:
        return [w.strip() for w in self.smart_wallets_csv.split(",") if w.strip()]

    @property
    def alpaca_enabled(self) -> bool:
        return bool(self.alpaca_api_key and self.alpaca_secret_key)
