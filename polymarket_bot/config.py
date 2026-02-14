from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
from typing import List

import yaml
from dotenv import load_dotenv


@dataclass
class MarketConfig:
    name: str
    url: str
    side: str = "YES"
    enabled: bool = True


@dataclass
class Settings:
    dry_run: bool
    poll_seconds: int

    polymarket_host: str
    polymarket_chain_id: int
    polymarket_private_key: str
    polymarket_funder: str | None
    polymarket_signature_type: int

    total_capital_usd: float
    max_order_usd: float
    max_drawdown_pct: float
    allow_add: bool
    allow_stop_loss: bool
    allow_hedge: bool
    stop_loss_pct: float
    take_profit_pct: float
    max_open_positions: int

    momentum_lookback: int
    meanrev_lookback: int
    meanrev_z_threshold: float
    min_edge: float
    auto_btc_5m: bool
    binance_range_lookback: int
    open_entry_window_seconds: int
    auto_max_hold_seconds: int

    telegram_bot_token: str
    telegram_chat_id: str

    markets: List[MarketConfig]



def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "y", "on"}


def load_settings(project_root: Path) -> Settings:
    load_dotenv(project_root / ".env")

    cfg_path = project_root / "config.yaml"
    if not cfg_path.exists():
        raise FileNotFoundError(f"Missing config file: {cfg_path}")

    with cfg_path.open("r", encoding="utf-8") as f:
        raw_cfg = yaml.safe_load(f) or {}

    markets = [MarketConfig(**m) for m in raw_cfg.get("markets", []) if m.get("enabled", True)]

    settings = Settings(
        dry_run=_env_bool("DRY_RUN", True),
        poll_seconds=int(os.getenv("POLL_SECONDS", "60")),
        polymarket_host=os.getenv("POLYMARKET_HOST", "https://clob.polymarket.com"),
        polymarket_chain_id=int(os.getenv("POLYMARKET_CHAIN_ID", "137")),
        polymarket_private_key=os.getenv("POLYMARKET_PRIVATE_KEY", "").strip(),
        polymarket_funder=os.getenv("POLYMARKET_FUNDER", "").strip() or None,
        polymarket_signature_type=int(os.getenv("POLYMARKET_SIGNATURE_TYPE", "0")),
        total_capital_usd=float(os.getenv("TOTAL_CAPITAL_USD", "10")),
        max_order_usd=float(os.getenv("MAX_ORDER_USD", "0.5")),
        max_drawdown_pct=float(os.getenv("MAX_DRAWDOWN_PCT", "100")),
        allow_add=_env_bool("ALLOW_ADD", True),
        allow_stop_loss=_env_bool("ALLOW_STOP_LOSS", True),
        allow_hedge=_env_bool("ALLOW_HEDGE", True),
        stop_loss_pct=float(os.getenv("STOP_LOSS_PCT", "0.08")),
        take_profit_pct=float(os.getenv("TAKE_PROFIT_PCT", "0.12")),
        max_open_positions=int(os.getenv("MAX_OPEN_POSITIONS", "5")),
        momentum_lookback=int(os.getenv("MOMENTUM_LOOKBACK", "8")),
        meanrev_lookback=int(os.getenv("MEANREV_LOOKBACK", "20")),
        meanrev_z_threshold=float(os.getenv("MEANREV_Z_THRESHOLD", "1.2")),
        min_edge=float(os.getenv("MIN_EDGE", "0.015")),
        auto_btc_5m=_env_bool("AUTO_BTC_5M", True),
        binance_range_lookback=int(os.getenv("BINANCE_RANGE_LOOKBACK", "20")),
        open_entry_window_seconds=int(os.getenv("OPEN_ENTRY_WINDOW_SECONDS", "120")),
        auto_max_hold_seconds=int(os.getenv("AUTO_MAX_HOLD_SECONDS", "240")),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        markets=markets,
    )

    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required in .env")

    if not settings.dry_run and not settings.polymarket_private_key:
        raise ValueError("POLYMARKET_PRIVATE_KEY is required when DRY_RUN=false")
    if not settings.auto_btc_5m and not settings.markets:
        raise ValueError("No enabled markets in config.yaml")

    return settings
