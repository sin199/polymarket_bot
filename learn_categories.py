#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Set

import requests


API_BASE = "https://gamma-api.polymarket.com"


def _to_float(x: Any) -> float:
    try:
        if x is None:
            return 0.0
        return float(x)
    except Exception:
        return 0.0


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

    # Deduplicate by event id
    dedup: Dict[str, Dict[str, Any]] = {}
    for e in events:
        dedup[str(e.get("id"))] = e
    return list(dedup.values())


@dataclass
class CategoryAgg:
    slug: str
    label: str
    event_ids: Set[str] = field(default_factory=set)
    market_slugs: Set[str] = field(default_factory=set)
    volume24h_sum: float = 0.0
    liquidity_sum: float = 0.0
    open_interest_sum: float = 0.0

    def add_event(self, event: Dict[str, Any], tradable_markets: List[Dict[str, Any]]) -> None:
        event_id = str(event.get("id"))
        if event_id in self.event_ids:
            return
        self.event_ids.add(event_id)
        self.volume24h_sum += _to_float(event.get("volume24hr"))
        self.liquidity_sum += _to_float(event.get("liquidity"))
        self.open_interest_sum += _to_float(event.get("openInterest"))
        for m in tradable_markets:
            slug = str(m.get("slug") or "")
            if slug:
                self.market_slugs.add(slug)

    def score(self) -> float:
        # Heuristic learning score emphasizing real tradability.
        return (
            0.50 * math.log1p(self.volume24h_sum)
            + 0.30 * math.log1p(self.liquidity_sum)
            + 0.15 * math.log1p(self.open_interest_sum)
            + 0.05 * math.log1p(len(self.market_slugs))
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "slug": self.slug,
            "label": self.label,
            "tradable_events": len(self.event_ids),
            "tradable_markets": len(self.market_slugs),
            "volume24h_sum": round(self.volume24h_sum, 4),
            "liquidity_sum": round(self.liquidity_sum, 4),
            "open_interest_sum": round(self.open_interest_sum, 4),
            "learning_score": round(self.score(), 6),
        }


def build_category_snapshot(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    cat: Dict[str, CategoryAgg] = {}
    tradable_event_count = 0
    total_tradable_markets = 0

    for e in events:
        markets = e.get("markets") or []
        if not isinstance(markets, list):
            continue

        tradable = [m for m in markets if isinstance(m, dict) and _is_tradable_market(m)]
        if not tradable:
            continue

        tradable_event_count += 1
        total_tradable_markets += len(tradable)

        tags = e.get("tags") or []
        if not isinstance(tags, list):
            tags = []

        # If no tags, still keep a bucket for completeness.
        if not tags:
            tags = [{"slug": "uncategorized", "label": "Uncategorized"}]

        for t in tags:
            if not isinstance(t, dict):
                continue
            slug = str(t.get("slug") or "").strip() or "unknown"
            label = str(t.get("label") or slug).strip() or slug
            key = slug.lower()
            if key not in cat:
                cat[key] = CategoryAgg(slug=slug, label=label)
            cat[key].add_event(e, tradable)

    rows = [x.to_dict() for x in cat.values()]
    rows.sort(key=lambda x: (x["learning_score"], x["tradable_markets"]), reverse=True)

    return {
        "snapshot_time_utc": datetime.now(timezone.utc).isoformat(),
        "source": {
            "website": "https://polymarket.com",
            "gamma_api": f"{API_BASE}/events",
        },
        "summary": {
            "active_events_scanned": len(events),
            "tradable_events": tradable_event_count,
            "tradable_markets": total_tradable_markets,
            "tradable_categories": len(rows),
        },
        "categories": rows,
    }


def write_markdown(snapshot: Dict[str, Any], out_md: Path, top_n: int = 40) -> None:
    s = snapshot["summary"]
    lines = [
        "# Polymarket Tradable Categories Snapshot",
        "",
        f"- Snapshot UTC: `{snapshot['snapshot_time_utc']}`",
        f"- Active events scanned: `{s['active_events_scanned']}`",
        f"- Tradable events: `{s['tradable_events']}`",
        f"- Tradable markets: `{s['tradable_markets']}`",
        f"- Tradable categories: `{s['tradable_categories']}`",
        "",
        "## Top Categories (by learning score)",
        "",
        "| Category | Slug | Tradable Events | Tradable Markets | 24h Volume Sum | Liquidity Sum | OI Sum | Score |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for c in snapshot["categories"][:top_n]:
        lines.append(
            "| {label} | `{slug}` | {tradable_events} | {tradable_markets} | {volume24h_sum} | {liquidity_sum} | {open_interest_sum} | {learning_score} |".format(
                **c
            )
        )

    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Learn all tradable Polymarket categories from live market data.")
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--max-pages", type=int, default=50)
    parser.add_argument("--top", type=int, default=20)
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    out_dir = root / "learning"
    out_dir.mkdir(parents=True, exist_ok=True)

    events = fetch_active_events(limit=args.limit, max_pages=args.max_pages)
    snapshot = build_category_snapshot(events)

    out_json = out_dir / "polymarket_categories_snapshot.json"
    out_json.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

    out_md = out_dir / "polymarket_categories_snapshot.md"
    write_markdown(snapshot, out_md)

    top_rows = snapshot["categories"][: args.top]
    print(
        "scanned={active_events_scanned} tradable_events={tradable_events} tradable_markets={tradable_markets} categories={tradable_categories}".format(
            **snapshot["summary"]
        )
    )
    for i, c in enumerate(top_rows, 1):
        print(
            f"{i:02d}. {c['label']} ({c['slug']}) "
            f"events={c['tradable_events']} markets={c['tradable_markets']} score={c['learning_score']}"
        )
    print(f"wrote_json={out_json}")
    print(f"wrote_md={out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

