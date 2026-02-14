from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from typing import Any, Dict, List
from urllib.parse import urlparse

import requests


@dataclass
class MarketSnapshot:
    market_name: str
    slug: str
    token_id: str
    side: str
    price: float
    best_bid: float
    best_ask: float
    tick_size: float
    active: bool
    closed: bool
    accepting_orders: bool


class GammaClient:
    def __init__(self, timeout: int = 15):
        self._timeout = timeout

    @staticmethod
    def slug_from_url(url: str) -> str:
        path = urlparse(url).path.strip("/")
        parts = path.split("/")
        if len(parts) >= 2 and parts[0] == "event":
            return parts[1]
        return parts[-1]

    @staticmethod
    def _parse_json_field(value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    def fetch_market(self, url: str, side: str, fallback_name: str) -> MarketSnapshot:
        slug = self.slug_from_url(url)
        resp = requests.get(
            "https://gamma-api.polymarket.com/markets",
            params={"slug": slug},
            timeout=self._timeout,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            raise ValueError(f"No market found by slug: {slug}")

        row: Dict[str, Any] = rows[0]
        outcomes = self._parse_json_field(row.get("outcomes", []))
        prices = self._parse_json_field(row.get("outcomePrices", []))
        token_ids = self._parse_json_field(row.get("clobTokenIds", []))

        if not isinstance(outcomes, list) or not isinstance(prices, list) or not isinstance(token_ids, list):
            raise ValueError(f"Bad market payload for slug={slug}")

        side_upper = side.upper().strip()
        idx = 0
        for i, name in enumerate(outcomes):
            if str(name).upper() == side_upper:
                idx = i
                break

        token_id = str(token_ids[idx])
        price = float(prices[idx])
        tick_size = float(row.get("orderPriceMinTickSize", 0.01) or 0.01)

        # Prefer CLOB orderbook top-of-book for execution accuracy.
        best_bid = 0.0
        best_ask = 0.0
        try:
            ob = requests.get(
                "https://clob.polymarket.com/book",
                params={"token_id": token_id},
                timeout=self._timeout,
            )
            if ob.status_code == 200:
                j = ob.json() or {}
                bids = j.get("bids") or []
                asks = j.get("asks") or []
                if isinstance(bids, list) and bids:
                    best_bid = float((bids[0] or {}).get("price") or 0.0)
                if isinstance(asks, list) and asks:
                    best_ask = float((asks[0] or {}).get("price") or 0.0)
                if j.get("tick_size"):
                    tick_size = float(j.get("tick_size") or tick_size)
                if j.get("last_trade_price"):
                    price = float(j.get("last_trade_price") or price)
        except Exception:
            # Fall back to Gamma midpoint proxy when orderbook isn't available.
            pass

        if best_bid <= 0.0:
            best_bid = max(0.001, price - tick_size)
        if best_ask <= 0.0:
            best_ask = min(0.999, price + tick_size)

        return MarketSnapshot(
            market_name=row.get("question") or fallback_name,
            slug=slug,
            token_id=token_id,
            side=side_upper,
            price=price,
            best_bid=best_bid,
            best_ask=best_ask,
            tick_size=tick_size,
            active=bool(row.get("active", False)),
            closed=bool(row.get("closed", False)),
            accepting_orders=bool(row.get("acceptingOrders", False)),
        )

    def fetch_latest_btc_updown_5m_slug(self) -> str:
        # 5m market slugs encode a unix timestamp. Probe around "now" directly.
        now = int(time.time())
        base = (now // 300) * 300
        candidates = [base + i * 300 for i in range(-6, 7)]

        best_open_slug = ""
        best_open_ts = -1
        next_slug = ""
        next_ts = 1 << 60
        for ts in candidates:
            slug = f"btc-updown-5m-{ts}"
            resp = requests.get(
                "https://gamma-api.polymarket.com/markets",
                params={"slug": slug},
                timeout=self._timeout,
            )
            resp.raise_for_status()
            rows = resp.json()
            if not rows:
                continue
            row = rows[0]
            if not row.get("acceptingOrders", False):
                continue
            if row.get("closed", False):
                continue
            if ts <= now and ts > best_open_ts:
                best_open_ts = ts
                best_open_slug = slug
            elif ts > now and ts < next_ts:
                next_ts = ts
                next_slug = slug

        if best_open_slug:
            return best_open_slug
        if next_slug:
            return next_slug
        raise ValueError("No tradable btc-updown-5m market found")
