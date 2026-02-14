#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests


API_BASE = "https://gamma-api.polymarket.com"


def _to_float(x: Any) -> float:
    try:
        if x is None:
            return 0.0
        return float(x)
    except Exception:
        return 0.0


def _parse_json_maybe(v: Any) -> Any:
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return []
        try:
            return json.loads(s)
        except Exception:
            return []
    return v


def _is_tradable_market(m: Dict[str, Any]) -> bool:
    return bool(m.get("active")) and (not bool(m.get("closed"))) and bool(m.get("acceptingOrders"))


def fetch_active_events(limit: int = 500, max_pages: int = 50, timeout: int = 20) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    offset = 0

    for _ in range(max_pages):
        resp = requests.get(
            f"{API_BASE}/events",
            params={
                "active": "true",
                "closed": "false",
                "limit": limit,
                "offset": offset,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            break
        events.extend(rows)
        offset += len(rows)
        if len(rows) < limit:
            break

    dedup: Dict[str, Dict[str, Any]] = {}
    for e in events:
        dedup[str(e.get("id"))] = e
    return list(dedup.values())


@dataclass
class MarketRow:
    market_slug: str
    question: str
    event_slug: str
    end_date: Optional[str]
    tag_slugs: List[str]
    volume24h: float
    liquidity: float
    open_interest: float
    tick_size: float
    min_size: float
    outcomes: List[str]
    outcome_prices: List[float]
    clob_token_ids: List[str]

    score: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "market_slug": self.market_slug,
            "question": self.question,
            "event_slug": self.event_slug,
            "end_date": self.end_date,
            "tag_slugs": self.tag_slugs,
            "volume24h": round(self.volume24h, 6),
            "liquidity": round(self.liquidity, 6),
            "open_interest": round(self.open_interest, 6),
            "tick_size": self.tick_size,
            "min_size": self.min_size,
            "outcomes": self.outcomes,
            "outcome_prices": self.outcome_prices,
            "clob_token_ids": self.clob_token_ids,
            "score": round(self.score, 6),
        }


def _market_score(volume24h: float, liquidity: float, open_interest: float) -> float:
    # Heuristic prioritizing tradability: volume and liquidity first.
    return 0.70 * math.log1p(max(volume24h, 0.0)) + 0.25 * math.log1p(max(liquidity, 0.0)) + 0.05 * math.log1p(
        max(open_interest, 0.0)
    )


def build_market_snapshot(
    events: List[Dict[str, Any]],
    top_markets: int,
    top_per_tag: int,
) -> Dict[str, Any]:
    all_rows: List[MarketRow] = []
    tradable_event_count = 0
    tradable_market_count = 0

    for e in events:
        markets = e.get("markets") or []
        if not isinstance(markets, list):
            continue

        tradable = [m for m in markets if isinstance(m, dict) and _is_tradable_market(m)]
        if not tradable:
            continue

        tradable_event_count += 1
        tradable_market_count += len(tradable)

        event_slug = str(e.get("slug") or "").strip()
        event_end = e.get("endDate") if isinstance(e.get("endDate"), str) else None
        event_volume24h = _to_float(e.get("volume24hr"))
        event_liquidity = _to_float(e.get("liquidity"))
        event_oi = _to_float(e.get("openInterest"))

        tags = e.get("tags") or []
        tag_slugs: List[str] = []
        if isinstance(tags, list):
            for t in tags:
                if not isinstance(t, dict):
                    continue
                slug = str(t.get("slug") or "").strip().lower()
                if slug:
                    tag_slugs.append(slug)
        if not tag_slugs:
            tag_slugs = ["uncategorized"]

        for m in tradable:
            slug = str(m.get("slug") or "").strip()
            if not slug:
                continue

            question = str(m.get("question") or slug).strip()
            end_date = str(m.get("endDate") or event_end or "").strip() or None

            # Market-level metrics are sometimes present; fallback to event-level.
            vol_mkt = _to_float(m.get("volume24hr"))
            liq_mkt = _to_float(m.get("liquidityNum") or m.get("liquidity"))
            oi_mkt = _to_float(m.get("openInterest"))

            volume24h = vol_mkt if vol_mkt > 0 else event_volume24h
            liquidity = liq_mkt if liq_mkt > 0 else event_liquidity
            open_interest = oi_mkt if oi_mkt > 0 else event_oi

            tick_size = _to_float(m.get("orderPriceMinTickSize")) or 0.01
            min_size = _to_float(m.get("orderMinSize")) or 0.0

            outcomes = _parse_json_maybe(m.get("outcomes"))
            outcome_prices = _parse_json_maybe(m.get("outcomePrices"))
            token_ids = _parse_json_maybe(m.get("clobTokenIds"))

            if not isinstance(outcomes, list):
                outcomes = []
            if not isinstance(outcome_prices, list):
                outcome_prices = []
            if not isinstance(token_ids, list):
                token_ids = []

            outcomes_norm = [str(x) for x in outcomes if isinstance(x, (str, int, float))]
            prices_norm: List[float] = []
            for x in outcome_prices:
                if isinstance(x, (int, float)):
                    prices_norm.append(float(x))
                elif isinstance(x, str):
                    try:
                        prices_norm.append(float(x))
                    except Exception:
                        pass
            token_ids_norm = [str(x) for x in token_ids if isinstance(x, (str, int))]

            score = _market_score(volume24h, liquidity, open_interest)
            all_rows.append(
                MarketRow(
                    market_slug=slug,
                    question=question,
                    event_slug=event_slug,
                    end_date=end_date,
                    tag_slugs=tag_slugs,
                    volume24h=volume24h,
                    liquidity=liquidity,
                    open_interest=open_interest,
                    tick_size=tick_size,
                    min_size=min_size,
                    outcomes=outcomes_norm,
                    outcome_prices=prices_norm,
                    clob_token_ids=token_ids_norm,
                    score=score,
                )
            )

    all_rows.sort(key=lambda r: r.score, reverse=True)
    top_rows = all_rows[: max(1, top_markets)]

    by_tag: Dict[str, List[MarketRow]] = defaultdict(list)
    for r in top_rows:
        for t in r.tag_slugs:
            by_tag[t].append(r)

    top_by_tag: Dict[str, List[Dict[str, Any]]] = {}
    for t, rows in by_tag.items():
        rows.sort(key=lambda r: r.score, reverse=True)
        top_by_tag[t] = [r.to_dict() for r in rows[: max(1, top_per_tag)]]

    return {
        "snapshot_time_utc": datetime.now(timezone.utc).isoformat(),
        "source": {
            "website": "https://polymarket.com",
            "gamma_api": f"{API_BASE}/events",
        },
        "summary": {
            "active_events_scanned": len(events),
            "tradable_events": tradable_event_count,
            "tradable_markets": tradable_market_count,
            "top_markets": len(top_rows),
            "tags_in_top_markets": len(top_by_tag),
        },
        "top_markets": [r.to_dict() for r in top_rows],
        "top_markets_by_tag": top_by_tag,
    }


def write_markdown(snapshot: Dict[str, Any], out_md: Path, top_n: int = 40) -> None:
    s = snapshot["summary"]
    lines = [
        "# Polymarket Daily Market Snapshot (Top Tradable Markets)",
        "",
        f"- Snapshot UTC: `{snapshot['snapshot_time_utc']}`",
        f"- Active events scanned: `{s['active_events_scanned']}`",
        f"- Tradable events: `{s['tradable_events']}`",
        f"- Tradable markets: `{s['tradable_markets']}`",
        f"- Top markets stored: `{s['top_markets']}`",
        f"- Tags in top set: `{s['tags_in_top_markets']}`",
        "",
        "## Top Markets (by score)",
        "",
        "| # | Market | End | Tags | Vol24h | Liquidity | Score |",
        "|---:|---|---|---|---:|---:|---:|",
    ]
    for i, m in enumerate(snapshot.get("top_markets", [])[:top_n], 1):
        slug = m.get("market_slug") or ""
        question = (m.get("question") or "")[:80]
        end_date = m.get("end_date") or ""
        tags = ", ".join((m.get("tag_slugs") or [])[:4])
        lines.append(
            f"| {i} | {question} (`{slug}`) | `{end_date}` | `{tags}` | {m.get('volume24h')} | {m.get('liquidity')} | {m.get('score')} |"
        )

    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a daily Polymarket market snapshot (top tradable markets).")
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--max-pages", type=int, default=50)
    parser.add_argument("--timeout", type=int, default=20)
    parser.add_argument("--top-markets", type=int, default=1000)
    parser.add_argument("--top-per-tag", type=int, default=200)
    parser.add_argument("--top-md", type=int, default=40)
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    out_dir = root / "learning"
    out_dir.mkdir(parents=True, exist_ok=True)

    events = fetch_active_events(limit=args.limit, max_pages=args.max_pages, timeout=args.timeout)
    snapshot = build_market_snapshot(events, top_markets=args.top_markets, top_per_tag=args.top_per_tag)

    out_json = out_dir / "polymarket_daily_market_snapshot.json"
    out_json.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

    out_md = out_dir / "polymarket_daily_market_snapshot.md"
    write_markdown(snapshot, out_md=out_md, top_n=args.top_md)

    s = snapshot["summary"]
    print(
        "scanned={active_events_scanned} tradable_events={tradable_events} tradable_markets={tradable_markets} top_markets={top_markets} tags={tags_in_top_markets}".format(
            **s
        )
    )
    print(f"wrote_json={out_json}")
    print(f"wrote_md={out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

