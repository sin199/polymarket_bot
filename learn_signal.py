#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

import requests
from dotenv import load_dotenv


@dataclass
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float


def fetch_klines(symbol: str, interval: str, bars: int, timeout: int) -> List[Candle]:
    resp = requests.get(
        "https://api.binance.com/api/v3/klines",
        params={"symbol": symbol, "interval": interval, "limit": bars},
        timeout=timeout,
    )
    resp.raise_for_status()
    rows = resp.json()
    out: List[Candle] = []
    for row in rows:
        out.append(
            Candle(
                open_time=int(row[0]),
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
            )
        )
    return out


def predict_direction(entry: Candle, ref: List[Candle]) -> str:
    r_high = max(x.high for x in ref)
    r_low = min(x.low for x in ref)

    long_ok = entry.low <= r_low and entry.close >= r_low
    short_ok = entry.high >= r_high and entry.close <= r_high

    if long_ok and not short_ok:
        return "UP"
    if short_ok and not long_ok:
        return "DOWN"
    if entry.close >= entry.open:
        return "UP"
    return "DOWN"


def next_bar_direction(next_bar: Candle) -> str:
    return "UP" if next_bar.close >= next_bar.open else "DOWN"


def accuracy(pairs: List[Tuple[str, str]]) -> float:
    if not pairs:
        return 0.0
    hit = sum(1 for p, y in pairs if p == y)
    return hit / len(pairs)


def evaluate_lookback(candles: List[Candle], lookback: int, holdout_pct: float) -> Dict[str, float]:
    pairs: List[Tuple[str, str]] = []
    for i in range(lookback, len(candles) - 1):
        pred = predict_direction(candles[i], candles[i - lookback : i])
        actual = next_bar_direction(candles[i + 1])
        pairs.append((pred, actual))

    split = int(len(pairs) * (1.0 - holdout_pct))
    split = max(1, min(split, len(pairs)))
    train = pairs[:split]
    test = pairs[split:]

    train_acc = accuracy(train)
    test_acc = accuracy(test)

    # Bias slightly toward out-of-sample performance while keeping train stability.
    score = test_acc * 0.9 + train_acc * 0.1
    return {
        "lookback": float(lookback),
        "samples_total": float(len(pairs)),
        "samples_train": float(len(train)),
        "samples_test": float(len(test)),
        "train_acc": train_acc,
        "test_acc": test_acc,
        "score": score,
    }


def upsert_env_key(env_path: Path, key: str, value: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines()
    out: List[str] = []
    found = False
    for line in lines:
        if line.startswith(f"{key}="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={value}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Learn better Binance signal lookback from historical candles.")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--interval", default="15m")
    parser.add_argument("--bars", type=int, default=1000)
    parser.add_argument("--holdout-pct", type=float, default=0.2)
    parser.add_argument("--candidates", default="8,10,12,15,20,24,30,36,48")
    parser.add_argument("--min-gain", type=float, default=0.01, help="Minimum score improvement to apply.")
    parser.add_argument("--apply", action="store_true", help="Apply best lookback to .env if improved.")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    env_path = root / ".env"
    load_dotenv(env_path)

    current = int(os.getenv("BINANCE_RANGE_LOOKBACK", "20"))
    candidates = [int(x.strip()) for x in args.candidates.split(",") if x.strip()]
    if current not in candidates:
        candidates.append(current)

    candles = fetch_klines(args.symbol, args.interval, args.bars, timeout=15)
    if len(candles) < max(candidates) + 2:
        raise RuntimeError(
            f"Not enough candles={len(candles)} for max lookback={max(candidates)}. Increase --bars."
        )

    results = [evaluate_lookback(candles, lb, args.holdout_pct) for lb in sorted(set(candidates))]
    results_sorted = sorted(results, key=lambda x: (x["score"], x["test_acc"]), reverse=True)

    best = results_sorted[0]
    current_row = next(x for x in results if int(x["lookback"]) == current)
    gain = best["score"] - current_row["score"]

    report = {
        "symbol": args.symbol,
        "interval": args.interval,
        "bars": args.bars,
        "holdout_pct": args.holdout_pct,
        "current_lookback": current,
        "best_lookback": int(best["lookback"]),
        "score_gain": gain,
        "applied": False,
        "results": results_sorted,
    }

    if args.apply and int(best["lookback"]) != current and gain >= args.min_gain:
        upsert_env_key(env_path, "BINANCE_RANGE_LOOKBACK", str(int(best["lookback"])))
        report["applied"] = True

    out_dir = root / "learning"
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "latest_signal_learning_report.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"current={current} score={current_row['score']:.4f} "
        f"best={int(best['lookback'])} score={best['score']:.4f} "
        f"gain={gain:.4f} applied={report['applied']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

