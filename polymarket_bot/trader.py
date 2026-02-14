from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from typing import Dict

from polymarket_bot.config import Settings
from polymarket_bot.market_data import MarketSnapshot

try:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import AssetType, BalanceAllowanceParams, OrderArgs, OrderType
    from py_clob_client.order_builder.constants import BUY, SELL
except Exception:  # pragma: no cover - only for local import failures.
    ClobClient = None  # type: ignore
    AssetType = None  # type: ignore
    BalanceAllowanceParams = None  # type: ignore
    OrderArgs = None  # type: ignore
    OrderType = None  # type: ignore
    BUY = "BUY"  # type: ignore
    SELL = "SELL"  # type: ignore


@dataclass
class ExecResult:
    ok: bool
    message: str
    avg_price: float
    shares: float


@dataclass
class CollateralStatus:
    balance_usd: float
    allowance_usd: float


class Trader:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._log = logging.getLogger(self.__class__.__name__)
        self._client = None
        if not settings.dry_run:
            if ClobClient is None:
                raise RuntimeError("py-clob-client import failed; install requirements first")
            self._client = ClobClient(
                host=settings.polymarket_host,
                chain_id=settings.polymarket_chain_id,
                key=settings.polymarket_private_key,
                signature_type=settings.polymarket_signature_type,
                funder=settings.polymarket_funder,
            )
            creds = self._client.create_or_derive_api_creds()
            self._client.set_api_creds(creds)

    @staticmethod
    def _to_usd(raw: str | int | float) -> float:
        text = str(raw).strip()
        if "." in text:
            return float(text)
        return float(text) / 1_000_000.0

    def get_collateral_status(self) -> CollateralStatus:
        if self._settings.dry_run:
            return CollateralStatus(balance_usd=10**9, allowance_usd=10**9)
        assert self._client is not None and BalanceAllowanceParams is not None and AssetType is not None
        data = self._client.get_balance_allowance(
            BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        )
        balance = self._to_usd(data.get("balance", "0"))
        allowances = data.get("allowances", {}) or {}
        allowance = 0.0
        for raw in allowances.values():
            allowance = max(allowance, self._to_usd(raw))
        return CollateralStatus(balance_usd=balance, allowance_usd=allowance)

    @staticmethod
    def _round_price_up(price: float, tick: float) -> float:
        if tick <= 0:
            return max(0.001, min(0.999, price))
        ticks = math.ceil((price / tick) - 1e-12)
        out = ticks * tick
        return max(0.001, min(0.999, out))

    @staticmethod
    def _round_price_down(price: float, tick: float) -> float:
        if tick <= 0:
            return max(0.001, min(0.999, price))
        ticks = math.floor((price / tick) + 1e-12)
        out = ticks * tick
        return max(0.001, min(0.999, out))

    def buy(self, snap: MarketSnapshot, order_usd: float) -> ExecResult:
        px = max(snap.best_ask or 0.0, snap.price)
        shares = order_usd / px
        if self._settings.dry_run:
            msg = f"DRY BUY token={snap.token_id} side={snap.side} usd={order_usd:.4f} px={px:.4f} shares={shares:.4f}"
            self._log.info(msg)
            return ExecResult(True, msg, avg_price=px, shares=shares)

        assert self._client is not None and OrderArgs is not None
        # Use a FAK taker-style order to avoid lingering open orders in unattended mode.
        limit_px = self._round_price_up(px, snap.tick_size)
        order_args = OrderArgs(token_id=snap.token_id, price=limit_px, size=shares, side=BUY)
        signed = self._client.create_order(order_args)
        posted = self._client.post_order(signed, orderType=OrderType.FAK)
        msg = f"LIVE BUY posted: {posted}"
        self._log.info(msg)
        return ExecResult(True, msg, avg_price=limit_px, shares=shares)

    def sell(self, snap: MarketSnapshot, shares: float) -> ExecResult:
        px = min(snap.best_bid or 1.0, snap.price)
        if self._settings.dry_run:
            msg = f"DRY SELL token={snap.token_id} side={snap.side} px={px:.4f} shares={shares:.4f}"
            self._log.info(msg)
            return ExecResult(True, msg, avg_price=px, shares=shares)

        assert self._client is not None and OrderArgs is not None
        limit_px = self._round_price_down(max(0.001, px), snap.tick_size)
        order_args = OrderArgs(token_id=snap.token_id, price=limit_px, size=shares, side=SELL)
        signed = self._client.create_order(order_args)
        posted = self._client.post_order(signed, orderType=OrderType.FAK)
        msg = f"LIVE SELL posted: {posted}"
        self._log.info(msg)
        return ExecResult(True, msg, avg_price=limit_px, shares=shares)

    def place_take_profit_sell(self, snap: MarketSnapshot, shares: float, target_price: float) -> ExecResult:
        px = self._round_price_down(target_price, snap.tick_size)
        if self._settings.dry_run:
            msg = f"DRY TP SELL token={snap.token_id} side={snap.side} px={px:.4f} shares={shares:.4f}"
            self._log.info(msg)
            return ExecResult(True, msg, avg_price=px, shares=shares)

        assert self._client is not None and OrderArgs is not None
        order_args = OrderArgs(token_id=snap.token_id, price=px, size=shares, side=SELL)
        signed = self._client.create_order(order_args)
        posted = self._client.post_order(signed, orderType=OrderType.GTC)
        msg = f"LIVE TP SELL posted: {posted}"
        self._log.info(msg)
        return ExecResult(True, msg, avg_price=px, shares=shares)
