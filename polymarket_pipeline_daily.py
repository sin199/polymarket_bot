#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


DEFAULT_ALLOWED_TAGS = "sports,weather,climate,climate-change,climate-science"


def _to_float(x: Any) -> float:
    try:
        if x is None:
            return 0.0
        return float(x)
    except Exception:
        return 0.0


def _parse_iso_ts(s: Any) -> Optional[int]:
    if not isinstance(s, str):
        return None
    t = s.strip()
    if not t:
        return None
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(t)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _parse_snapshot_date(snapshot_time_utc: Any) -> str:
    ts = _parse_iso_ts(snapshot_time_utc)
    if ts is None:
        return datetime.now(timezone.utc).date().isoformat()
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


def _safe_slug(s: str) -> str:
    # Keep filenames stable and ASCII.
    out = []
    for ch in s:
        if ch.isalnum() or ch in {"-", "_"}:
            out.append(ch)
        else:
            out.append("_")
    return "".join(out).strip("_") or "unknown"


@dataclass
class TokenRow:
    token_id: str
    market_slug: str
    question: str
    outcome: str
    price: float

    end_date: str | None
    end_ts: int | None
    tag_slugs: List[str]

    volume24h: float
    liquidity: float
    open_interest: float
    tick_size: float
    min_size: float
    score: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "token_id": self.token_id,
            "market_slug": self.market_slug,
            "question": self.question,
            "outcome": self.outcome,
            "price": round(self.price, 6),
            "end_date": self.end_date,
            "end_ts": self.end_ts,
            "tag_slugs": self.tag_slugs,
            "volume24h": round(self.volume24h, 6),
            "liquidity": round(self.liquidity, 6),
            "open_interest": round(self.open_interest, 6),
            "tick_size": round(self.tick_size, 6),
            "min_size": round(self.min_size, 6),
            "score": round(self.score, 6),
        }


