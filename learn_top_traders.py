#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests


DATA_API_BASE = "https://data-api.polymarket.com"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"

PERIOD_WEIGHT = {
    "DAY": 1.00,
    "WEEK": 0.85,
    "MONTH": 0.70,
    "ALL": 0.50,
}

PERIOD_ALIAS = {
    "1D": "DAY",
    "DAY": "DAY",
    "24H": "DAY",
    "1W": "WEEK",
    "WEEK": "WEEK",
    "7D": "WEEK",
    "1M": "MONTH",
    "MONTH": "MONTH",
    "30D": "MONTH",
    "ALL": "ALL",
}

META_TAGS = {
    "hide-from-new",
    "hide-from-featured",
    "recurring",
    "featured",
    "breaking-news",
    "news",
    "show-on-banner",
    "all",
}


def _to_float(x: Any) -> float:
    try:
        if x is None:
            return 0.0
        return float(x)
    except Exception:
        return 0.0


def _to_int(x: Any, default: int = 0) -> int:
    try:
        if x is None:
            return default
        return int(x)
    except Exception:
        return default


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_iso_from_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _bucket_price(price: float) -> str:
    if price < 0.2:
        return "0-0.2"
    if price < 0.4:
        return "0.2-0.4"
    if price < 0.6:
        return "0.4-0.6"
    if price < 0.8:
        return "0.6-0.8"
    return "0.8-1.0"


def _normalize_tag(raw: str) -> str:
    t = (raw or "").strip().lower()
    if not t:
        return ""
    if t in META_TAGS:
        return ""
    # Ignore pure timeframe tags like 15m / 1h / 4h / 1d.
    if len(t) <= 4 and t[:-1].isdigit() and t[-1] in {"m", "h", "d", "w"}:
        return ""
    return t


class HttpClient:
    def __init__(self, timeout: int = 20, retries: int = 3, sleep_ms: int = 60):
        self.session = requests.Session()
        self.timeout = timeout
        self.retries = retries
        self.sleep_ms = sleep_ms

    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                last_exc = exc
                time.sleep((self.sleep_ms / 1000.0) * (attempt + 1))
                continue

            status = resp.status_code
            if status in (429, 500, 502, 503, 504):
                time.sleep((self.sleep_ms / 1000.0) * (attempt + 1))
                if attempt + 1 < self.retries:
                    continue

            try:
                payload = resp.json()
            except Exception:
                payload = resp.text
            return status, payload

        if last_exc is not None:
            raise RuntimeError(f"request failed: {url} params={params} err={last_exc}")
        raise RuntimeError(f"request failed after retries: {url} params={params}")


