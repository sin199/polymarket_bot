#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _project_root() -> Path:
    return Path(__file__).resolve().parent


def _load_env(project_root: Path) -> None:
    try:
        from dotenv import load_dotenv  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SystemExit(f"missing_dependency=python-dotenv err={exc}")

    load_dotenv(project_root / ".env")
    # Local auto-tuning overlay (optional). Secrets stay in .env; only numeric knobs go here.
    load_dotenv(project_root / ".env.autotune", override=True)


def _json_load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _json_write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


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


def _to_float(x: Any) -> float:
    try:
        if x is None:
            return 0.0
        return float(x)
    except Exception:
        return 0.0


def _gamma_get_market_by_slug(slug: str, timeout: int = 20) -> Dict[str, Any]:
    import requests  # type: ignore

    r = requests.get("https://gamma-api.polymarket.com/markets", params={"slug": slug}, timeout=timeout)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        raise ValueError(f"gamma_no_market slug={slug}")
    if not isinstance(rows[0], dict):
        raise ValueError(f"gamma_bad_market slug={slug}")
    return rows[0]


def _gamma_resolved_winner_index(outcome_prices: List[float]) -> Optional[int]:
    if not outcome_prices:
        return None
    # Gamma often reports settled markets as ~0 / ~1, not always exactly 0/1.
    mx = max(outcome_prices)
    if mx < 0.99:
        return None
    return int(outcome_prices.index(mx))


@dataclass
class TokenMeta:
    token_id: str
    market_slug: str
    outcome: str
    liquidity: float
    volume24h: float
    score: float


def _load_filtered_tokens(path: Path) -> List[TokenMeta]:
    payload = _json_load(path)
    rows = payload.get("tokens") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    out: List[TokenMeta] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("token_id") or "").strip()
        slug = str(r.get("market_slug") or "").strip()
        outcome = str(r.get("outcome") or "").strip()
        if not tid or not slug:
            continue
        if slug.startswith("btc-updown-5m-"):
            continue
        out.append(
            TokenMeta(
                token_id=tid,
                market_slug=slug,
                outcome=outcome or "?",
                liquidity=_to_float(r.get("liquidity")),
                volume24h=_to_float(r.get("volume24h")),
                score=_to_float(r.get("score")),
            )
        )
    # Highest score first.
    out.sort(key=lambda x: (x.score, x.liquidity, x.volume24h), reverse=True)
    return out


