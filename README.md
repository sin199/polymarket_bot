# Polymarket Auto Trader (Single-side, short-term/day-trade)

This bot runs an automated loop for selected Polymarket markets:
- Reads market snapshots from Gamma API (by market URL/slug)
- Generates mixed signals (momentum + mean-reversion)
- Applies risk limits (capital/order size/drawdown)
- Places orders via Polymarket CLOB client (`py-clob-client`)
- Sends all events to Telegram

## Important
- Start with `DRY_RUN=true`.
- Live execution (`DRY_RUN=false`) can lose funds if config is wrong.
- You must test with tiny size first.

## Files
- `bot.py`: main loop
- `.env`: secrets and risk/strategy params
- `config.yaml`: market URLs and side (`YES` or `NO`)
- `state.json`: local position state

## Quick start (macOS/Linux)

```bash
cd /Users/xyu/Documents/New\ project/polymarket_bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cp config.example.yaml config.yaml
python bot.py
```

## Required edits
1. Fill `.env`:
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `POLYMARKET_PRIVATE_KEY` (only when `DRY_RUN=false`)

2. Fill `config.yaml`:
- Replace example URLs with real Polymarket market URLs
- Keep `side: "YES"` (single-side mode) unless you want `NO`

## Run modes
- `DRY_RUN=true`: signals + pseudo fills + Telegram alerts, no real order posted
- `DRY_RUN=false`: submit live orders to CLOB

## Learning-only scripts (no orders)

1. Learn tradable category universe:
```bash
python /Users/xyu/Documents/New\ project/polymarket_bot/learn_categories.py
```

2. Learn high-performing wallet patterns from leaderboard + activity:
```bash
python /Users/xyu/Documents/New\ project/polymarket_bot/learn_top_traders.py
```

3. Build a daily snapshot of top tradable markets (market-level data):
```bash
python /Users/xyu/Documents/New\ project/polymarket_bot/learn_market_snapshot.py --top-markets 1000 --top-per-tag 200
```

Outputs are written to:
- `/Users/xyu/Documents/New project/polymarket_bot/learning/polymarket_categories_snapshot.json`
- `/Users/xyu/Documents/New project/polymarket_bot/learning/polymarket_top_trader_patterns.json`
- `/Users/xyu/Documents/New project/polymarket_bot/learning/polymarket_top_trader_patterns.md`
- `/Users/xyu/Documents/New project/polymarket_bot/learning/polymarket_daily_market_snapshot.json`
- `/Users/xyu/Documents/New project/polymarket_bot/learning/polymarket_daily_market_snapshot.md`

These scripts do not place orders.

## Cloud Daily Learning (GitHub Actions)

If you push this folder as a GitHub repo, the workflow:
- `.github/workflows/polymarket_market_data_daily.yml`

will run daily and commit updated `learning/*.json` and `learning/*.md` back to the repo.

Local consumption options:
1. `git pull` in your local clone.
2. Download artifacts without git:
```bash
python /Users/xyu/Documents/New\ project/polymarket_bot/sync_learning_from_github.py --repo OWNER/REPO --branch main --path-prefix learning --dest learning
```
If the GitHub repo is private, this will fall back to the GitHub API and requires either:
- `gh auth login` on this machine, or
- `GH_TOKEN` / `GITHUB_TOKEN`, or
- passing `--token`.

## Strategy defaults
- Entry: positive momentum while not overbought by z-score
- Exit: momentum reversal or stretched z-score
- Hard exits: stop-loss / take-profit

Tune in `.env`:
- `MOMENTUM_LOOKBACK`
- `MEANREV_LOOKBACK`
- `MEANREV_Z_THRESHOLD`
- `MIN_EDGE`
- `STOP_LOSS_PCT`
- `TAKE_PROFIT_PCT`

## Notes on CLOB keys
If your wallet mode is not plain EOA, set:
- `POLYMARKET_FUNDER`
- `POLYMARKET_SIGNATURE_TYPE`

## VPS / long-running
For 24/7, run with `pm2`:

```bash
npm i -g pm2
pm2 start "python /Users/xyu/Documents/New\\ project/polymarket_bot/bot.py" --name polymarket-bot
pm2 save
```

## OpenClaw Managed Control (single instance)

Use OpenClaw agent as the control plane:

```bash
python /Users/xyu/Documents/New\ project/polymarket_bot/openclaw_agent_trade.py start
python /Users/xyu/Documents/New\ project/polymarket_bot/openclaw_agent_trade.py status
python /Users/xyu/Documents/New\ project/polymarket_bot/openclaw_agent_trade.py stop
python /Users/xyu/Documents/New\ project/polymarket_bot/openclaw_agent_trade.py restart
```

Direct local controller used under the hood:

```bash
bash /Users/xyu/Documents/New\ project/polymarket_bot/openclaw_control.sh status
```

## Rust Bot (10-minute loop)

The OpenClaw controller runs the Rust bot binary:
- `/Users/xyu/Documents/New project/polymarket_bot/rust_bot/target/release/polymarket_rust_bot`

Run one cycle locally:
```bash
cd /Users/xyu/Documents/New\ project/polymarket_bot
DRY_RUN=true ./rust_bot/target/release/polymarket_rust_bot --once
```

Key env knobs (in `.env`):
- `LOOP_SECONDS` (default `600`)
- `SCAN_TARGET_MARKETS` (clamped `500-1000`)
- `VALUE_MARKETS` (how many markets get LLM fair-value calls)
- `MISPRICING_THRESHOLD` (default `0.08`)
- `MAX_KELLY_FRACTION` (default `0.06`)
- `MIN_ORDER_USD` (default `1.0`)
