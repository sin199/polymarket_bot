from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from statistics import mean, pstdev
from typing import Deque, Dict

from polymarket_bot.market_data import MarketSnapshot


@dataclass
class Signal:
    action: str  # BUY, SELL, HOLD
    reason: str
    edge: float


class StrategyEngine:
    def __init__(
        self,
        momentum_lookback: int,
        meanrev_lookback: int,
        meanrev_z_threshold: float,
        min_edge: float,
    ):
        self._mom_lb = max(3, momentum_lookback)
        self._mr_lb = max(5, meanrev_lookback)
        self._z_thr = max(0.5, meanrev_z_threshold)
        self._min_edge = max(0.001, min_edge)
        self._prices: Dict[str, Deque[float]] = {}

    def _series(self, token_id: str) -> Deque[float]:
        if token_id not in self._prices:
            self._prices[token_id] = deque(maxlen=max(self._mom_lb, self._mr_lb) + 5)
        return self._prices[token_id]

    def update_and_signal(self, snapshot: MarketSnapshot, has_position: bool) -> Signal:
        series = self._series(snapshot.token_id)
        series.append(snapshot.price)

        if len(series) < max(self._mom_lb, self._mr_lb):
            return Signal(action="HOLD", reason="warming_up", edge=0.0)

        mom_prev = list(series)[-self._mom_lb]
        momentum = snapshot.price - mom_prev

        mr_window = list(series)[-self._mr_lb:]
        mr_mean = mean(mr_window)
        sigma = pstdev(mr_window) or 1e-6
        z = (snapshot.price - mr_mean) / sigma

        # Mixed logic:
        # - BUY when momentum is positive and price not extremely overbought.
        # - SELL when momentum turns negative or z-score is strongly stretched.
        edge = abs(momentum)
        if not has_position and momentum > self._min_edge and z < self._z_thr:
            return Signal(action="BUY", reason=f"momentum_up z={z:.2f}", edge=edge)

        if has_position and (momentum < -self._min_edge or z > self._z_thr * 1.5):
            return Signal(action="SELL", reason=f"exit momentum/z z={z:.2f}", edge=edge)

        return Signal(action="HOLD", reason=f"no_edge z={z:.2f}", edge=edge)