def cmd_capture_orderbook(args: argparse.Namespace) -> int:
    import requests  # type: ignore

    root = _project_root()
    filtered = Path(args.filtered)
    if not filtered.is_absolute():
        filtered = root / filtered
    if not filtered.exists():
        raise SystemExit(f"missing_filtered_tokens={filtered}")

    tokens = _load_filtered_tokens(filtered)
    if args.limit > 0:
        tokens = tokens[: args.limit]
    ts = _utc_now_iso()

    out_path = root / "local_data" / "orderbook" / f"samples_{datetime.now(timezone.utc).date().isoformat()}.jsonl"

    ok = 0
    for t in tokens:
        try:
            r = requests.get(
                "https://clob.polymarket.com/book",
                params={"token_id": t.token_id},
                timeout=args.timeout,
            )
            if r.status_code != 200:
                _append_jsonl(
                    out_path,
                    {
                        "ts_utc": ts,
                        "token_id": t.token_id,
                        "market_slug": t.market_slug,
                        "outcome": t.outcome,
                        "ok": False,
                        "status": r.status_code,
                        "error": (r.text or "")[:200],
                    },
                )
                continue
            j = r.json() or {}
        except Exception as exc:
            _append_jsonl(
                out_path,
                {
                    "ts_utc": ts,
                    "token_id": t.token_id,
                    "market_slug": t.market_slug,
                    "outcome": t.outcome,
                    "ok": False,
                    "error": str(exc)[:200],
                },
            )
            continue

        bids = j.get("bids") or []
        asks = j.get("asks") or []
        bb = bids[0] if isinstance(bids, list) and bids else {}
        ba = asks[0] if isinstance(asks, list) and asks else {}
        bb_p = _to_float(bb.get("price"))
        bb_s = _to_float(bb.get("size"))
        ba_p = _to_float(ba.get("price"))
        ba_s = _to_float(ba.get("size"))

        mid = 0.0
        spread = 0.0
        if bb_p > 0.0 and ba_p > 0.0:
            mid = (bb_p + ba_p) / 2.0
            spread = max(0.0, ba_p - bb_p)

        denom = bb_s + ba_s
        imb = (bb_s / denom) if denom > 0 else 0.5
        micro = ((bb_p * ba_s) + (ba_p * bb_s)) / denom if denom > 0.0 else mid

        _append_jsonl(
            out_path,
            {
                "ts_utc": ts,
                "token_id": t.token_id,
                "market_slug": t.market_slug,
                "outcome": t.outcome,
                "ok": True,
                "best_bid": {"price": bb_p, "size": bb_s},
                "best_ask": {"price": ba_p, "size": ba_s},
                "mid": mid,
                "microprice": micro,
                "spread": spread,
                "imbalance1": imb,
                "liquidity": t.liquidity,
                "volume24h": t.volume24h,
                "score": t.score,
            },
        )
        ok += 1

    print(json.dumps({"ok": True, "captured": ok, "wrote": str(out_path)}, ensure_ascii=False))
    return 0


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def cmd_analyze_orderbook(args: argparse.Namespace) -> int:
    root = _project_root()
    in_path = Path(args.input)
    if not in_path.is_absolute():
        in_path = root / in_path
    if not in_path.exists():
        raise SystemExit(f"missing_input={in_path}")

    rows = _load_jsonl(in_path)
    # Group by token_id and sort by timestamp.
    by_token: Dict[str, List[Tuple[float, Dict[str, Any]]]] = defaultdict(list)
    for r in rows:
        if not r.get("ok"):
            continue
        tid = str(r.get("token_id") or "").strip()
        if not tid:
            continue
        ts = str(r.get("ts_utc") or "").strip()
        try:
            # ISO parse (best-effort)
            if ts.endswith("Z"):
                ts = ts[:-1] + "+00:00"
            t = datetime.fromisoformat(ts)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            ts_f = t.timestamp()
        except Exception:
            continue
        by_token[tid].append((float(ts_f), r))
    for tid in by_token:
        by_token[tid].sort(key=lambda x: x[0])

    horizon_s = int(args.horizon_seconds)
    if horizon_s <= 0:
        raise SystemExit("--horizon-seconds must be > 0")

    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    if not thresholds:
        thresholds = [0.55, 0.6, 0.65]

    def mid_of(r: Dict[str, Any]) -> float:
        return _to_float(r.get("mid"))

    # Evaluate imbalance threshold as a directional predictor of mid move after horizon.
    results = []
    for thr in thresholds:
        long_n = long_win = 0
        short_n = short_win = 0
        skipped = 0

        for _tid, seq in by_token.items():
            ts_list = [x[0] for x in seq]
            for i, (t0, r0) in enumerate(seq):
                t_target = t0 + horizon_s
                # Find the first point >= target (linear scan is fine for local sized logs)
                j = None
                for k in range(i + 1, len(seq)):
                    if ts_list[k] >= t_target:
                        j = k
                        break
                if j is None:
                    skipped += 1
                    continue
                r1 = seq[j][1]

                m0 = mid_of(r0)
                m1 = mid_of(r1)
                if m0 <= 0.0 or m1 <= 0.0:
                    skipped += 1
                    continue
                delta = m1 - m0

                imb = _to_float(r0.get("imbalance1"))
                if imb >= thr:
                    long_n += 1
                    if delta > 0:
                        long_win += 1
                elif imb <= (1.0 - thr):
                    short_n += 1
                    if delta < 0:
                        short_win += 1

        long_acc = (long_win / long_n) if long_n else 0.0
        short_acc = (short_win / short_n) if short_n else 0.0
        tot_n = long_n + short_n
        tot_win = long_win + short_win
        acc = (tot_win / tot_n) if tot_n else 0.0
        results.append(
            {
                "threshold": thr,
                "horizon_seconds": horizon_s,
                "long": {"n": long_n, "win": long_win, "acc": round(long_acc, 6)},
                "short": {"n": short_n, "win": short_win, "acc": round(short_acc, 6)},
                "total": {"n": tot_n, "win": tot_win, "acc": round(acc, 6)},
                "skipped": skipped,
            }
        )

    results.sort(key=lambda r: (r["total"]["acc"], r["total"]["n"]), reverse=True)
    best = results[0] if results else None

    out = {
        "ok": True,
        "generated_at_utc": _utc_now_iso(),
        "input": str(in_path),
        "params": {"horizon_seconds": horizon_s, "thresholds": thresholds},
        "best": best,
        "grid": results,
    }
    out_path = root / "local_data" / "orderbook" / "analysis.json"
    _json_write(out_path, out)
    print(json.dumps({"ok": True, "wrote": str(out_path), "best": best}, ensure_ascii=False))
    return 0