def load_daily_snapshot(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def extract_filtered_tokens(
    snapshot: Dict[str, Any],
    *,
    allowed_tags: Iterable[str],
    intraday_only: bool,
    intraday_max_hours: int,
    top_markets: int,
) -> List[TokenRow]:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    allow = {t.strip().lower() for t in allowed_tags if t.strip()}

    # Collect token rows from top_markets list.
    all_tokens: List[TokenRow] = []
    for m in snapshot.get("top_markets", []) or []:
        if not isinstance(m, dict):
            continue

        slug = str(m.get("market_slug") or "").strip()
        if not slug:
            continue

        # Explicitly exclude BTC 5m board.
        if slug.startswith("btc-updown-5m-"):
            continue

        tags = m.get("tag_slugs") or []
        tag_slugs = [str(t).strip().lower() for t in tags if isinstance(t, str) and t.strip()]
        if allow and not any(t in allow for t in tag_slugs):
            continue

        end_date = m.get("end_date")
        end_date_s = str(end_date).strip() if isinstance(end_date, str) and end_date.strip() else None
        end_ts = _parse_iso_ts(end_date_s) if end_date_s else None

        if intraday_only:
            if end_ts is None:
                continue
            if end_ts <= now_ts:
                continue
            if end_ts > now_ts + (intraday_max_hours * 3600):
                continue

        outcomes = m.get("outcomes") or []
        prices = m.get("outcome_prices") or []
        token_ids = m.get("clob_token_ids") or []
        if not (isinstance(outcomes, list) and isinstance(prices, list) and isinstance(token_ids, list)):
            continue
        if not (len(outcomes) == len(prices) == len(token_ids)) or not outcomes:
            continue

        question = str(m.get("question") or slug).strip()
        volume24h = _to_float(m.get("volume24h"))
        liquidity = _to_float(m.get("liquidity"))
        open_interest = _to_float(m.get("open_interest"))
        tick_size = _to_float(m.get("tick_size")) or 0.01
        min_size = _to_float(m.get("min_size"))
        score = _to_float(m.get("score"))

        for o, p, tid in zip(outcomes, prices, token_ids):
            token_id = str(tid).strip()
            if not token_id:
                continue
            price = _to_float(p)
            if not (0.0 <= price <= 1.0):
                continue
            all_tokens.append(
                TokenRow(
                    token_id=token_id,
                    market_slug=slug,
                    question=question,
                    outcome=str(o),
                    price=price,
                    end_date=end_date_s,
                    end_ts=end_ts,
                    tag_slugs=tag_slugs or ["uncategorized"],
                    volume24h=volume24h,
                    liquidity=liquidity,
                    open_interest=open_interest,
                    tick_size=tick_size,
                    min_size=min_size,
                    score=score,
                )
            )

    # Reduce to top N markets (keep all outcomes per selected market).
    market_score: Dict[str, float] = {}
    for t in all_tokens:
        market_score[t.market_slug] = max(market_score.get(t.market_slug, -1.0), t.score)
    ranked = sorted(market_score.items(), key=lambda kv: kv[1], reverse=True)
    keep = {slug for slug, _ in ranked[: max(1, top_markets)]} if top_markets > 0 else set(market_score.keys())
    out = [t for t in all_tokens if t.market_slug in keep]
    out.sort(key=lambda r: (r.score, r.liquidity, r.volume24h), reverse=True)
    return out


def write_filtered_snapshot_markdown(tokens: List[TokenRow], out_md: Path, *, title: str, top_n: int) -> None:
    lines = [
        f"# {title}",
        "",
        f"- Tokens: `{len(tokens)}`",
        f"- Markets: `{len({t.market_slug for t in tokens})}`",
        "",
        "## Top Tokens (by score)",
        "",
        "| # | Market | Outcome | Price | Vol24h | Liquidity | Tags | End |",
        "|---:|---|---|---:|---:|---:|---|---|",
    ]

    for i, t in enumerate(tokens[: max(1, top_n)], 1):
        q = t.question[:80].replace("|", " ")
        tags = ", ".join(t.tag_slugs[:4])
        lines.append(
            f"| {i} | {q} (`{t.market_slug}`) | `{t.outcome}` | {t.price:.4f} | {t.volume24h:.2f} | {t.liquidity:.2f} | `{tags}` | `{t.end_date or ''}` |"
        )

    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _list_history_files(history_dir: Path) -> List[Path]:
    files = list(history_dir.glob("prices_*.json"))
    files.sort()
    return files


def _history_date_from_path(p: Path) -> Optional[str]:
    name = p.name
    if not (name.startswith("prices_") and name.endswith(".json")):
        return None
    return name[len("prices_") : -len(".json")]


def prune_history(history_dir: Path, *, keep_days: int) -> int:
    if keep_days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=keep_days)
    removed = 0
    for p in _list_history_files(history_dir):
        d = _history_date_from_path(p)
        if not d:
            continue
        try:
            day = datetime.fromisoformat(d).date()
        except Exception:
            continue
        if day < cutoff:
            p.unlink(missing_ok=True)
            removed += 1
    return removed


def load_history(history_dir: Path) -> List[Tuple[str, Dict[str, TokenRow]]]:
    out: List[Tuple[str, Dict[str, TokenRow]]] = []
    for p in _list_history_files(history_dir):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        day = str(payload.get("date") or "").strip() or (_history_date_from_path(p) or "")
        rows = payload.get("rows") or []
        day_map: Dict[str, TokenRow] = {}
        if isinstance(rows, list):
            for r in rows:
                if not isinstance(r, dict):
                    continue
                token_id = str(r.get("token_id") or "").strip()
                if not token_id:
                    continue
                day_map[token_id] = TokenRow(
                    token_id=token_id,
                    market_slug=str(r.get("market_slug") or "").strip(),
                    question=str(r.get("question") or "").strip(),
                    outcome=str(r.get("outcome") or "").strip(),
                    price=_to_float(r.get("price")),
                    end_date=(str(r.get("end_date")).strip() if r.get("end_date") else None),
                    end_ts=(int(r.get("end_ts")) if isinstance(r.get("end_ts"), int) else None),
                    tag_slugs=[str(x) for x in (r.get("tag_slugs") or []) if isinstance(x, str)],
                    volume24h=_to_float(r.get("volume24h")),
                    liquidity=_to_float(r.get("liquidity")),
                    open_interest=_to_float(r.get("open_interest")),
                    tick_size=_to_float(r.get("tick_size")) or 0.01,
                    min_size=_to_float(r.get("min_size")),
                    score=_to_float(r.get("score")),
                )
        if day and day_map:
            out.append((day, day_map))
    out.sort(key=lambda x: x[0])
    return out