def fetch_leaderboard_rows(
    client: HttpClient,
    category: str,
    period: str,
    max_rows: int,
    order_by: str,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    step = 50  # API currently caps page size to 50.
    offset = 0
    while len(rows) < max_rows and offset <= 10000:
        status, payload = client.get_json(
            f"{DATA_API_BASE}/v1/leaderboard",
            params={
                "category": category,
                "timePeriod": period,
                "orderBy": order_by,
                "limit": step,
                "offset": offset,
            },
        )
        if status != 200 or not isinstance(payload, list) or not payload:
            break
        for r in payload:
            if not isinstance(r, dict):
                continue
            row = dict(r)
            row["_period"] = period
            rows.append(row)
            if len(rows) >= max_rows:
                break
        if len(payload) < step:
            break
        offset += step
        time.sleep(client.sleep_ms / 1000.0)
    return rows


def pick_wallets(
    leaderboard_rows: Iterable[Dict[str, Any]],
    periods: List[str],
    max_wallets: int,
) -> List[Dict[str, Any]]:
    period_set = set(periods)
    by_wallet: Dict[str, Dict[str, Any]] = {}

    for row in leaderboard_rows:
        wallet = str(row.get("proxyWallet") or "").strip().lower()
        period = str(row.get("_period") or "").strip().upper()
        if not wallet.startswith("0x") or period not in period_set:
            continue

        rank = max(_to_int(row.get("rank"), 10**9), 1)
        pnl = _to_float(row.get("pnl"))
        vol = max(_to_float(row.get("vol")), 0.0)
        weight = PERIOD_WEIGHT.get(period, 0.5)

        # Score balances profitability and ranking quality with a recency weight.
        period_score = weight * (
            math.log1p(max(pnl, 0.0) + 1.0) + 0.25 * math.log1p(vol + 1.0) + 3.0 / math.sqrt(rank)
        )

        item = by_wallet.setdefault(
            wallet,
            {
                "wallet": wallet,
                "user_name": str(row.get("userName") or "").strip(),
                "selection_score": 0.0,
                "best_rank": 10**9,
                "periods": {},
            },
        )
        if not item["user_name"]:
            item["user_name"] = str(row.get("userName") or "").strip()

        item["selection_score"] += period_score
        item["best_rank"] = min(item["best_rank"], rank)
        item["periods"][period] = {
            "rank": rank,
            "pnl": pnl,
            "vol": vol,
        }

    rows = list(by_wallet.values())
    rows.sort(
        key=lambda x: (
            x["selection_score"],
            -x["best_rank"],
            max((_to_float(v.get("pnl")) for v in x["periods"].values()), default=0.0),
        ),
        reverse=True,
    )
    return rows[:max_wallets]


def fetch_wallet_trades(
    client: HttpClient,
    wallet: str,
    page_size: int,
    max_pages: int,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    trades: List[Dict[str, Any]] = []
    warnings: List[str] = []
    seen = set()

    page_size = max(1, min(page_size, 1000))
    for page in range(max_pages):
        offset = page * page_size
        status, payload = client.get_json(
            f"{DATA_API_BASE}/activity",
            params={
                "user": wallet,
                "type": "TRADE",
                "limit": page_size,
                "offset": offset,
            },
        )

        if status != 200:
            msg = ""
            if isinstance(payload, dict):
                msg = str(payload.get("error") or payload)
            elif isinstance(payload, str):
                msg = payload[:200]
            if "max historical activity offset" in msg.lower():
                break
            warnings.append(f"activity status={status} offset={offset} msg={msg[:120]}")
            break

        if not isinstance(payload, list) or not payload:
            break

        for row in payload:
            if not isinstance(row, dict):
                continue
            dedup_key = (
                str(row.get("transactionHash") or ""),
                str(row.get("asset") or ""),
                str(row.get("side") or ""),
                _to_int(row.get("timestamp"), 0),
                round(_to_float(row.get("size")), 8),
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            trades.append(row)

        if len(payload) < page_size:
            break
        time.sleep(client.sleep_ms / 1000.0)

    trades.sort(key=lambda r: _to_int(r.get("timestamp"), 0))
    return trades, warnings


def analyze_wallet_trades(
    wallet: str,
    user_name: str,
    periods: Dict[str, Dict[str, Any]],
    trades: List[Dict[str, Any]],
) -> Dict[str, Any]:
    buy_count = 0
    sell_count = 0
    buy_qty = 0.0
    sell_qty = 0.0
    buy_notional = 0.0
    sell_notional = 0.0
    turnover = 0.0
    trade_sizes: List[float] = []
    price_buckets = Counter()
    hourly = Counter()
    event_turnover = defaultdict(float)
    market_turnover = defaultdict(float)
    outcome_turnover = defaultdict(float)
    condition_counter = Counter()

    lots: Dict[str, deque] = defaultdict(deque)
    realized_pnl = 0.0
    closed_qty = 0.0
    closed_buy_notional = 0.0
    hold_weighted_seconds = 0.0
    close_pnls: List[float] = []
    hold_samples_hours: List[float] = []
    unmatched_sell_qty = 0.0

    first_ts = None
    last_ts = None

    for row in trades:
        ts = _to_int(row.get("timestamp"), 0)
        if ts <= 0:
            continue
        first_ts = ts if first_ts is None else min(first_ts, ts)
        last_ts = ts if last_ts is None else max(last_ts, ts)
        hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
        hourly[str(hour)] += 1

        side = str(row.get("side") or "").upper()
        price = max(_to_float(row.get("price")), 0.0)
        size = max(_to_float(row.get("size")), 0.0)
        usdc_size = max(_to_float(row.get("usdcSize")), 0.0)
        if usdc_size <= 0.0:
            usdc_size = price * size

        turnover += usdc_size
        trade_sizes.append(usdc_size)

        event_slug = str(row.get("eventSlug") or "").strip()
        market_slug = str(row.get("slug") or "").strip()
        outcome = str(row.get("outcome") or "").strip().lower() or "unknown"
        condition_id = str(row.get("conditionId") or "").strip()
        asset = str(row.get("asset") or "").strip()

        if event_slug:
            event_turnover[event_slug] += usdc_size
        if market_slug:
            market_turnover[market_slug] += usdc_size
        outcome_turnover[outcome] += usdc_size
        if condition_id:
            condition_counter[condition_id] += 1

        if side == "BUY":
            buy_count += 1
            buy_qty += size
            buy_notional += price * size
            price_buckets[_bucket_price(price)] += 1
            if size > 0:
                lots[asset].append([size, price, ts])
        elif side == "SELL":
            sell_count += 1
            sell_qty += size
            sell_notional += price * size
            qty_left = size
            queue = lots[asset]
            while qty_left > 1e-12 and queue:
                lot_qty, lot_price, lot_ts = queue[0]
                close_qty = min(qty_left, lot_qty)
                pnl = (price - lot_price) * close_qty
                hold_s = max(0, ts - lot_ts)

                realized_pnl += pnl
                closed_qty += close_qty
                closed_buy_notional += lot_price * close_qty
                hold_weighted_seconds += hold_s * close_qty
                close_pnls.append(pnl)
                hold_samples_hours.append(hold_s / 3600.0)

                lot_qty -= close_qty
                qty_left -= close_qty
                if lot_qty <= 1e-12:
                    queue.popleft()
                else:
                    queue[0][0] = lot_qty
            if qty_left > 1e-12:
                unmatched_sell_qty += qty_left

    trade_count = len(trades)
    active_days = 0.0
    if first_ts is not None and last_ts is not None:
        active_days = max((last_ts - first_ts) / 86400.0, 0.0) + 1.0
    trades_per_day = (trade_count / active_days) if active_days > 0 else 0.0

    avg_trade_size = statistics.mean(trade_sizes) if trade_sizes else 0.0
    median_trade_size = statistics.median(trade_sizes) if trade_sizes else 0.0
    buy_avg_price = (buy_notional / buy_qty) if buy_qty > 0 else 0.0
    sell_avg_price = (sell_notional / sell_qty) if sell_qty > 0 else 0.0

    win_rate = 0.0
    if close_pnls:
        win_rate = sum(1 for p in close_pnls if p > 0) / len(close_pnls)

    avg_hold_hours = (hold_weighted_seconds / closed_qty / 3600.0) if closed_qty > 0 else 0.0
    median_hold_hours = statistics.median(hold_samples_hours) if hold_samples_hours else 0.0
    realized_edge_bps = (realized_pnl / closed_buy_notional * 10000.0) if closed_buy_notional > 0 else 0.0

    open_inventory_qty = 0.0
    for queue in lots.values():
        for lot_qty, _, _ in queue:
            open_inventory_qty += lot_qty

    if trades_per_day >= 20 and median_hold_hours < 6:
        style = "high_frequency_intraday"
    elif median_hold_hours >= 24:
        style = "swing_position"
    elif trades_per_day <= 3:
        style = "low_frequency_conviction"
    else:
        style = "mixed_intraday"

    top_markets = [
        {"market_slug": k, "turnover_usdc": round(v, 4)}
        for k, v in sorted(market_turnover.items(), key=lambda kv: kv[1], reverse=True)[:8]
    ]
    top_outcomes = [
        {"outcome": k, "turnover_usdc": round(v, 4)}
        for k, v in sorted(outcome_turnover.items(), key=lambda kv: kv[1], reverse=True)[:6]
    ]

    return {
        "wallet": wallet,
        "user_name": user_name,
        "periods": periods,
        "trade_count": trade_count,
        "unique_conditions": len(condition_counter),
        "unique_events": len(event_turnover),
        "turnover_usdc": round(turnover, 4),
        "avg_trade_usdc": round(avg_trade_size, 4),
        "median_trade_usdc": round(median_trade_size, 4),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "buy_ratio": round((buy_count / trade_count) if trade_count else 0.0, 6),
        "buy_avg_price": round(buy_avg_price, 6),
        "sell_avg_price": round(sell_avg_price, 6),
        "trades_per_day": round(trades_per_day, 4),
        "active_days": round(active_days, 4),
        "first_trade_utc": _utc_iso_from_ts(first_ts) if first_ts is not None else None,
        "last_trade_utc": _utc_iso_from_ts(last_ts) if last_ts is not None else None,
        "realized_pnl_estimate": round(realized_pnl, 6),
        "realized_edge_bps_estimate": round(realized_edge_bps, 4),
        "close_chunk_count": len(close_pnls),
        "win_rate_estimate": round(win_rate, 6),
        "avg_hold_hours_estimate": round(avg_hold_hours, 6),
        "median_hold_hours_estimate": round(median_hold_hours, 6),
        "unmatched_sell_qty": round(unmatched_sell_qty, 6),
        "open_inventory_qty_estimate": round(open_inventory_qty, 6),
        "style_guess": style,
        "entry_price_buckets": dict(sorted(price_buckets.items())),
        "hourly_trade_counts_utc": dict(sorted(hourly.items(), key=lambda kv: int(kv[0]))),
        "top_markets_by_turnover": top_markets,
        "top_outcomes_by_turnover": top_outcomes,
        "_event_turnover": dict(event_turnover),
    }


def load_event_cache(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        return {}
    return {}


def save_event_cache(path: Path, cache: Dict[str, Dict[str, Any]]) -> None:
    path.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")


def resolve_event_tags(
    client: HttpClient,
    event_slugs_by_turnover: List[Tuple[str, float]],
    cache: Dict[str, Dict[str, Any]],
    max_new_lookups: int,
) -> Dict[str, Dict[str, Any]]:
    looked_up = 0
    for slug, _ in event_slugs_by_turnover:
        if slug in cache:
            continue
        if looked_up >= max_new_lookups:
            break

        status, payload = client.get_json(
            f"{GAMMA_API_BASE}/events",
            params={"slug": slug, "limit": 1},
        )
        tags: List[str] = []
        title = ""
        if status == 200 and isinstance(payload, list) and payload:
            event = payload[0]
            title = str(event.get("title") or "")
            raw_tags = event.get("tags") or []
            if isinstance(raw_tags, list):
                for t in raw_tags:
                    if isinstance(t, dict):
                        raw = str(t.get("slug") or t.get("label") or "")
                    else:
                        raw = str(t)
                    norm = _normalize_tag(raw)
                    if norm:
                        tags.append(norm)
        if not tags:
            tags = ["unknown"]
        cache[slug] = {
            "title": title,
            "tags": tags,
            "updated_at_utc": _utc_now_iso(),
            "status": status,
        }
        looked_up += 1
        time.sleep(client.sleep_ms / 1000.0)
    return cache


def attach_category_features(wallet_result: Dict[str, Any], event_cache: Dict[str, Dict[str, Any]]) -> None:
    event_turnover = wallet_result.pop("_event_turnover", {})
    category_turnover = defaultdict(float)
    for slug, usdc in event_turnover.items():
        meta = event_cache.get(slug) or {}
        tags = meta.get("tags") or ["unknown"]
        primary = "unknown"
        for t in tags:
            norm = _normalize_tag(str(t))
            if norm:
                primary = norm
                break
        category_turnover[primary] += _to_float(usdc)

    top_categories = [
        {"category": k, "turnover_usdc": round(v, 4)}
        for k, v in sorted(category_turnover.items(), key=lambda kv: kv[1], reverse=True)[:8]
    ]
    category_concentration = 0.0
    total = sum(category_turnover.values())
    if total > 0 and top_categories:
        category_concentration = top_categories[0]["turnover_usdc"] / total

    wallet_result["top_categories_by_turnover"] = top_categories
    wallet_result["category_concentration"] = round(category_concentration, 6)


def build_aggregate_patterns(wallets: List[Dict[str, Any]]) -> Dict[str, Any]:
    category_turnover = defaultdict(float)
    style_counter = Counter()
    hour_counter = Counter()
    price_bucket_counter = Counter()
    hold_hours = []
    edges = []
    win_rates = []
    turnover_total = 0.0
    trade_total = 0

    for w in wallets:
        turnover_total += _to_float(w.get("turnover_usdc"))
        trade_total += _to_int(w.get("trade_count"), 0)
        style_counter[str(w.get("style_guess") or "unknown")] += 1
        hold_hours.append(_to_float(w.get("median_hold_hours_estimate")))
        edges.append(_to_float(w.get("realized_edge_bps_estimate")))
        win_rates.append(_to_float(w.get("win_rate_estimate")))

        for row in w.get("top_categories_by_turnover") or []:
            category_turnover[str(row.get("category") or "unknown")] += _to_float(row.get("turnover_usdc"))
        for h, c in (w.get("hourly_trade_counts_utc") or {}).items():
            hour_counter[str(h)] += _to_int(c, 0)
        for b, c in (w.get("entry_price_buckets") or {}).items():
            price_bucket_counter[str(b)] += _to_int(c, 0)

    top_categories = [
        {"category": k, "turnover_usdc": round(v, 4)}
        for k, v in sorted(category_turnover.items(), key=lambda kv: kv[1], reverse=True)[:20]
    ]
    top_hours = [
        {"hour_utc": k, "trades": v}
        for k, v in sorted(hour_counter.items(), key=lambda kv: kv[1], reverse=True)[:8]
    ]
    top_price_buckets = [
        {"bucket": k, "count": v}
        for k, v in sorted(price_bucket_counter.items(), key=lambda kv: kv[1], reverse=True)
    ]

    return {
        "wallets_analyzed": len(wallets),
        "total_trades_analyzed": trade_total,
        "total_turnover_usdc": round(turnover_total, 4),
        "median_of_wallet_median_hold_hours": round(statistics.median(hold_hours), 6) if hold_hours else 0.0,
        "median_of_wallet_realized_edge_bps": round(statistics.median(edges), 6) if edges else 0.0,
        "median_of_wallet_win_rate": round(statistics.median(win_rates), 6) if win_rates else 0.0,
        "style_distribution": dict(sorted(style_counter.items(), key=lambda kv: kv[1], reverse=True)),
        "top_categories_by_turnover": top_categories,
        "top_trading_hours_utc": top_hours,
        "entry_price_bucket_distribution": top_price_buckets,
    }


def build_strategy_blueprint(aggregate: Dict[str, Any]) -> Dict[str, Any]:
    cleaned_categories: List[str] = []
    for row in aggregate.get("top_categories_by_turnover") or []:
        c = str(row.get("category") or "").strip().lower()
        if not c or c in {"unknown", "all"}:
            continue
        cleaned_categories.append(c)
        if len(cleaned_categories) >= 6:
            break

    top_categories = cleaned_categories
    top_hours = [x["hour_utc"] for x in (aggregate.get("top_trading_hours_utc") or [])[:4]]
    top_price_buckets = [x["bucket"] for x in (aggregate.get("entry_price_bucket_distribution") or [])[:3]]

    return {
        "status": "learning_only_no_orders",
        "focus_categories": top_categories,
        "focus_hours_utc": top_hours,
        "preferred_entry_price_buckets": top_price_buckets,
        "risk_notes": [
            "Prioritize liquid categories with repeat participation by top wallets.",
            "Avoid single-category concentration; rotate across 2-4 strong categories.",
            "Bias toward setups that match observed entry bucket distribution.",
            "Require explicit exit conditions to reduce unmatched inventory build-up.",
        ],
    }


def write_markdown(
    out_md: Path,
    snapshot: Dict[str, Any],
    wallets: List[Dict[str, Any]],
    top_n: int,
) -> None:
    agg = snapshot["aggregate_patterns"]
    lines = [
        "# Polymarket Top Trader Pattern Learning",
        "",
        f"- Snapshot UTC: `{snapshot['snapshot_time_utc']}`",
        "- Mode: `learning_only_no_orders`",
        f"- Leaderboard rows scanned: `{snapshot['leaderboard_summary']['rows_scanned']}`",
        f"- Wallets selected: `{snapshot['leaderboard_summary']['wallets_selected']}`",
        f"- Wallets analyzed: `{agg['wallets_analyzed']}`",
        f"- Trades analyzed: `{agg['total_trades_analyzed']}`",
        f"- Turnover analyzed (USDC): `{agg['total_turnover_usdc']}`",
        "",
        "## Aggregate Patterns",
        "",
        f"- Median wallet hold time (hours): `{agg['median_of_wallet_median_hold_hours']}`",
        f"- Median wallet realized edge (bps, estimate): `{agg['median_of_wallet_realized_edge_bps']}`",
        f"- Median wallet win rate (estimate): `{agg['median_of_wallet_win_rate']}`",
        "",
        "### Top Categories (by turnover)",
        "",
        "| Category | Turnover (USDC) |",
        "|---|---:|",
    ]
    for row in agg["top_categories_by_turnover"][:12]:
        lines.append(f"| `{row['category']}` | {row['turnover_usdc']} |")

    lines.extend(
        [
            "",
            "### Top Trading Hours (UTC)",
            "",
            "| Hour | Trades |",
            "|---|---:|",
        ]
    )
    for row in agg["top_trading_hours_utc"]:
        lines.append(f"| `{row['hour_utc']}` | {row['trades']} |")

    lines.extend(
        [
            "",
            "## Top Wallet Profiles",
            "",
            "| Wallet | Name | LB Rank(ALL) | LB PnL(ALL) | Trades | Turnover (USDC) | Realized PnL Est. | Win Rate Est. | Hold Hrs Est. | Style | Top Category |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
        ]
    )

    for w in wallets[:top_n]:
        top_cat = ""
        cats = w.get("top_categories_by_turnover") or []
        if cats:
            top_cat = cats[0]["category"]
        lines.append(
            "| `{wallet}` | {name} | {rank} | {pnl_all} | {trades} | {turnover} | {pnl} | {win} | {hold} | `{style}` | `{cat}` |".format(
                wallet=w.get("wallet"),
                name=(w.get("user_name") or "")[:20],
                rank=w.get("leaderboard_rank_all"),
                pnl_all=w.get("leaderboard_pnl_all"),
                trades=w.get("trade_count"),
                turnover=w.get("turnover_usdc"),
                pnl=w.get("realized_pnl_estimate"),
                win=w.get("win_rate_estimate"),
                hold=w.get("median_hold_hours_estimate"),
                style=w.get("style_guess"),
                cat=top_cat,
            )
        )

    blueprint = snapshot["strategy_blueprint"]
    lines.extend(
        [
            "",
            "## Strategy Blueprint (Learning Output)",
            "",
            f"- Focus categories: `{', '.join(blueprint['focus_categories'])}`",
            f"- Focus hours UTC: `{', '.join(blueprint['focus_hours_utc'])}`",
            f"- Preferred entry buckets: `{', '.join(blueprint['preferred_entry_price_buckets'])}`",
            "",
        ]
    )
    for note in blueprint["risk_notes"]:
        lines.append(f"- {note}")
    lines.append("")

    out_md.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Learn profitable Polymarket wallet patterns from public leaderboard + activity (no trading)."
    )
    parser.add_argument("--category", default="OVERALL")
    parser.add_argument("--periods", default="DAY,WEEK,MONTH,ALL")
    parser.add_argument("--order-by", default="PNL")
    parser.add_argument("--leaderboard-max-rows", type=int, default=250)
    parser.add_argument("--max-wallets", type=int, default=40)
    parser.add_argument("--activity-page-size", type=int, default=1000)
    parser.add_argument("--max-activity-pages", type=int, default=4)
    parser.add_argument("--max-event-lookups", type=int, default=800)
    parser.add_argument("--timeout", type=int, default=20)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--sleep-ms", type=int, default=60)
    parser.add_argument("--top", type=int, default=20)
    args = parser.parse_args()

    periods = []
    for raw in [x.strip().upper() for x in args.periods.split(",") if x.strip()]:
        canonical = PERIOD_ALIAS.get(raw)
        if canonical and canonical not in periods:
            periods.append(canonical)
    if not periods:
        periods = ["DAY", "WEEK", "MONTH", "ALL"]

    root = Path(__file__).resolve().parent
    out_dir = root / "learning"
    out_dir.mkdir(parents=True, exist_ok=True)

    out_json = out_dir / "polymarket_top_trader_patterns.json"
    out_md = out_dir / "polymarket_top_trader_patterns.md"
    cache_path = out_dir / "polymarket_event_tags_cache.json"

    client = HttpClient(timeout=args.timeout, retries=args.retries, sleep_ms=args.sleep_ms)

    all_rows: List[Dict[str, Any]] = []
    rows_by_period = {}
    for period in periods:
        rows = fetch_leaderboard_rows(
            client=client,
            category=args.category,
            period=period,
            max_rows=args.leaderboard_max_rows,
            order_by=args.order_by,
        )
        rows_by_period[period] = len(rows)
        all_rows.extend(rows)

    selected = pick_wallets(all_rows, periods=periods, max_wallets=args.max_wallets)

    wallet_results: List[Dict[str, Any]] = []
    warnings: List[str] = []
    global_event_turnover = defaultdict(float)
    for i, wallet_row in enumerate(selected, 1):
        wallet = wallet_row["wallet"]
        trades, warn = fetch_wallet_trades(
            client=client,
            wallet=wallet,
            page_size=args.activity_page_size,
            max_pages=args.max_activity_pages,
        )
        if warn:
            warnings.extend([f"{wallet}: {w}" for w in warn])

        result = analyze_wallet_trades(
            wallet=wallet,
            user_name=wallet_row.get("user_name") or "",
            periods=wallet_row.get("periods") or {},
            trades=trades,
        )
        all_period = (wallet_row.get("periods") or {}).get("ALL") or {}
        result["leaderboard_rank_all"] = _to_int(all_period.get("rank"), 0) if all_period else None
        result["leaderboard_pnl_all"] = round(_to_float(all_period.get("pnl")), 6) if all_period else None
        result["selection_score"] = round(_to_float(wallet_row.get("selection_score")), 6)
        result["best_rank"] = _to_int(wallet_row.get("best_rank"), 10**9)
        wallet_results.append(result)

        for slug, usdc in (result.get("_event_turnover") or {}).items():
            global_event_turnover[slug] += _to_float(usdc)

        print(f"[{i}/{len(selected)}] wallet={wallet} trades={result['trade_count']} turnover={result['turnover_usdc']}")

    sorted_event_turnover = sorted(global_event_turnover.items(), key=lambda kv: kv[1], reverse=True)
    event_cache = load_event_cache(cache_path)
    event_cache = resolve_event_tags(
        client=client,
        event_slugs_by_turnover=sorted_event_turnover,
        cache=event_cache,
        max_new_lookups=args.max_event_lookups,
    )
    save_event_cache(cache_path, event_cache)

    for w in wallet_results:
        attach_category_features(w, event_cache)

    wallet_results.sort(
        key=lambda x: (
            _to_float(x.get("selection_score")),
            _to_float(x.get("turnover_usdc")),
            -_to_int(x.get("best_rank"), 10**9),
        ),
        reverse=True,
    )

    aggregate = build_aggregate_patterns(wallet_results)
    strategy_blueprint = build_strategy_blueprint(aggregate)

    snapshot = {
        "snapshot_time_utc": _utc_now_iso(),
        "mode": "learning_only_no_orders",
        "sources": {
            "polymarket_website": "https://polymarket.com",
            "data_api": DATA_API_BASE,
            "gamma_api": GAMMA_API_BASE,
        },
        "parameters": {
            "category": args.category,
            "periods": periods,
            "order_by": args.order_by,
            "leaderboard_max_rows_per_period": args.leaderboard_max_rows,
            "max_wallets": args.max_wallets,
            "activity_page_size": args.activity_page_size,
            "max_activity_pages": args.max_activity_pages,
            "max_event_lookups": args.max_event_lookups,
        },
        "leaderboard_summary": {
            "rows_by_period": rows_by_period,
            "rows_scanned": len(all_rows),
            "wallets_selected": len(selected),
        },
        "aggregate_patterns": aggregate,
        "strategy_blueprint": strategy_blueprint,
        "wallets": wallet_results,
        "warnings": warnings[:200],
    }

    out_json.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    write_markdown(out_md=out_md, snapshot=snapshot, wallets=wallet_results, top_n=args.top)

    print(
        "leaderboard_rows={rows} wallets={wallets} trades={trades} turnover_usdc={turnover}".format(
            rows=snapshot["leaderboard_summary"]["rows_scanned"],
            wallets=snapshot["aggregate_patterns"]["wallets_analyzed"],
            trades=snapshot["aggregate_patterns"]["total_trades_analyzed"],
            turnover=snapshot["aggregate_patterns"]["total_turnover_usdc"],
        )
    )
    print(f"wrote_json={out_json}")
    print(f"wrote_md={out_md}")
    print(f"wrote_cache={cache_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