def _clob_client() -> Any:
    try:
        from py_clob_client.client import ClobClient  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SystemExit(f"missing_dependency=py-clob-client err={exc}")

    root = _project_root()
    _load_env(root)

    host = (os.getenv("POLYMARKET_HOST") or "https://clob.polymarket.com").strip()
    chain_id = int((os.getenv("POLYMARKET_CHAIN_ID") or "137").strip() or "137")
    key = (os.getenv("POLYMARKET_PRIVATE_KEY") or "").strip()
    if not key:
        raise SystemExit("missing_env=POLYMARKET_PRIVATE_KEY")

    signature_type = int((os.getenv("POLYMARKET_SIGNATURE_TYPE") or "0").strip() or "0")
    funder = (os.getenv("POLYMARKET_FUNDER") or "").strip() or None

    c = ClobClient(host=host, chain_id=chain_id, key=key, signature_type=signature_type, funder=funder)
    creds = c.create_or_derive_api_creds()
    c.set_api_creds(creds)
    return c


def cmd_trade_analytics(args: argparse.Namespace) -> int:
    from py_clob_client.clob_types import TradeParams  # type: ignore

    root = _project_root()
    state_path = root / "rust_state.json"
    if not state_path.exists():
        raise SystemExit(f"missing_rust_state={state_path}")

    st = _json_load(state_path)
    slugs = st.get("traded_slugs") if isinstance(st, dict) else None
    if not isinstance(slugs, list) or not slugs:
        raise SystemExit("no_traded_slugs_in_rust_state")

    slugs_norm = [str(s).strip() for s in slugs if str(s).strip() and not str(s).strip().startswith("btc-updown-5m-")]
    if not slugs_norm:
        raise SystemExit("no_non_btc_traded_slugs")

    # Build mapping conditionId -> gamma market details.
    cond_to_market: Dict[str, Dict[str, Any]] = {}
    for slug in slugs_norm:
        try:
            row = _gamma_get_market_by_slug(slug, timeout=args.timeout)
        except Exception:
            continue
        cond = str(row.get("conditionId") or "").strip()
        if not cond:
            continue
        cond_to_market[cond] = row

    if not cond_to_market:
        raise SystemExit("no_gamma_markets_for_traded_slugs")

    # Pull user trades from CLOB.
    c = _clob_client()
    params = TradeParams(after=int(args.after) if args.after else None, before=None)
    trades = c.get_trades(params)

    # Aggregate BUY fills per token_id for markets we recognize.
    buys: Dict[str, Dict[str, Any]] = {}
    for tr in trades:
        if not isinstance(tr, dict):
            continue
        cond = str(tr.get("market") or "").strip()
        if cond not in cond_to_market:
            continue
        if str(tr.get("side") or "").upper() != "BUY":
            continue

        token_id = str(tr.get("asset_id") or "").strip()
        if not token_id:
            continue
        price = _to_float(tr.get("price"))
        size = _to_float(tr.get("size"))
        if price <= 0.0 or size <= 0.0:
            continue

        b = buys.setdefault(
            token_id,
            {
                "token_id": token_id,
                "condition_id": cond,
                "shares": 0.0,
                "cost": 0.0,
                "avg_price": 0.0,
            },
        )
        b["shares"] += size
        b["cost"] += size * price
        b["avg_price"] = (b["cost"] / b["shares"]) if b["shares"] > 0 else 0.0

    # Determine resolution payouts (0/1) when available.
    resolved_rows = []
    unresolved_rows = []
    wins = 0
    losses = 0
    realized_pnl = 0.0
    invested = 0.0

    # Build token_id -> (slug, outcome_idx, outcome_name, current_price, payout_if_resolved?)
    for token_id, b in buys.items():
        cond = b["condition_id"]
        row = cond_to_market.get(cond) or {}

        slug = str(row.get("slug") or "").strip()
        outcomes = _parse_json_maybe(row.get("outcomes")) or []
        prices = _parse_json_maybe(row.get("outcomePrices")) or []
        token_ids = _parse_json_maybe(row.get("clobTokenIds")) or []
        try:
            outcomes = list(outcomes)
            prices = [float(x) for x in prices]
            token_ids = [str(x) for x in token_ids]
        except Exception:
            outcomes, prices, token_ids = [], [], []

        idx = token_ids.index(token_id) if token_id in token_ids else -1
        outcome_name = str(outcomes[idx]) if 0 <= idx < len(outcomes) else "?"
        current_price = float(prices[idx]) if 0 <= idx < len(prices) else 0.0

        winner_idx = _gamma_resolved_winner_index(prices)
        payout = 1.0 if (winner_idx is not None and idx == winner_idx) else 0.0 if winner_idx is not None else None

        shares = float(b["shares"])
        avg_price = float(b["avg_price"])
        cost = float(b["cost"])
        invested += cost

        if payout is None:
            # Unrealized mark-to-market (best-effort).
            mtm = shares * (current_price - avg_price)
            unresolved_rows.append(
                {
                    "market_slug": slug,
                    "token_id": token_id,
                    "outcome": outcome_name,
                    "shares": round(shares, 6),
                    "avg_price": round(avg_price, 6),
                    "current_price": round(current_price, 6),
                    "unrealized_pnl": round(mtm, 6),
                }
            )
            continue

        pnl = shares * (payout - avg_price)
        realized_pnl += pnl
        if pnl > 0:
            wins += 1
        else:
            losses += 1
        resolved_rows.append(
            {
                "market_slug": slug,
                "token_id": token_id,
                "outcome": outcome_name,
                "shares": round(shares, 6),
                "avg_price": round(avg_price, 6),
                "payout": payout,
                "pnl": round(pnl, 6),
            }
        )

    win_rate = wins / max(1, wins + losses)
    roi = realized_pnl / invested if invested > 0 else 0.0

    out = {
        "ok": True,
        "generated_at_utc": _utc_now_iso(),
        "params": {
            "after": int(args.after) if args.after else None,
            "slugs": len(slugs_norm),
            "condition_ids": len(cond_to_market),
        },
        "summary": {
            "positions": len(buys),
            "resolved_positions": len(resolved_rows),
            "unresolved_positions": len(unresolved_rows),
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 6),
            "invested_usd": round(invested, 6),
            "realized_pnl_usd": round(realized_pnl, 6),
            "realized_roi": round(roi, 6),
        },
        "resolved": sorted(resolved_rows, key=lambda r: r["pnl"], reverse=True)[: int(args.top)],
        "unresolved": sorted(unresolved_rows, key=lambda r: r["unrealized_pnl"], reverse=True)[: int(args.top)],
    }

    out_path = root / "local_data" / "performance" / "performance.json"
    _json_write(out_path, out)
    print(json.dumps({"ok": True, "wrote": str(out_path), "summary": out["summary"]}, ensure_ascii=False))
    return 0