def _rolling_mean_std(values: List[float]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    if len(values) == 1:
        return float(values[0]), 0.0
    mu = float(statistics.mean(values))
    try:
        sigma = float(statistics.stdev(values))
    except Exception:
        sigma = 0.0
    return mu, sigma


def generate_signals_for_day(
    history: List[Tuple[str, Dict[str, TokenRow]]],
    *,
    lookback_days: int,
    edge_threshold: float,
    min_liquidity: float,
    min_volume24h: float,
    top_n: int,
) -> Dict[str, Any]:
    if not history:
        return {
            "ok": False,
            "error": "no_history",
            "signals": [],
        }
    if lookback_days < 1:
        lookback_days = 1

    day, today = history[-1]
    prev_days = history[:-1]
    signals: List[Dict[str, Any]] = []

    # Build trailing window map per token from last lookback_days prior days.
    for token_id, row in today.items():
        if row.liquidity < min_liquidity or row.volume24h < min_volume24h:
            continue
        # Avoid extremes where mean-reversion heuristics are brittle.
        if row.price <= 0.02 or row.price >= 0.98:
            continue

        trailing: List[float] = []
        for _d, m in prev_days[-lookback_days:]:
            if token_id in m:
                trailing.append(m[token_id].price)
        if len(trailing) < lookback_days:
            continue

        mu, sigma = _rolling_mean_std(trailing)
        if not (mu > 0.0) or sigma <= 1e-6:
            continue

        fair = mu
        edge = fair - row.price
        if edge < edge_threshold:
            continue
        z = (row.price - mu) / sigma

        signals.append(
            {
                "token_id": token_id,
                "market_slug": row.market_slug,
                "question": row.question,
                "outcome": row.outcome,
                "price": round(row.price, 6),
                "fair": round(fair, 6),
                "edge": round(edge, 6),
                "z": round(z, 4),
                "liquidity": round(row.liquidity, 6),
                "volume24h": round(row.volume24h, 6),
                "tag_slugs": row.tag_slugs,
                "end_date": row.end_date,
            }
        )

    signals.sort(key=lambda s: (s["edge"], s["liquidity"], s["volume24h"]), reverse=True)
    signals = signals[: max(1, top_n)]

    return {
        "ok": True,
        "date": day,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "params": {
            "lookback_days": lookback_days,
            "edge_threshold": edge_threshold,
            "min_liquidity": min_liquidity,
            "min_volume24h": min_volume24h,
            "top_n": top_n,
        },
        "signals": signals,
    }


def backtest(
    history: List[Tuple[str, Dict[str, TokenRow]]],
    *,
    lookback_days: int,
    edge_threshold: float,
    min_liquidity: float,
    min_volume24h: float,
    top_k_per_day: int,
) -> Dict[str, Any]:
    if len(history) < lookback_days + 2:
        return {"ok": False, "error": "insufficient_history"}

    days = [d for d, _ in history]
    equity = 1.0
    equity_curve: List[Tuple[str, float]] = [(days[0], equity)]
    trade_returns: List[float] = []
    wins = 0
    losses = 0
    skipped_no_exit = 0

    daily_returns: List[Tuple[str, float]] = []

    for i in range(lookback_days, len(history) - 1):
        day_i, m_i = history[i]
        _day_next, m_next = history[i + 1]

        cands: List[Tuple[float, TokenRow]] = []
        for token_id, row in m_i.items():
            if row.liquidity < min_liquidity or row.volume24h < min_volume24h:
                continue
            if row.price <= 0.02 or row.price >= 0.98:
                continue

            trailing: List[float] = []
            ok = True
            for j in range(i - lookback_days, i):
                _dj, m_j = history[j]
                if token_id not in m_j:
                    ok = False
                    break
                trailing.append(m_j[token_id].price)
            if not ok:
                continue

            mu, sigma = _rolling_mean_std(trailing)
            if not (mu > 0.0) or sigma <= 1e-6:
                continue

            edge = mu - row.price
            if edge < edge_threshold:
                continue
            cands.append((edge, row))

        cands.sort(key=lambda x: (x[0], x[1].liquidity, x[1].volume24h), reverse=True)
        picked = cands[: max(0, top_k_per_day)]
        if not picked:
            equity_curve.append((day_i, equity))
            continue

        rets: List[float] = []
        for _edge, row in picked:
            token_id = row.token_id
            if token_id not in m_next:
                skipped_no_exit += 1
                continue
            px0 = row.price
            px1 = m_next[token_id].price
            if px0 <= 0.0:
                continue
            r = (px1 - px0) / px0
            rets.append(r)
            trade_returns.append(r)
            if r > 0:
                wins += 1
            else:
                losses += 1

        if rets:
            day_ret = float(statistics.mean(rets))
            equity *= 1.0 + day_ret
            daily_returns.append((day_i, day_ret))
        equity_curve.append((day_i, equity))

    # Max drawdown.
    peak = -1.0
    max_dd = 0.0
    for _d, e in equity_curve:
        if e > peak:
            peak = e
        if peak > 0:
            dd = (peak - e) / peak
            max_dd = max(max_dd, dd)

    avg_ret = float(statistics.mean(trade_returns)) if trade_returns else 0.0
    med_ret = float(statistics.median(trade_returns)) if trade_returns else 0.0
    win_rate = (wins / max(1, wins + losses)) if trade_returns else 0.0

    best_day = None
    worst_day = None
    if daily_returns:
        best_day = max(daily_returns, key=lambda x: x[1])
        worst_day = min(daily_returns, key=lambda x: x[1])

    return {
        "ok": True,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "params": {
            "lookback_days": lookback_days,
            "edge_threshold": edge_threshold,
            "min_liquidity": min_liquidity,
            "min_volume24h": min_volume24h,
            "top_k_per_day": top_k_per_day,
        },
        "period": {
            "days_total": len(history),
            "start": days[0],
            "end": days[-1],
        },
        "trades": {
            "count": len(trade_returns),
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 6),
            "avg_return": round(avg_ret, 6),
            "median_return": round(med_ret, 6),
            "skipped_no_exit": skipped_no_exit,
        },
        "equity": {
            "start": 1.0,
            "end": round(equity, 6),
            "max_drawdown": round(max_dd, 6),
        },
        "best_day": {"date": best_day[0], "return": round(best_day[1], 6)} if best_day else None,
        "worst_day": {"date": worst_day[0], "return": round(worst_day[1], 6)} if worst_day else None,
    }


