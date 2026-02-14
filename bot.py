from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import argparse
import json
import logging
from pathlib import Path
import re
import time
from typing import Dict, Optional, Set, Tuple

from polymarket_bot.binance_signal import BinanceRangeSignal
from polymarket_bot.config import Settings, load_settings
from polymarket_bot.market_data import GammaClient
from polymarket_bot.notifier import TelegramNotifier
from polymarket_bot.risk import Position, RiskManager
from polymarket_bot.strategy import StrategyEngine
from polymarket_bot.trader import Trader


def _setup_logger() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def _state_path(root: Path) -> Path:
    return root / "state.json"


def _load_state(root: Path) -> Tuple[Dict[str, Position], Set[str], Optional[Dict[str, object]]]:
    path = _state_path(root)
    if not path.exists():
        return {}, set(), None
    payload = json.loads(path.read_text(encoding="utf-8"))
    out: Dict[str, Position] = {}
    for token_id, row in payload.get("positions", {}).items():
        out[token_id] = Position(**row)
    traded = set(payload.get("traded_slugs", []))
    auto = payload.get("auto_state")
    if not isinstance(auto, dict):
        auto = None
    return out, traded, auto


def _save_state(
    root: Path,
    positions: Dict[str, Position],
    traded_slugs: Set[str],
    auto_state: Optional[Dict[str, object]],
) -> None:
    path = _state_path(root)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "positions": {k: asdict(v) for k, v in positions.items()},
        "traded_slugs": sorted(traded_slugs),
    }
    if auto_state:
        payload["auto_state"] = auto_state
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _equity(settings: Settings, positions: Dict[str, Position], latest_prices: Dict[str, float]) -> float:
    cash_used = 0.0
    mtm = 0.0
    for pos in positions.values():
        cash_used += pos.notional
        mtm += pos.shares * latest_prices.get(pos.token_id, pos.avg_price)
    free_cash = settings.total_capital_usd - cash_used
    return max(0.0, free_cash) + mtm


def _merge_position(old: Position | None, token_id: str, side: str, fill_px: float, fill_shares: float) -> Position:
    if old is None:
        return Position(token_id=token_id, side=side, shares=fill_shares, avg_price=fill_px)
    new_shares = old.shares + fill_shares
    if new_shares <= 0:
        return Position(token_id=token_id, side=side, shares=0.0, avg_price=fill_px)
    new_avg = ((old.avg_price * old.shares) + (fill_px * fill_shares)) / new_shares
    return Position(token_id=token_id, side=side, shares=new_shares, avg_price=new_avg)