def _read_env_autotune(path: Path) -> Dict[str, str]:
    if not path.exists():
        return {}
    out: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _write_env_autotune(path: Path, kv: Dict[str, str]) -> None:
    lines = [
        "# Auto-generated by local_autopilot.py",
        f"# updated_at_utc={_utc_now_iso()}",
    ]
    for k in sorted(kv.keys()):
        lines.append(f"{k}={kv[k]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


def cmd_tune(args: argparse.Namespace) -> int:
    root = _project_root()

    perf_path = root / "local_data" / "performance" / "performance.json"
    if not perf_path.exists():
        raise SystemExit(f"missing_performance_json={perf_path} (run trade-analytics first)")
    perf = _json_load(perf_path)
    summary = perf.get("summary") if isinstance(perf, dict) else {}
    win_rate = _to_float(summary.get("win_rate"))

    # Current tuned values (if any).
    env_path = root / ".env.autotune"
    cur = _read_env_autotune(env_path)
    cur_thr = _to_float(cur.get("MISPRICING_THRESHOLD") or os.getenv("MISPRICING_THRESHOLD") or "0.03")
    cur_ticks = int(cur.get("MAKER_SAFETY_TICKS") or os.getenv("MAKER_SAFETY_TICKS") or "1")

    # Heuristic update rules (simple + stable):
    # - If win-rate is low, demand more edge (increase threshold).
    # - If win-rate is high, allow more trades (decrease threshold).
    step = float(args.threshold_step)
    thr = float(cur_thr)
    if win_rate and win_rate < float(args.target_win_rate):
        thr = min(float(args.max_threshold), thr + step)
    elif win_rate and win_rate > float(args.target_win_rate) + 0.08:
        thr = max(float(args.min_threshold), thr - step)

    # Maker safety ticks: follow rejection rate in journal (if present).
    ticks = int(cur_ticks)
    journal_dir = root / "local_data" / "journal"
    reject_rate = None
    maker_attempts = maker_rejects = 0
    if journal_dir.exists():
        # Scan the last N lines across today's file only (keeps it fast).
        day = datetime.now(timezone.utc).date().isoformat()
        jpath = journal_dir / f"rust_bot_journal_{day}.jsonl"
        if jpath.exists():
            lines = jpath.read_text(encoding="utf-8").splitlines()[- int(args.journal_tail) :]
            for line in lines:
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("kind") != "order_result":
                    continue
                if obj.get("attempt") != "maker":
                    continue
                maker_attempts += 1
                err = str(obj.get("error") or "")
                if "post-only" in err or "crosses book" in err:
                    maker_rejects += 1
            if maker_attempts:
                reject_rate = maker_rejects / maker_attempts
                if reject_rate > float(args.max_reject_rate):
                    ticks = min(int(args.max_safety_ticks), ticks + 1)
                elif reject_rate < 0.02:
                    ticks = max(int(args.min_safety_ticks), ticks - 1)

    out_kv = {
        "MISPRICING_THRESHOLD": f"{thr:.4f}".rstrip("0").rstrip("."),
        "MAKER_SAFETY_TICKS": str(int(ticks)),
    }

    changed = any(cur.get(k) != out_kv.get(k) for k in out_kv.keys())
    if changed:
        _write_env_autotune(env_path, out_kv)
    payload = {
        "ok": True,
        "wrote": str(env_path),
        "changed": bool(changed),
        "win_rate": win_rate,
        "reject_rate": reject_rate,
        "maker_attempts": maker_attempts,
        "maker_rejects": maker_rejects,
        "new": out_kv,
    }
    print(json.dumps(payload, ensure_ascii=False))

    if args.restart_bot and changed:
        # Restart local Rust bot (OpenClaw controller uses this script underneath).
        os.system(f"bash '{root / 'openclaw_control.sh'}' restart")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Local Polymarket research/backtest/tune helper (no orders placed here).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_cap = sub.add_parser("capture-orderbook", help="Capture top-of-book samples for filtered tokens.")
    p_cap.add_argument("--filtered", default="learning/polymarket_filtered_markets.json")
    p_cap.add_argument("--limit", type=int, default=200, help="How many tokens to sample (by score).")
    p_cap.add_argument("--timeout", type=int, default=15)
    p_cap.set_defaults(func=cmd_capture_orderbook)

    p_an = sub.add_parser("analyze-orderbook", help="Backtest imbalance -> mid-move predictor on captured samples.")
    p_an.add_argument(
        "--input",
        default="local_data/orderbook/samples_{day}.jsonl".format(day=datetime.now(timezone.utc).date().isoformat()),
    )
    p_an.add_argument("--horizon-seconds", type=int, default=600)
    p_an.add_argument("--thresholds", default="0.55,0.6,0.65")
    p_an.set_defaults(func=cmd_analyze_orderbook)

    p_perf = sub.add_parser("trade-analytics", help="Compute historical win-rate/PnL from CLOB fills + Gamma resolution.")
    p_perf.add_argument("--after", default="", help="Only fetch trades after this unix timestamp (seconds).")
    p_perf.add_argument("--timeout", type=int, default=20)
    p_perf.add_argument("--top", type=int, default=50)
    p_perf.set_defaults(func=cmd_trade_analytics)

    p_tune = sub.add_parser("tune", help="Write .env.autotune based on performance + journal reject rate.")
    p_tune.add_argument("--target-win-rate", type=float, default=0.55)
    p_tune.add_argument("--threshold-step", type=float, default=0.005)
    p_tune.add_argument("--min-threshold", type=float, default=0.02)
    p_tune.add_argument("--max-threshold", type=float, default=0.08)
    p_tune.add_argument("--journal-tail", type=int, default=5000)
    p_tune.add_argument("--max-reject-rate", type=float, default=0.15)
    p_tune.add_argument("--min-safety-ticks", type=int, default=0)
    p_tune.add_argument("--max-safety-ticks", type=int, default=5)
    p_tune.add_argument("--restart-bot", action="store_true")
    p_tune.set_defaults(func=cmd_tune)

    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
