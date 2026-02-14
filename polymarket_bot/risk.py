from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Position:
    token_id: str
    side: str
    shares: float
    avg_price: float

    @property
    def notional(self) -> float:
        return self.shares * self.avg_price


@dataclass
class RiskDecision:
    allowed: bool
    reason: str
    order_usd: float = 0.0


class RiskManager:
    def __init__(
        self,
        total_capital_usd: float,
        max_order_usd: float,
        max_drawdown_pct: float,
        max_open_positions: int,
    ):
        self._start_capital = total_capital_usd
        self._max_order = max_order_usd
        self._max_dd = max_drawdown_pct / 100.0
        self._max_open_positions = max_open_positions

    def can_open(self, equity: float, open_positions: int) -> RiskDecision:
        drawdown = 0.0 if self._start_capital <= 0 else max(0.0, (self._start_capital - equity) / self._start_capital)
        if drawdown > self._max_dd:
            return RiskDecision(False, f"drawdown_limit {drawdown:.2%}")
        if open_positions >= self._max_open_positions:
            return RiskDecision(False, "max_open_positions")
        order_usd = min(self._max_order, max(0.0, equity))
        if order_usd <= 0:
            return RiskDecision(False, "no_cash")
        return RiskDecision(True, "ok", order_usd)

    @staticmethod
    def hit_stop_loss(position: Position, current_price: float, stop_loss_pct: float) -> bool:
        return current_price <= position.avg_price * (1.0 - stop_loss_pct)

    @staticmethod
    def hit_take_profit(position: Position, current_price: float, take_profit_pct: float) -> bool:
        return current_price >= position.avg_price * (1.0 + take_profit_pct)
