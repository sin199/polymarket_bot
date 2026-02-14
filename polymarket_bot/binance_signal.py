from __future__ import annotations

from dataclasses import dataclass
from typing import List

import requests


@dataclass
class DirectionSignal:
    direction: str  # UP or DOWN
    reason: str


class BinanceRangeSignal:
    def __init__(self, symbol: str = "BTCUSDT", interval: str = "15m", lookback: int = 20, timeout: int = 10):
        self._symbol = symbol
        self._interval = interval
        self._lookback = max(5, lookback)
        self._timeout = timeout

    def _fetch_klines(self) -> List[list]:
        resp = requests.get(
            "https://api.binance.com/api/v3/klines",
            params={
                "symbol": self._symbol,
                "interval": self._interval,
                "limit": self._lookback + 3,
            },
            timeout=self._timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def get_direction(self) -> DirectionSignal:
        klines = self._fetch_klines()
        if len(klines) < self._lookback + 2:
            return DirectionSignal(direction="UP", reason="warmup_default_up")

        # Binance last kline may be in-progress; use previous one as latest closed.
        entry = klines[-2]
        ref = klines[-(self._lookback + 2):-2]

        highs = [float(x[2]) for x in ref]
        lows = [float(x[3]) for x in ref]
        r_high = max(highs)
        r_low = min(lows)

        entry_open = float(entry[1])
        entry_high = float(entry[2])
        entry_low = float(entry[3])
        entry_close = float(entry[4])

        long_ok = entry_low <= r_low and entry_close >= r_low
        short_ok = entry_high >= r_high and entry_close <= r_high

        if long_ok and not short_ok:
            return DirectionSignal("UP", f"range_reclaim_low close={entry_close:.2f}")
        if short_ok and not long_ok:
            return DirectionSignal("DOWN", f"range_reject_high close={entry_close:.2f}")

        # Fallback to candle momentum when no clean touch-retest trigger.
        if entry_close >= entry_open:
            return DirectionSignal("UP", f"momentum_fallback green close={entry_close:.2f}")
        return DirectionSignal("DOWN", f"momentum_fallback red close={entry_close:.2f}")