def run(root: Path, once: bool = False) -> None:
    settings = load_settings(root)
    notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
    gamma = GammaClient()
    strategy = StrategyEngine(
        momentum_lookback=settings.momentum_lookback,
        meanrev_lookback=settings.meanrev_lookback,
        meanrev_z_threshold=settings.meanrev_z_threshold,
        min_edge=settings.min_edge,
    )
    risk = RiskManager(
        total_capital_usd=settings.total_capital_usd,
        max_order_usd=settings.max_order_usd,
        max_drawdown_pct=settings.max_drawdown_pct,
        max_open_positions=settings.max_open_positions,
    )
    trader = Trader(settings)
    binance = BinanceRangeSignal(lookback=settings.binance_range_lookback)

    positions, traded_slugs, auto_state = _load_state(root)
    log = logging.getLogger("bot")
    non_tradable_notified: set[str] = set()
    low_fund_notified = False
    no_market_notified = False

    notifier.send(
        f"Polymarket bot started. mode={'DRY' if settings.dry_run else 'LIVE'} polls={settings.poll_seconds}s auto_btc_5m={settings.auto_btc_5m}"
    )
    if not settings.dry_run:
        c = trader.get_collateral_status()
        if c.balance_usd < settings.max_order_usd or c.allowance_usd < settings.max_order_usd:
            low_fund_notified = True
            notifier.send(
                "Insufficient collateral/allowance for live order: "
                f"balance={c.balance_usd:.4f}, allowance={c.allowance_usd:.4f}, required>={settings.max_order_usd:.4f}"
            )
            log.warning(
                "insufficient_funds_on_start balance=%.6f allowance=%.6f required=%.6f",
                c.balance_usd,
                c.allowance_usd,
                settings.max_order_usd,
            )

    while True:
        try:
            if settings.auto_btc_5m:
                # If we have an active AUTO position, manage it first (stop-loss, take-profit, time-based exit)
                if auto_state:
                    slug = str(auto_state.get("slug") or "").strip()
                    pos_token_id = str(auto_state.get("token_id") or "").strip()
                    side = str(auto_state.get("side") or "").strip().upper()
                    market_open_ts = int(auto_state.get("market_open_ts") or 0)
                    entry_ts = int(auto_state.get("entry_ts") or 0)

                    if not slug or not pos_token_id or not side:
                        notifier.send("AUTO state malformed; clearing auto_state and continuing.")
                        auto_state = None
                        _save_state(root, positions, traded_slugs, auto_state)
                        if once:
                            break
                        time.sleep(settings.poll_seconds)
                        continue

                    url = f"https://polymarket.com/event/{slug}"
                    try:
                        snap = gamma.fetch_market(url, side, fallback_name=slug)
                    except Exception as exc:
                        log.warning("auto manage: failed to fetch market slug=%s (%s)", slug, exc)
                        notifier.send(f"AUTO manage: failed to fetch market slug={slug}: {exc}")
                        if once:
                            break
                        time.sleep(settings.poll_seconds)
                        continue

                    pos = positions.get(pos_token_id)
                    if not pos:
                        notifier.send(f"AUTO state missing position token_id={pos_token_id}; clearing auto_state.")
                        auto_state = None
                        _save_state(root, positions, traded_slugs, auto_state)
                        if once:
                            break
                        time.sleep(settings.poll_seconds)
                        continue

                    now_ts = int(time.time())
                    latest_prices = {pos.token_id: snap.price}

                    # Risk exits
                    if settings.allow_stop_loss and risk.hit_stop_loss(pos, snap.price, settings.stop_loss_pct):
                        res = trader.sell(snap, pos.shares)
                        if res.ok:
                            pnl = (res.avg_price - pos.avg_price) * pos.shares
                            positions.pop(pos.token_id, None)
                            traded_slugs.add(slug)
                            notifier.send(
                                f"AUTO STOP LOSS SELL\nslug={slug}\npx={res.avg_price:.4f} size={pos.shares:.4f} pnl={pnl:.4f}"
                            )
                            auto_state = None
                            _save_state(root, positions, traded_slugs, auto_state)
                            if once:
                                break
                            time.sleep(settings.poll_seconds)
                            continue

                    if risk.hit_take_profit(pos, snap.price, settings.take_profit_pct):
                        res = trader.sell(snap, pos.shares)
                        if res.ok:
                            pnl = (res.avg_price - pos.avg_price) * pos.shares
                            positions.pop(pos.token_id, None)
                            traded_slugs.add(slug)
                            notifier.send(
                                f"AUTO TAKE PROFIT SELL\nslug={slug}\npx={res.avg_price:.4f} size={pos.shares:.4f} pnl={pnl:.4f}"
                            )
                            auto_state = None
                            _save_state(root, positions, traded_slugs, auto_state)
                            if once:
                                break
                            time.sleep(settings.poll_seconds)
                            continue

                    # Time-based exit to avoid holding through market close.
                    # For btc-updown-5m slugs, we use the embedded unix timestamp when available.
                    base_ts = market_open_ts or entry_ts
                    if settings.auto_max_hold_seconds > 0 and base_ts > 0:
                        if now_ts >= base_ts + settings.auto_max_hold_seconds:
                            res = trader.sell(snap, pos.shares)
                            if res.ok:
                                pnl = (res.avg_price - pos.avg_price) * pos.shares
                                positions.pop(pos.token_id, None)
                                traded_slugs.add(slug)
                                notifier.send(
                                    f"AUTO TIME EXIT SELL\nslug={slug}\npx={res.avg_price:.4f} size={pos.shares:.4f} pnl={pnl:.4f}"
                                )
                                auto_state = None
                                _save_state(root, positions, traded_slugs, auto_state)
                                if once:
                                    break
                                time.sleep(settings.poll_seconds)
                                continue

                    # Persist heartbeat and wait for next cycle.
                    _save_state(root, positions, traded_slugs, auto_state)
                    log.info(
                        "auto manage hold slug=%s side=%s px=%.4f shares=%.4f",
                        slug,
                        side,
                        snap.price,
                        pos.shares,
                    )
                    if once:
                        break
                    time.sleep(settings.poll_seconds)
                    continue

                try:
                    latest_slug = gamma.fetch_latest_btc_updown_5m_slug()
                    no_market_notified = False
                except Exception as exc:
                    log.warning("auto mode: no tradable btc-updown-5m market (%s)", exc)
                    if not no_market_notified:
                        notifier.send("AUTO mode: no tradable btc-updown-5m market right now; waiting next cycle.")
                        no_market_notified = True
                    if once:
                        break
                    time.sleep(settings.poll_seconds)
                    continue
                if latest_slug in traded_slugs:
                    log.info("auto mode: already traded slug=%s", latest_slug)
                    if once:
                        break
                    time.sleep(settings.poll_seconds)
                    continue

                sig = binance.get_direction()
                target_side = "UP" if sig.direction == "UP" else "DOWN"
                url = f"https://polymarket.com/event/{latest_slug}"

                m = re.match(r"btc-updown-5m-(\d+)$", latest_slug)
                market_open_ts = 0
                if m and settings.open_entry_window_seconds > 0:
                    market_open_ts = int(m.group(1))
                    now_ts = int(time.time())
                    if now_ts < market_open_ts:
                        log.info("auto mode: market not open yet slug=%s", latest_slug)
                        if once:
                            break
                        time.sleep(settings.poll_seconds)
                        continue
                    if now_ts > market_open_ts + settings.open_entry_window_seconds:
                        traded_slugs.add(latest_slug)
                        notifier.send(
                            f"AUTO skip slug={latest_slug}: missed open window ({settings.open_entry_window_seconds}s)."
                        )
                        _save_state(root, positions, traded_slugs, auto_state)
                        if once:
                            break
                        time.sleep(settings.poll_seconds)
                        continue

                snap = gamma.fetch_market(url, target_side, fallback_name=latest_slug)
                if snap.closed or not snap.active or not snap.accepting_orders:
                    log.warning(
                        "auto mode market not tradable slug=%s active=%s closed=%s accepting=%s",
                        snap.slug,
                        snap.active,
                        snap.closed,
                        snap.accepting_orders,
                    )
                    if once:
                        break
                    time.sleep(settings.poll_seconds)
                    continue

                if not settings.dry_run:
                    c = trader.get_collateral_status()
                    if c.balance_usd < settings.max_order_usd or c.allowance_usd < settings.max_order_usd:
                        if not low_fund_notified:
                            notifier.send(
                                "AUTO BUY skipped: insufficient collateral/allowance "
                                f"(balance={c.balance_usd:.4f}, allowance={c.allowance_usd:.4f}, required>={settings.max_order_usd:.4f})"
                            )
                            low_fund_notified = True
                        if once:
                            break
                        time.sleep(settings.poll_seconds)
                        continue
                    if low_fund_notified:
                        notifier.send(
                            f"Funds restored: balance={c.balance_usd:.4f}, allowance={c.allowance_usd:.4f}. AUTO BUY re-enabled."
                        )
                        low_fund_notified = False

                eq = _equity(settings, positions, {snap.token_id: snap.price})
                decision = risk.can_open(eq, len(positions))
                if decision.allowed:
                    res = trader.buy(snap, decision.order_usd)
                    if res.ok:
                        positions[snap.token_id] = _merge_position(
                            positions.get(snap.token_id), snap.token_id, snap.side, res.avg_price, res.shares
                        )
                        auto_state = {
                            "slug": latest_slug,
                            "side": target_side,
                            "token_id": snap.token_id,
                            "market_open_ts": market_open_ts,
                            "entry_ts": int(time.time()),
                        }
                        notifier.send(
                            f"AUTO BUY {target_side}\n{snap.market_name}\nslug={latest_slug}\n"
                            f"px={res.avg_price:.4f} usd={decision.order_usd:.4f} shares={res.shares:.4f}\n{sig.reason}"
                        )
                        log.info("auto buy placed slug=%s side=%s reason=%s", latest_slug, target_side, sig.reason)
                else:
                    log.warning("auto buy blocked by risk: %s", decision.reason)

                _save_state(root, positions, traded_slugs, auto_state)
                if once:
                    break
                time.sleep(settings.poll_seconds)
                continue

            latest_prices: Dict[str, float] = {}
            for market in settings.markets:
                snap = gamma.fetch_market(market.url, market.side, market.name)
                if snap.closed or not snap.active or not snap.accepting_orders:
                    key = snap.slug
                    msg = (
                        f"market_not_tradable slug={snap.slug} "
                        f"active={snap.active} closed={snap.closed} accepting_orders={snap.accepting_orders}"
                    )
                    log.warning(msg)
                    if key not in non_tradable_notified:
                        notifier.send(f"Skip market: {msg}")
                        non_tradable_notified.add(key)
                    continue

                latest_prices[snap.token_id] = snap.price
                pos = positions.get(snap.token_id)

                # hard risk exits
                if pos and settings.allow_stop_loss and risk.hit_stop_loss(pos, snap.price, settings.stop_loss_pct):
                    res = trader.sell(snap, pos.shares)
                    if res.ok:
                        pnl = (res.avg_price - pos.avg_price) * pos.shares
                        positions.pop(snap.token_id, None)
                        notifier.send(
                            f"STOP LOSS SELL\n{snap.market_name}\npx={res.avg_price:.4f} size={pos.shares:.4f} pnl={pnl:.4f}"
                        )
                        continue

                if pos and risk.hit_take_profit(pos, snap.price, settings.take_profit_pct):
                    res = trader.sell(snap, pos.shares)
                    if res.ok:
                        pnl = (res.avg_price - pos.avg_price) * pos.shares
                        positions.pop(snap.token_id, None)
                        notifier.send(
                            f"TAKE PROFIT SELL\n{snap.market_name}\npx={res.avg_price:.4f} size={pos.shares:.4f} pnl={pnl:.4f}"
                        )
                        continue

                sig = strategy.update_and_signal(snap, has_position=bool(pos))
                log.info(
                    "signal market=%s side=%s px=%.4f action=%s reason=%s",
                    snap.slug,
                    snap.side,
                    snap.price,
                    sig.action,
                    sig.reason,
                )

                if sig.action == "BUY":
                    if not settings.dry_run:
                        c = trader.get_collateral_status()
                        if c.balance_usd < settings.max_order_usd or c.allowance_usd < settings.max_order_usd:
                            if not low_fund_notified:
                                notifier.send(
                                    "BUY skipped: insufficient collateral/allowance "
                                    f"(balance={c.balance_usd:.4f}, allowance={c.allowance_usd:.4f}, required>={settings.max_order_usd:.4f})"
                                )
                                low_fund_notified = True
                            log.warning(
                                "buy_skipped_low_funds balance=%.6f allowance=%.6f required=%.6f",
                                c.balance_usd,
                                c.allowance_usd,
                                settings.max_order_usd,
                            )
                            continue
                        if low_fund_notified:
                            notifier.send(
                                f"Funds restored: balance={c.balance_usd:.4f}, allowance={c.allowance_usd:.4f}. BUY re-enabled."
                            )
                            low_fund_notified = False

                    eq = _equity(settings, positions, latest_prices)
                    decision = risk.can_open(eq, len(positions))
                    if not decision.allowed:
                        continue
                    if pos and not settings.allow_add:
                        continue
                    res = trader.buy(snap, decision.order_usd)
                    if res.ok:
                        positions[snap.token_id] = _merge_position(pos, snap.token_id, snap.side, res.avg_price, res.shares)
                        notifier.send(
                            f"BUY\n{snap.market_name}\npx={res.avg_price:.4f} usd={decision.order_usd:.4f} shares={res.shares:.4f}\n{sig.reason}"
                        )

                elif sig.action == "SELL" and pos:
                    res = trader.sell(snap, pos.shares)
                    if res.ok:
                        pnl = (res.avg_price - pos.avg_price) * pos.shares
                        positions.pop(snap.token_id, None)
                        notifier.send(
                            f"SELL\n{snap.market_name}\npx={res.avg_price:.4f} size={pos.shares:.4f} pnl={pnl:.4f}\n{sig.reason}"
                        )

            _save_state(root, positions, traded_slugs, auto_state)
            if once:
                break
            time.sleep(settings.poll_seconds)

        except KeyboardInterrupt:
            notifier.send("Polymarket bot stopped by user")
            break
        except Exception as exc:
            log.exception("loop error")
            notifier.send(f"Bot error: {exc}")
            time.sleep(max(5, settings.poll_seconds // 2))


if __name__ == "__main__":
    _setup_logger()
    parser = argparse.ArgumentParser(description="Polymarket auto trader")
    parser.add_argument("--once", action="store_true", help="Run one loop and exit")
    args = parser.parse_args()
    run(Path(__file__).resolve().parent, once=args.once)