def write_signals_markdown(payload: Dict[str, Any], out_md: Path) -> None:
    sigs = payload.get("signals") or []
    p = payload.get("params") or {}
    lines = [
        "# Polymarket Signals (Heuristic)",
        "",
        f"- Date: `{payload.get('date') or ''}`",
        f"- Generated UTC: `{payload.get('generated_at_utc') or ''}`",
        f"- Lookback days: `{p.get('lookback_days')}`",
        f"- Edge threshold: `{p.get('edge_threshold')}`",
        "",
        "| # | Market | Outcome | Price | Fair | Edge | z | Liquidity | Vol24h | Tags | End |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for i, s in enumerate(sigs, 1):
        q = str(s.get("question") or "")[:80].replace("|", " ")
        tags = ", ".join((s.get("tag_slugs") or [])[:4])
        lines.append(
            f"| {i} | {q} (`{s.get('market_slug')}`) | `{s.get('outcome')}` | {s.get('price')} | {s.get('fair')} | {s.get('edge')} | {s.get('z')} | {s.get('liquidity')} | {s.get('volume24h')} | `{tags}` | `{s.get('end_date') or ''}` |"
        )
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_backtest_markdown(payload: Dict[str, Any], out_md: Path) -> None:
    if not payload.get("ok"):
        out_md.write_text(f"# Polymarket Backtest\n\n- Error: `{payload.get('error')}`\n", encoding="utf-8")
        return
    p = payload.get("params") or {}
    period = payload.get("period") or {}
    trades = payload.get("trades") or {}
    equity = payload.get("equity") or {}
    best_day = payload.get("best_day") or {}
    worst_day = payload.get("worst_day") or {}

    lines = [
        "# Polymarket Backtest (Heuristic Mean-Reversion)",
        "",
        f"- Generated UTC: `{payload.get('generated_at_utc')}`",
        f"- Period: `{period.get('start')}` → `{period.get('end')}` (days={period.get('days_total')})",
        "",
        "## Params",
        f"- Lookback days: `{p.get('lookback_days')}`",
        f"- Edge threshold: `{p.get('edge_threshold')}`",
        f"- Min liquidity: `{p.get('min_liquidity')}`",
        f"- Min vol24h: `{p.get('min_volume24h')}`",
        f"- Top K per day: `{p.get('top_k_per_day')}`",
        "",
        "## Results",
        f"- Trades: `{trades.get('count')}`",
        f"- Win rate: `{trades.get('win_rate')}`",
        f"- Avg return per trade: `{trades.get('avg_return')}`",
        f"- Median return per trade: `{trades.get('median_return')}`",
        f"- Skipped (no next-day price): `{trades.get('skipped_no_exit')}`",
        f"- Equity: `{equity.get('start')}` → `{equity.get('end')}`",
        f"- Max drawdown: `{equity.get('max_drawdown')}`",
        "",
        "## Best/Worst Day",
        f"- Best: `{best_day.get('date')}` ret=`{best_day.get('return')}`",
        f"- Worst: `{worst_day.get('date')}` ret=`{worst_day.get('return')}`",
    ]
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Cloud-friendly daily pipeline: filter Polymarket snapshot -> store history -> analyze -> signals -> backtest."
    )
    ap.add_argument(
        "--snapshot",
        default="learning/polymarket_daily_market_snapshot.json",
        help="Input JSON snapshot (usually produced by learn_market_snapshot.py).",
    )
    ap.add_argument(
        "--allowed-tags",
        default=DEFAULT_ALLOWED_TAGS,
        help="Comma-separated tag slugs to keep (empty means no tag filter).",
    )
    ap.add_argument("--top-markets", type=int, default=600, help="How many markets to keep (all outcomes are kept).")
    ap.add_argument("--intraday-only", action="store_true", help="Only keep markets resolving within --intraday-max-hours.")
    ap.add_argument("--intraday-max-hours", type=int, default=24)

    ap.add_argument("--history-keep-days", type=int, default=120)
    ap.add_argument("--lookback-days", type=int, default=7)
    ap.add_argument("--edge-threshold", type=float, default=0.03)
    ap.add_argument("--min-liquidity", type=float, default=50.0)
    ap.add_argument("--min-volume24h", type=float, default=50.0)
    ap.add_argument("--signals-top-n", type=int, default=50)
    ap.add_argument("--backtest-top-k-per-day", type=int, default=5)
    args = ap.parse_args()

    root = Path(__file__).resolve().parent
    in_path = (root / args.snapshot).resolve() if not Path(args.snapshot).is_absolute() else Path(args.snapshot)
    if not in_path.exists():
        raise SystemExit(f"missing_snapshot={in_path}")

    out_dir = root / "learning"
    out_dir.mkdir(parents=True, exist_ok=True)
    history_dir = out_dir / "history"
    history_dir.mkdir(parents=True, exist_ok=True)

    snapshot = load_daily_snapshot(in_path)
    snap_time = snapshot.get("snapshot_time_utc")
    day = _parse_snapshot_date(snap_time)

    allowed_tags = [t.strip() for t in str(args.allowed_tags).split(",") if t.strip()]
    tokens = extract_filtered_tokens(
        snapshot,
        allowed_tags=allowed_tags,
        intraday_only=bool(args.intraday_only),
        intraday_max_hours=int(args.intraday_max_hours),
        top_markets=int(args.top_markets),
    )

    filtered_json = out_dir / "polymarket_filtered_markets.json"
    filtered_md = out_dir / "polymarket_filtered_markets.md"
    filtered_payload = {
        "snapshot_time_utc": snap_time,
        "date": day,
        "source_snapshot": str(in_path),
        "params": {
            "allowed_tags": allowed_tags,
            "top_markets": int(args.top_markets),
            "intraday_only": bool(args.intraday_only),
            "intraday_max_hours": int(args.intraday_max_hours),
        },
        "summary": {
            "tokens": len(tokens),
            "markets": len({t.market_slug for t in tokens}),
        },
        "tokens": [t.to_dict() for t in tokens],
    }
    filtered_json.write_text(json.dumps(filtered_payload, indent=2), encoding="utf-8")
    write_filtered_snapshot_markdown(tokens, filtered_md, title="Polymarket Filtered Markets (for Signals/Backtest)", top_n=60)

    # Persist daily history file (small, per-day, easy retention).
    history_path = history_dir / f"prices_{_safe_slug(day)}.json"
    history_payload = {
        "date": day,
        "snapshot_time_utc": snap_time,
        "params": filtered_payload["params"],
        "rows": [t.to_dict() for t in tokens],
    }
    history_path.write_text(json.dumps(history_payload, indent=2), encoding="utf-8")
    (history_dir / "prices_latest.json").write_text(json.dumps(history_payload, indent=2), encoding="utf-8")

    removed = prune_history(history_dir, keep_days=int(args.history_keep_days))

    history = load_history(history_dir)
    signals = generate_signals_for_day(
        history,
        lookback_days=int(args.lookback_days),
        edge_threshold=float(args.edge_threshold),
        min_liquidity=float(args.min_liquidity),
        min_volume24h=float(args.min_volume24h),
        top_n=int(args.signals_top_n),
    )
    sig_json = out_dir / "polymarket_signals.json"
    sig_md = out_dir / "polymarket_signals.md"
    sig_json.write_text(json.dumps(signals, indent=2), encoding="utf-8")
    write_signals_markdown(signals, sig_md)

    bt = backtest(
        history,
        lookback_days=int(args.lookback_days),
        edge_threshold=float(args.edge_threshold),
        min_liquidity=float(args.min_liquidity),
        min_volume24h=float(args.min_volume24h),
        top_k_per_day=int(args.backtest_top_k_per_day),
    )
    bt_json = out_dir / "polymarket_backtest_stats.json"
    bt_md = out_dir / "polymarket_backtest_stats.md"
    bt_json.write_text(json.dumps(bt, indent=2), encoding="utf-8")
    write_backtest_markdown(bt, bt_md)

    print(f"date={day} tokens={len(tokens)} markets={len({t.market_slug for t in tokens})} history_removed={removed}")
    print(f"wrote_filtered_json={filtered_json}")
    print(f"wrote_filtered_md={filtered_md}")
    print(f"wrote_history={history_path}")
    print(f"wrote_signals_json={sig_json}")
    print(f"wrote_signals_md={sig_md}")
    print(f"wrote_backtest_json={bt_json}")
    print(f"wrote_backtest_md={bt_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
