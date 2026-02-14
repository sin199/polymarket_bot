use anyhow::{anyhow, Context, Result};
use clap::Parser;
use chrono::{DateTime, Utc};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;
use tokio::process::Command;
use tracing::{info, warn};

#[derive(Parser, Debug)]
#[command(name = "polymarket_rust_bot")]
struct Args {
    /// Run a single 10-minute cycle and exit.
    #[arg(long)]
    once: bool,
}

#[derive(Debug, Clone)]
struct BotConfig {
    dry_run: bool,
    loop_seconds: u64,
    cycle_error_backoff_seconds: u64,

    scan_target_markets: usize,
    scan_event_page_limit: usize,
    scan_max_pages: usize,
    mispricing_threshold: f64,
    maker_safety_ticks: usize,

    total_capital_usd: f64,
    min_order_usd: f64,
    max_order_usd: f64,
    max_kelly_fraction: f64,
    max_trades_per_cycle: usize,

    intraday_only: bool,
    intraday_max_hours: i64,
    intraday_min_markets: usize,

    allowed_event_tag_slugs: HashSet<String>,
    allow_btc_updown_5m: bool,
    btc_updown_5m_prefix: String,
    btc_updown_5m_windows: usize,
    btc5m_min_fair_prob: f64,
    btc5m_min_elapsed_seconds: i64,
    btc5m_min_time_left_seconds: i64,
    btc5m_sigma_floor_1m: f64,
    btc5m_sigma_mult: f64,

    llm_batch_size: usize,
    llm_mode: LlmMode,
    openclaw_agent: String,
    openclaw_session_id: String,
    openclaw_timeout_seconds: u64,
    openclaw_thinking: String,

    ollama_url: String,
    ollama_model: String,
    ollama_timeout_seconds: u64,
    ollama_temperature: f64,
    ollama_num_predict: Option<u32>,
    ollama_num_ctx: Option<u32>,

    anthropic_api_key: Option<String>,
    anthropic_model: String,
    anthropic_max_tokens: u32,

    enable_auto_claim: bool,
    claim_max_per_cycle: usize,
}

#[derive(Debug, Clone, Copy)]
enum LlmMode {
    Openclaw,
    Ollama,
    Anthropic,
}

impl BotConfig {
    fn from_env() -> Result<Self> {
        let dry_run = env_bool("DRY_RUN", false);
        let loop_seconds = env_u64("LOOP_SECONDS", 600);
        let cycle_error_backoff_seconds = env_u64("CYCLE_ERROR_BACKOFF_SECONDS", 60).clamp(5, 3600);

        let scan_target_markets = env_usize("SCAN_TARGET_MARKETS", 800).clamp(500, 1000);
        let scan_event_page_limit = env_usize("SCAN_EVENT_PAGE_LIMIT", 500).clamp(50, 500);
        let scan_max_pages = env_usize("SCAN_MAX_PAGES", 10).clamp(1, 50);
        let mispricing_threshold = env_f64("MISPRICING_THRESHOLD", 0.08).clamp(0.0, 0.5);
        let maker_safety_ticks = env_usize("MAKER_SAFETY_TICKS", 1).clamp(0, 20);

        let total_capital_usd = env_f64("TOTAL_CAPITAL_USD", 50.0).max(0.0);
        let min_order_usd = env_f64("MIN_ORDER_USD", 1.0).max(0.0);
        let max_order_usd = env_f64("MAX_ORDER_USD", total_capital_usd * 0.06).max(0.0);
        let max_kelly_fraction = env_f64("MAX_KELLY_FRACTION", 0.06).clamp(0.0, 1.0);
        let max_trades_per_cycle = env_usize("MAX_TRADES_PER_CYCLE", 1).clamp(0, 20);

        let intraday_only = env_bool("INTRADAY_ONLY", true);
        let intraday_max_hours = env_u64("INTRADAY_MAX_HOURS", 24).clamp(1, 168) as i64;
        let intraday_min_markets = env_usize("INTRADAY_MIN_MARKETS", 5)
            .min(scan_target_markets)
            .min(1000);

        let allowed_event_tag_slugs_raw = std::env::var("ALLOWED_EVENT_TAG_SLUGS").unwrap_or_else(|_| {
            "sports,weather,climate,climate-change,climate-science".to_string()
        });
        let allowed_event_tag_slugs: HashSet<String> = allowed_event_tag_slugs_raw
            .split(',')
            .map(|s| s.trim().to_lowercase())
            .filter(|s| !s.is_empty())
            .collect();
        let allow_btc_updown_5m = env_bool("ALLOW_BTC_UPDOWN_5M", false);
        let btc_updown_5m_prefix = std::env::var("BTC_UPDOWN_5M_PREFIX")
            .unwrap_or_else(|_| "btc-updown-5m-".to_string());
        let btc_updown_5m_windows = env_usize("BTC_UPDOWN_5M_WINDOWS", 6).clamp(1, 288);
        let btc5m_min_fair_prob = env_f64("BTC5M_MIN_FAIR_PROB", 0.58).clamp(0.5, 0.99);
        let btc5m_min_elapsed_seconds = env_u64("BTC5M_MIN_ELAPSED_SECONDS", 60).clamp(0, 240) as i64;
        let btc5m_min_time_left_seconds = env_u64("BTC5M_MIN_TIME_LEFT_SECONDS", 60).clamp(0, 240) as i64;
        let btc5m_sigma_floor_1m = env_f64("BTC5M_SIGMA_FLOOR_1M", 0.0007).clamp(1e-6, 0.02);
        let btc5m_sigma_mult = env_f64("BTC5M_SIGMA_MULT", 1.5).clamp(0.5, 10.0);

        let llm_batch_size = env_usize("LLM_BATCH_SIZE", 20).clamp(1, 50);
        let llm_mode_raw = std::env::var("LLM_MODE")
            .unwrap_or_else(|_| "openclaw".to_string())
            .to_lowercase();
        let llm_mode = match llm_mode_raw.as_str() {
            "openclaw" => LlmMode::Openclaw,
            "ollama" => LlmMode::Ollama,
            "anthropic" | "claude" => LlmMode::Anthropic,
            other => {
                return Err(anyhow!(
                    "unsupported LLM_MODE={other} (use openclaw, ollama, or anthropic)"
                ))
            }
        };
        let openclaw_agent = std::env::var("OPENCLAW_AGENT").unwrap_or_else(|_| "main".to_string());
        let openclaw_session_id =
            std::env::var("OPENCLAW_SESSION_ID").unwrap_or_else(|_| new_uuid_like());
        let openclaw_timeout_seconds = env_u64("OPENCLAW_TIMEOUT_SECONDS", 90).clamp(10, 600);
        let openclaw_thinking_raw =
            std::env::var("OPENCLAW_THINKING").unwrap_or_else(|_| "off".to_string());
        let openclaw_thinking = match openclaw_thinking_raw.to_lowercase().as_str() {
            "off" | "minimal" | "low" | "medium" | "high" => openclaw_thinking_raw.to_lowercase(),
            _ => "off".to_string(),
        };

        let anthropic_api_key = std::env::var("ANTHROPIC_API_KEY").ok().filter(|s| !s.is_empty());
        let anthropic_model = std::env::var("ANTHROPIC_MODEL")
            .unwrap_or_else(|_| "claude-3-5-sonnet-20240620".to_string());
        let anthropic_max_tokens = env_u64("ANTHROPIC_MAX_TOKENS", 1024).clamp(128, 4096) as u32;

        let enable_auto_claim = env_bool("ENABLE_AUTO_CLAIM", true);
        let claim_max_per_cycle = env_usize("CLAIM_MAX_PER_CYCLE", 1).clamp(0, 20);

        let ollama_url =
            std::env::var("OLLAMA_URL").unwrap_or_else(|_| "http://localhost:11434".to_string());
        let ollama_model =
            std::env::var("OLLAMA_MODEL").unwrap_or_else(|_| "llama3.2:latest".to_string());
        let ollama_timeout_seconds = env_u64("OLLAMA_TIMEOUT_SECONDS", 120).clamp(10, 600);
        let ollama_temperature = env_f64("OLLAMA_TEMPERATURE", 0.0).clamp(0.0, 2.0);
        let ollama_num_predict = std::env::var("OLLAMA_NUM_PREDICT")
            .ok()
            .and_then(|v| v.parse::<u32>().ok())
            .filter(|v| *v > 0);
        let ollama_num_ctx = std::env::var("OLLAMA_NUM_CTX")
            .ok()
            .and_then(|v| v.parse::<u32>().ok())
            .filter(|v| *v > 0);

        if matches!(llm_mode, LlmMode::Anthropic) && anthropic_api_key.is_none() {
            return Err(anyhow!("LLM_MODE=anthropic but ANTHROPIC_API_KEY is not set"));
        }

        Ok(Self {
            dry_run,
            loop_seconds,
            cycle_error_backoff_seconds,
            scan_target_markets,
            scan_event_page_limit,
            scan_max_pages,
            mispricing_threshold,
            maker_safety_ticks,
            total_capital_usd,
            min_order_usd,
            max_order_usd,
            max_kelly_fraction,
            max_trades_per_cycle,
            intraday_only,
            intraday_max_hours,
            intraday_min_markets,
            allowed_event_tag_slugs,
            allow_btc_updown_5m,
            btc_updown_5m_prefix,
            btc_updown_5m_windows,
            btc5m_min_fair_prob,
            btc5m_min_elapsed_seconds,
            btc5m_min_time_left_seconds,
            btc5m_sigma_floor_1m,
            btc5m_sigma_mult,
            llm_batch_size,
            llm_mode,
            openclaw_agent,
            openclaw_session_id,
            openclaw_timeout_seconds,
            openclaw_thinking,
            ollama_url,
            ollama_model,
            ollama_timeout_seconds,
            ollama_temperature,
            ollama_num_predict,
            ollama_num_ctx,
            anthropic_api_key,
            anthropic_model,
            anthropic_max_tokens,
            enable_auto_claim,
            claim_max_per_cycle,
        })
    }
}

#[derive(Debug, Serialize, Deserialize, Default)]
struct RustState {
    #[serde(default)]
    updated_at: Option<String>,
    #[serde(default)]
    traded_slugs: Vec<String>,
    #[serde(default)]
    claimed_slugs: Vec<String>,
}

fn rust_state_path(project_root: &Path) -> PathBuf {
    project_root.join("rust_state.json")
}

fn load_rust_state(path: &Path) -> RustState {
    let Ok(txt) = fs::read_to_string(path) else {
        return RustState::default();
    };
    serde_json::from_str::<RustState>(&txt).unwrap_or_default()
}

fn save_rust_state(path: &Path, state: &RustState) -> Result<()> {
    let tmp = path.with_extension("json.tmp");
    let txt = serde_json::to_string_pretty(state).context("serialize rust state")?;
    fs::write(&tmp, txt).context("write rust state tmp")?;
    fs::rename(&tmp, path).context("replace rust state")?;
    Ok(())
}

fn record_traded_slug(project_root: &Path, market_slug: &str) -> Result<()> {
    if market_slug.trim().is_empty() {
        return Ok(());
    }
    let path = rust_state_path(project_root);
    let mut st = load_rust_state(&path);
    if !st.traded_slugs.iter().any(|s| s == market_slug) {
        st.traded_slugs.push(market_slug.to_string());
    }
    st.updated_at = Some(Utc::now().to_rfc3339());
    save_rust_state(&path, &st)?;
    Ok(())
}

fn journal_append(project_root: &Path, record: &Value) {
    let day = Utc::now().format("%Y-%m-%d").to_string();
    let path = project_root
        .join("local_data")
        .join("journal")
        .join(format!("rust_bot_journal_{day}.jsonl"));
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(&path) else {
        return;
    };
    let Ok(line) = serde_json::to_string(record) else {
        return;
    };
    let _ = writeln!(f, "{line}");
}

fn new_uuid_like() -> String {
    // Avoid adding a UUID crate just for this.
    format!("rustbot-{}", Utc::now().timestamp())
}

fn env_bool(key: &str, default: bool) -> bool {
    match std::env::var(key) {
        Ok(v) => matches!(v.to_lowercase().as_str(), "1" | "true" | "yes" | "y" | "on"),
        Err(_) => default,
    }
}

fn env_f64(key: &str, default: f64) -> f64 {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse::<f64>().ok())
        .unwrap_or(default)
}

fn env_u64(key: &str, default: u64) -> u64 {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(default)
}

fn env_usize(key: &str, default: usize) -> usize {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse::<usize>().ok())
        .unwrap_or(default)
}

#[derive(Debug, Clone)]
struct MarketRecord {
    event_slug: String,
    market_slug: String,
    question: String,
    outcomes: Vec<String>,
    prices: Vec<f64>,
    token_ids: Vec<String>,
    tick_size: f64,
    min_size: f64,
    volume_24h: f64,
    liquidity: f64,
    end_ts: Option<i64>,
}

#[derive(Debug, Clone)]
struct CandidateTrade {
    event_slug: String,
    market_slug: String,
    token_id: String,
    outcome: String,
    market_price: f64,
    fair_prob: f64,
    edge_abs: f64,
    kelly_fraction: f64,
    order_usd: f64,
    tick_size: f64,
    min_size: f64,
}

#[derive(Debug, Deserialize)]
struct GammaEventRaw {
    #[serde(default)]
    slug: String,
    #[serde(default, rename = "endDate")]
    end_date: Option<String>,
    #[serde(default)]
    tags: Vec<GammaTagRaw>,
    #[serde(default)]
    volume24hr: Option<Value>,
    #[serde(default)]
    liquidity: Option<Value>,
    #[serde(default)]
    markets: Vec<GammaMarketRaw>,
}

#[derive(Debug, Deserialize)]
struct GammaTagRaw {
    #[serde(default)]
    slug: String,
}

#[derive(Debug, Deserialize)]
struct GammaMarketRaw {
    #[serde(default)]
    slug: String,
    #[serde(default)]
    question: Option<String>,
    #[serde(default, rename = "endDate")]
    end_date: Option<String>,
    #[serde(default)]
    active: bool,
    #[serde(default)]
    closed: bool,
    #[serde(default, rename = "acceptingOrders")]
    accepting_orders: bool,
    #[serde(default)]
    outcomes: Value,
    #[serde(default)]
    outcomePrices: Value,
    #[serde(default)]
    clobTokenIds: Value,
    #[serde(default)]
    orderMinSize: Option<Value>,
    #[serde(default)]
    orderPriceMinTickSize: Option<Value>,
    #[serde(default, rename = "volume24hr")]
    volume_24h: Option<Value>,
    #[serde(default, rename = "liquidityNum")]
    liquidity_num: Option<Value>,
}

#[derive(Debug, Deserialize)]
struct OrderBookLevel {
    price: String,
    size: String,
}

#[derive(Debug, Deserialize)]
struct OrderBookRaw {
    bids: Vec<OrderBookLevel>,
    asks: Vec<OrderBookLevel>,
}

#[derive(Debug, Serialize)]
struct LlmMarketInput<'a> {
    market_slug: &'a str,
    question: &'a str,
    outcomes: &'a [String],
    prices: &'a [f64],
}

#[derive(Debug, Serialize)]
struct LlmMarketInputOwned {
    market_slug: String,
    question: String,
    outcomes: Vec<String>,
    prices: Vec<f64>,
}

#[derive(Debug, Deserialize)]
struct LlmBatchOutput {
    results: Vec<LlmMarketOutput>,
}

#[derive(Debug, Deserialize)]
struct LlmMarketOutput {
    market_slug: String,
    fair_probs: Vec<f64>,
}

#[derive(Debug, Deserialize)]
struct PyExecResult {
    ok: bool,
    #[serde(default)]
    error: Option<String>,
    #[serde(default)]
    posted: Option<Value>,
    #[serde(default)]
    maker_amount: Option<String>,
    #[serde(default)]
    taker_amount: Option<String>,
}

#[derive(Debug, Deserialize)]
struct BalanceResult {
    ok: bool,
    #[serde(default)]
    error: Option<String>,
    #[serde(default)]
    balance_usd: Option<f64>,
    #[serde(default)]
    allowance_usd: Option<f64>,
}

#[derive(Debug, Deserialize)]
struct CancelResult {
    ok: bool,
    #[serde(default)]
    error: Option<String>,
    #[serde(default)]
    cancelled: Option<usize>,
}

#[derive(Debug, Deserialize)]
struct ClaimResolvedResult {
    ok: bool,
    #[serde(default)]
    error: Option<String>,
    #[serde(default)]
    attempted: Option<usize>,
    #[serde(default)]
    claimed: Option<usize>,
    #[serde(default)]
    claimed_slugs: Option<Vec<String>>,
    #[serde(default)]
    tx_hashes: Option<Vec<String>>,
}

fn parse_json_maybe_string<T: for<'de> Deserialize<'de>>(v: &Value) -> Result<T> {
    if let Value::String(s) = v {
        let inner: Value = serde_json::from_str(s).context("parse nested json string")?;
        let out: T = serde_json::from_value(inner).context("deserialize nested value")?;
        return Ok(out);
    }
    let out: T = serde_json::from_value(v.clone()).context("deserialize value")?;
    Ok(out)
}

fn to_f64(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.parse::<f64>().ok(),
        _ => None,
    }
}

fn parse_rfc3339_ts(s: &str) -> Option<i64> {
    DateTime::parse_from_rfc3339(s)
        .ok()
        .map(|dt| dt.timestamp())
}

fn is_intraday(cfg: &BotConfig, m: &MarketRecord, now_ts: i64) -> bool {
    let Some(end_ts) = m.end_ts else {
        return false;
    };
    let diff = end_ts - now_ts;
    if diff <= 0 {
        return false;
    }
    diff <= cfg.intraday_max_hours * 3600
}

async fn fetch_tradable_markets(cfg: &BotConfig, http: &Client) -> Result<Vec<MarketRecord>> {
    let mut out: Vec<MarketRecord> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let now_ts = Utc::now().timestamp();
    let mut intraday_seen = 0usize;

    let mut offset = 0usize;
    for page in 0..cfg.scan_max_pages {
        let url = "https://gamma-api.polymarket.com/events";
        let resp = http
            .get(url)
            .query(&[
                ("active", "true"),
                ("closed", "false"),
                ("limit", &cfg.scan_event_page_limit.to_string()),
                ("offset", &offset.to_string()),
            ])
            .send()
            .await
            .with_context(|| format!("fetch events page={page} offset={offset}"))?;

        let status = resp.status();
        if !status.is_success() {
            let txt = resp.text().await.unwrap_or_default();
            return Err(anyhow!(
                "gamma events failed status={} body={}",
                status,
                txt.chars().take(200).collect::<String>()
            ));
        }
        let events: Vec<GammaEventRaw> = resp.json().await.context("decode gamma events")?;
        if events.is_empty() {
            break;
        }

        for ev in events {
            let event_allowed = ev
                .tags
                .iter()
                .any(|t| cfg.allowed_event_tag_slugs.contains(&t.slug));
            let ev_end_ts = ev
                .end_date
                .as_deref()
                .and_then(parse_rfc3339_ts);
            let vol = ev
                .volume24hr
                .as_ref()
                .and_then(to_f64)
                .unwrap_or(0.0);
            let liq = ev.liquidity.as_ref().and_then(to_f64).unwrap_or(0.0);

            for m in ev.markets {
                if !m.active || m.closed || !m.accepting_orders {
                    continue;
                }
                if m.slug.is_empty() || !seen.insert(m.slug.clone()) {
                    continue;
                }
                let is_btc5m = cfg.allow_btc_updown_5m && m.slug.starts_with(&cfg.btc_updown_5m_prefix);
                if !event_allowed && !is_btc5m {
                    continue;
                }

                let outcomes: Vec<String> = parse_json_maybe_string(&m.outcomes).unwrap_or_default();
                let price_vals: Vec<Value> = parse_json_maybe_string(&m.outcomePrices).unwrap_or_default();
                let prices: Vec<f64> = price_vals.iter().filter_map(to_f64).collect();
                let token_ids: Vec<String> = parse_json_maybe_string(&m.clobTokenIds).unwrap_or_default();
                if outcomes.is_empty() || outcomes.len() != prices.len() || outcomes.len() != token_ids.len() {
                    continue;
                }
                let tick_size = m
                    .orderPriceMinTickSize
                    .as_ref()
                    .and_then(to_f64)
                    .unwrap_or(0.01);
                let min_size = m
                    .orderMinSize
                    .as_ref()
                    .and_then(to_f64)
                    .unwrap_or(0.0);
                let question = m.question.clone().unwrap_or_else(|| m.slug.clone());
                let end_ts = m
                    .end_date
                    .as_deref()
                    .and_then(parse_rfc3339_ts)
                    .or(ev_end_ts);

                let rec = MarketRecord {
                    event_slug: ev.slug.clone(),
                    market_slug: m.slug.clone(),
                    question,
                    outcomes,
                    prices,
                    token_ids,
                    tick_size,
                    min_size,
                    volume_24h: vol,
                    liquidity: liq,
                    end_ts,
                };
                if cfg.intraday_only && is_intraday(cfg, &rec, now_ts) {
                    intraday_seen += 1;
                }
                out.push(rec);

                let have_target = out.len() >= cfg.scan_target_markets;
                let have_intraday = !cfg.intraday_only || intraday_seen >= cfg.intraday_min_markets;
                if have_target && have_intraday {
                    break;
                }
            }
            let have_target = out.len() >= cfg.scan_target_markets;
            let have_intraday = !cfg.intraday_only || intraday_seen >= cfg.intraday_min_markets;
            if have_target && have_intraday {
                break;
            }
        }

        offset += cfg.scan_event_page_limit;
        let have_target = out.len() >= cfg.scan_target_markets;
        let have_intraday = !cfg.intraday_only || intraday_seen >= cfg.intraday_min_markets;
        if have_target && have_intraday {
            break;
        }
    }

    if cfg.allow_btc_updown_5m {
        for m in fetch_btc_updown_5m_markets(cfg, http).await? {
            if m.market_slug.is_empty() || !seen.insert(m.market_slug.clone()) {
                continue;
            }
            if cfg.intraday_only && is_intraday(cfg, &m, now_ts) {
                intraday_seen += 1;
            }
            out.push(m);
        }
    }

    if out.len() > cfg.scan_target_markets {
        out.sort_by(|a, b| {
            if cfg.intraday_only {
                let ai = is_intraday(cfg, a, now_ts);
                let bi = is_intraday(cfg, b, now_ts);
                if ai != bi {
                    return bi.cmp(&ai);
                }
            }
            let sa = (a.volume_24h.ln_1p() * 0.7) + (a.liquidity.ln_1p() * 0.3);
            let sb = (b.volume_24h.ln_1p() * 0.7) + (b.liquidity.ln_1p() * 0.3);
            sb.partial_cmp(&sa).unwrap_or(std::cmp::Ordering::Equal)
        });
        out.truncate(cfg.scan_target_markets);
    }

    Ok(out)
}

async fn fetch_btc_updown_5m_markets(cfg: &BotConfig, http: &Client) -> Result<Vec<MarketRecord>> {
    if !cfg.allow_btc_updown_5m {
        return Ok(vec![]);
    }
    let now_ts = Utc::now().timestamp();
    let start = now_ts - (now_ts.rem_euclid(300));

    let mut out: Vec<MarketRecord> = Vec::new();
    for i in 0..cfg.btc_updown_5m_windows {
        let s = start + (i as i64) * 300;
        let slug = format!("{}{}", cfg.btc_updown_5m_prefix, s);
        let resp = http
            .get("https://gamma-api.polymarket.com/markets")
            .query(&[("slug", slug.as_str())])
            .send()
            .await
            .with_context(|| format!("fetch btc5m market slug={}", slug))?;

        let status = resp.status();
        if !status.is_success() {
            let txt = resp.text().await.unwrap_or_default();
            warn!(
                "btc5m fetch failed status={} body={}",
                status,
                txt.chars().take(200).collect::<String>()
            );
            continue;
        }
        let markets: Vec<GammaMarketRaw> = resp.json().await.unwrap_or_default();
        for m in markets {
            if !m.active || m.closed || !m.accepting_orders {
                continue;
            }
            if m.slug.is_empty() {
                continue;
            }
            let outcomes: Vec<String> = parse_json_maybe_string(&m.outcomes).unwrap_or_default();
            let price_vals: Vec<Value> =
                parse_json_maybe_string(&m.outcomePrices).unwrap_or_default();
            let prices: Vec<f64> = price_vals.iter().filter_map(to_f64).collect();
            let token_ids: Vec<String> = parse_json_maybe_string(&m.clobTokenIds).unwrap_or_default();
            if outcomes.is_empty()
                || outcomes.len() != prices.len()
                || outcomes.len() != token_ids.len()
            {
                continue;
            }
            let tick_size = m
                .orderPriceMinTickSize
                .as_ref()
                .and_then(to_f64)
                .unwrap_or(0.01);
            let min_size = m.orderMinSize.as_ref().and_then(to_f64).unwrap_or(0.0);
            let question = m.question.clone().unwrap_or_else(|| m.slug.clone());
            let end_ts = m.end_date.as_deref().and_then(parse_rfc3339_ts);
            let vol = m.volume_24h.as_ref().and_then(to_f64).unwrap_or(0.0);
            let liq = m.liquidity_num.as_ref().and_then(to_f64).unwrap_or(0.0);

            // Only keep current/future windows.
            if let Some(ts) = end_ts {
                if ts <= now_ts {
                    continue;
                }
            }

            out.push(MarketRecord {
                event_slug: m.slug.clone(),
                market_slug: m.slug.clone(),
                question,
                outcomes,
                prices,
                token_ids,
                tick_size,
                min_size,
                volume_24h: vol,
                liquidity: liq,
                end_ts,
            });
        }
    }

    Ok(out)
}

fn extract_last_json(text: &str) -> Option<Value> {
    let mut last: Option<Value> = None;
    let bytes = text.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b != b'{' && b != b'[' {
            i += 1;
            continue;
        }
        let slice = &text[i..];
        let mut stream = serde_json::Deserializer::from_str(slice).into_iter::<Value>();
        match stream.next() {
            Some(Ok(v)) => {
                last = Some(v);
                i += stream.byte_offset();
            }
            _ => i += 1,
        }
    }
    last
}

fn truncate_str(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

static OPENCLAW_SESSION_COUNTER: AtomicU64 = AtomicU64::new(0);

fn openclaw_session_id(cfg: &BotConfig) -> String {
    // Use a fresh session per request to keep LLM behavior stateless and parallel-safe.
    let n = OPENCLAW_SESSION_COUNTER.fetch_add(1, Ordering::Relaxed);
    format!("{}-{}-{}", cfg.openclaw_session_id, Utc::now().timestamp_millis(), n)
}

fn openclaw_payload_text(payload: &Value) -> Option<&str> {
    // openclaw json output sometimes nests payloads under "result".
    let direct = payload
        .get("payloads")
        .and_then(|v| v.as_array())
        .and_then(|arr| {
            arr.iter()
                .find_map(|o| o.get("text").and_then(|t| t.as_str()))
        });
    if direct.is_some() {
        return direct;
    }
    payload
        .get("result")
        .and_then(|r| r.get("payloads"))
        .and_then(|v| v.as_array())
        .and_then(|arr| {
            arr.iter()
                .find_map(|o| o.get("text").and_then(|t| t.as_str()))
        })
}

#[derive(Debug, Serialize)]
struct OllamaChatMessage<'a> {
    role: &'a str,
    content: &'a str,
}

#[derive(Debug, Serialize)]
struct OllamaChatOptions {
    temperature: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    num_predict: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    num_ctx: Option<u32>,
}

#[derive(Debug, Serialize)]
struct OllamaChatRequest<'a> {
    model: &'a str,
    stream: bool,
    format: &'a str,
    messages: Vec<OllamaChatMessage<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    options: Option<OllamaChatOptions>,
}

#[derive(Debug, Deserialize)]
struct OllamaChatResponseMessage {
    #[serde(default)]
    content: String,
}

#[derive(Debug, Deserialize)]
struct OllamaChatResponse {
    #[serde(default)]
    message: Option<OllamaChatResponseMessage>,
    #[serde(default)]
    error: Option<String>,
}

fn normalize_probs(mut probs: Vec<f64>) -> Option<Vec<f64>> {
    if probs.is_empty() || probs.iter().any(|p| !p.is_finite()) {
        return None;
    }
    for p in probs.iter_mut() {
        *p = p.clamp(0.0, 1.0);
    }
    let sum: f64 = probs.iter().sum();
    if !(sum > 0.0) {
        return None;
    }
    for p in probs.iter_mut() {
        *p /= sum;
    }
    Some(probs)
}

async fn llm_estimate_ollama_once(
    cfg: &BotConfig,
    http: &Client,
    batch: &[MarketRecord],
) -> Result<HashMap<String, Vec<f64>>> {
    let now: DateTime<Utc> = Utc::now();
    let inputs: Vec<LlmMarketInputOwned> = batch
        .iter()
        .map(|m| LlmMarketInputOwned {
            market_slug: m.market_slug.clone(),
            question: truncate_str(&m.question, 160),
            outcomes: m.outcomes.iter().map(|o| truncate_str(o, 60)).collect(),
            prices: m.prices.iter().map(|p| (p * 1000.0).round() / 1000.0).collect(),
        })
        .collect();

    // Keep the prompt compact; Ollama models are much more sensitive to context and token limits.
    let user_prompt = format!(
        "UTC now: {now}.\n\
For each market, output a fair probability distribution over outcomes.\n\
Constraints:\n\
- Return EXACTLY one result per input market_slug\n\
- Keep the same order as inputs\n\
- fair_probs length must equal outcomes length\n\
- Each prob in [0,1]\n\
- Sum of fair_probs must equal 1\n\
Output STRICT JSON only (no markdown, no extra text):\n\
{{\"results\":[{{\"market_slug\":\"...\",\"fair_probs\":[0.5,0.5]}}]}}\n\
Inputs:\n\
{}",
        serde_json::to_string(&inputs).unwrap_or_else(|_| "[]".to_string())
    );

    let url = format!("{}/api/chat", cfg.ollama_url.trim_end_matches('/'));
    let options = OllamaChatOptions {
        temperature: cfg.ollama_temperature,
        num_predict: cfg.ollama_num_predict,
        num_ctx: cfg.ollama_num_ctx,
    };
    let req = OllamaChatRequest {
        model: &cfg.ollama_model,
        stream: false,
        format: "json",
        messages: vec![
            OllamaChatMessage {
                role: "system",
                content: "You are a strict JSON generator. Output JSON only.",
            },
            OllamaChatMessage {
                role: "user",
                content: &user_prompt,
            },
        ],
        options: Some(options),
    };

    let resp = http
        .post(url)
        .timeout(Duration::from_secs(cfg.ollama_timeout_seconds))
        .json(&req)
        .send()
        .await
        .context("ollama chat request")?;

    let status = resp.status();
    let body: Value = resp.json().await.unwrap_or(Value::Null);
    if !status.is_success() {
        return Err(anyhow!("ollama status={} body={}", status, body));
    }

    let parsed: OllamaChatResponse =
        serde_json::from_value(body).context("parse ollama response")?;
    if let Some(err) = parsed.error {
        return Err(anyhow!("ollama error: {}", err));
    }
    let text = parsed
        .message
        .as_ref()
        .map(|m| m.content.as_str())
        .unwrap_or("");

    let llm_json = extract_last_json(text).ok_or_else(|| {
        let head = text.chars().take(200).collect::<String>();
        anyhow!("ollama did not return json (head={head:?})")
    })?;
    let parsed: LlmBatchOutput = serde_json::from_value(llm_json).context("parse llm batch output")?;
    let mut map = HashMap::new();
    for r in parsed.results {
        if let Some(n) = normalize_probs(r.fair_probs) {
            map.insert(r.market_slug, n);
        }
    }

    // Require a complete mapping for this batch; otherwise split-retry.
    if map.len() != inputs.len() {
        return Err(anyhow!(
            "llm returned markets={} expected={}",
            map.len(),
            inputs.len()
        ));
    }
    let expected: HashSet<&str> = inputs.iter().map(|i| i.market_slug.as_str()).collect();
    for slug in expected.iter() {
        if !map.contains_key(*slug) {
            return Err(anyhow!("llm missing market_slug={}", slug));
        }
    }
    for slug in map.keys() {
        if !expected.contains(slug.as_str()) {
            return Err(anyhow!("llm returned unexpected market_slug={}", slug));
        }
    }

    Ok(map)
}

async fn llm_estimate_ollama(
    cfg: &BotConfig,
    http: &Client,
    batch: &[MarketRecord],
) -> Result<HashMap<String, Vec<f64>>> {
    let mut out: HashMap<String, Vec<f64>> = HashMap::new();
    let mut stack: Vec<Vec<MarketRecord>> = vec![batch.to_vec()];

    while let Some(cur) = stack.pop() {
        match llm_estimate_ollama_once(cfg, http, &cur).await {
            Ok(map) => out.extend(map),
            Err(e) => {
                if cur.len() <= 1 {
                    let slug = cur
                        .get(0)
                        .map(|m| m.market_slug.as_str())
                        .unwrap_or("<unknown>");
                    warn!("ollama single-market skipped market_slug={}: {}", slug, e);
                    continue;
                }
                let mid = cur.len() / 2;
                warn!(
                    "ollama batch failed (n={}) -> split retry (left={}, right={}): {}",
                    cur.len(),
                    mid,
                    cur.len() - mid,
                    e
                );
                let left = cur[..mid].to_vec();
                let right = cur[mid..].to_vec();
                stack.push(right);
                stack.push(left);
            }
        }
    }

    Ok(out)
}

async fn llm_estimate_openclaw_once(cfg: &BotConfig, batch: &[MarketRecord]) -> Result<HashMap<String, Vec<f64>>> {
    let now: DateTime<Utc> = Utc::now();
    let inputs: Vec<LlmMarketInputOwned> = batch
        .iter()
        .map(|m| LlmMarketInputOwned {
            market_slug: m.market_slug.clone(),
            question: truncate_str(&m.question, 180),
            outcomes: m
                .outcomes
                .iter()
                .map(|o| truncate_str(o, 80))
                .collect(),
            prices: m.prices.iter().map(|p| (p * 1000.0).round() / 1000.0).collect(),
        })
        .collect();

    let prompt = format!(
        "你是概率定价模型。当前UTC时间：{now}。\n\
对每个 market_slug，根据 question+outcomes+当前 prices，给出每个 outcome 的公允概率 fair_probs。\n\
要求：fair_probs 数组长度必须与 outcomes 一致；所有概率在[0,1]；总和必须=1（允许 1e-6 误差）。\n\
只输出严格 JSON（不要代码块，不要额外文本）：\n\
{{\"results\":[{{\"market_slug\":\"...\",\"fair_probs\":[0.5,0.5]}}]}}\n\
输入 markets JSON：\n\
{}",
        serde_json::to_string(&inputs).unwrap_or_else(|_| "[]".to_string())
    );

    let session_id = openclaw_session_id(cfg);
    let output = Command::new("openclaw")
        .arg("--no-color")
        .arg("agent")
        .arg("--json")
        .arg("--timeout")
        .arg(cfg.openclaw_timeout_seconds.to_string())
        .arg("--thinking")
        .arg(&cfg.openclaw_thinking)
        .arg("--agent")
        .arg(&cfg.openclaw_agent)
        .arg("--session-id")
        .arg(&session_id)
        .arg("--message")
        .arg(prompt)
        .output()
        .await
        .context("run openclaw")?;

    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let payload = extract_last_json(&stdout).ok_or_else(|| anyhow!("openclaw invalid json output"))?;
    let text = openclaw_payload_text(&payload)
        .ok_or_else(|| anyhow!("openclaw payload missing payload text"))?;

    let llm_json = extract_last_json(text).ok_or_else(|| {
        let head = text.chars().take(200).collect::<String>();
        anyhow!("llm did not return json (head={head:?})")
    })?;
    let parsed: LlmBatchOutput = serde_json::from_value(llm_json).context("parse llm batch output")?;
    let mut map = HashMap::new();
    for r in parsed.results {
        map.insert(r.market_slug, r.fair_probs);
    }

    // Require a complete mapping for this batch. Missing/extra markets means we can't meet the
    // "value 500-1000 markets per cycle" contract; trigger split-retry.
    if map.len() != inputs.len() {
        return Err(anyhow!(
            "llm returned markets={} expected={}",
            map.len(),
            inputs.len()
        ));
    }
    let expected: HashSet<&str> = inputs.iter().map(|i| i.market_slug.as_str()).collect();
    for slug in expected.iter() {
        if !map.contains_key(*slug) {
            return Err(anyhow!("llm missing market_slug={}", slug));
        }
    }
    for slug in map.keys() {
        if !expected.contains(slug.as_str()) {
            return Err(anyhow!("llm returned unexpected market_slug={}", slug));
        }
    }
    Ok(map)
}

async fn llm_estimate_openclaw(cfg: &BotConfig, batch: &[MarketRecord]) -> Result<HashMap<String, Vec<f64>>> {
    let mut out: HashMap<String, Vec<f64>> = HashMap::new();
    let mut stack: Vec<Vec<MarketRecord>> = vec![batch.to_vec()];

    while let Some(cur) = stack.pop() {
        match llm_estimate_openclaw_once(cfg, &cur).await {
            Ok(map) => {
                out.extend(map);
            }
            Err(e) => {
                if cur.len() <= 1 {
                    let slug = cur
                        .get(0)
                        .map(|m| m.market_slug.as_str())
                        .unwrap_or("<unknown>");
                    warn!("openclaw single-market skipped market_slug={}: {}", slug, e);
                    continue;
                }
                let mid = cur.len() / 2;
                warn!(
                    "openclaw batch failed (n={}) -> split retry (left={}, right={}): {}",
                    cur.len(),
                    mid,
                    cur.len() - mid,
                    e
                );
                let left = cur[..mid].to_vec();
                let right = cur[mid..].to_vec();
                // Push right first so left runs next (LIFO), helpful for debugging.
                stack.push(right);
                stack.push(left);
            }
        }
    }

    Ok(out)
}

#[derive(Debug, Serialize)]
struct AnthropicMessage<'a> {
    role: &'a str,
    content: &'a str,
}

#[derive(Debug, Serialize)]
struct AnthropicRequest<'a> {
    model: &'a str,
    max_tokens: u32,
    temperature: f64,
    system: &'a str,
    messages: Vec<AnthropicMessage<'a>>,
}

#[derive(Debug, Deserialize)]
struct AnthropicContentBlock {
    #[serde(default)]
    text: String,
    #[serde(rename = "type")]
    _type: String,
}

#[derive(Debug, Deserialize)]
struct AnthropicResponse {
    content: Vec<AnthropicContentBlock>,
}

async fn llm_estimate_anthropic(
    cfg: &BotConfig,
    http: &Client,
    batch: &[MarketRecord],
) -> Result<HashMap<String, Vec<f64>>> {
    let now: DateTime<Utc> = Utc::now();
    let inputs: Vec<LlmMarketInput<'_>> = batch
        .iter()
        .map(|m| LlmMarketInput {
            market_slug: &m.market_slug,
            question: &m.question,
            outcomes: &m.outcomes,
            prices: &m.prices,
        })
        .collect();

    let user_prompt = format!(
        "当前UTC时间：{now}。\n\
对每个 market_slug，根据 question+outcomes+当前 prices，给出每个 outcome 的公允概率 fair_probs。\n\
要求：fair_probs 数组长度必须与 outcomes 一致；所有概率在[0,1]；总和必须=1（允许 1e-6 误差）。\n\
只输出严格 JSON（不要代码块，不要额外文本）：\n\
{{\"results\":[{{\"market_slug\":\"...\",\"fair_probs\":[0.5,0.5]}}]}}\n\
输入 markets JSON：\n\
{}",
        serde_json::to_string(&inputs).unwrap_or_else(|_| "[]".to_string())
    );

    let system = "你是严谨的概率估计模型。遵循输出格式要求，只输出 JSON。";
    let req = AnthropicRequest {
        model: &cfg.anthropic_model,
        max_tokens: cfg.anthropic_max_tokens,
        temperature: 0.0,
        system,
        messages: vec![AnthropicMessage {
            role: "user",
            content: &user_prompt,
        }],
    };

    let key = cfg
        .anthropic_api_key
        .as_ref()
        .ok_or_else(|| anyhow!("missing ANTHROPIC_API_KEY"))?;

    let resp = http
        .post("https://api.anthropic.com/v1/messages")
        .header("x-api-key", key)
        .header("anthropic-version", "2023-06-01")
        .json(&req)
        .send()
        .await
        .context("anthropic request")?;

    let status = resp.status();
    let body: Value = resp.json().await.unwrap_or(Value::Null);
    if !status.is_success() {
        return Err(anyhow!("anthropic status={} body={}", status, body));
    }

    let parsed: AnthropicResponse = serde_json::from_value(body).context("parse anthropic response")?;
    let text = parsed
        .content
        .iter()
        .map(|c| c.text.as_str())
        .collect::<Vec<_>>()
        .join("");

    let llm_json = extract_last_json(&text).ok_or_else(|| anyhow!("anthropic did not return json"))?;
    let out: LlmBatchOutput = serde_json::from_value(llm_json).context("parse llm batch output")?;

    let mut map = HashMap::new();
    for r in out.results {
        map.insert(r.market_slug, r.fair_probs);
    }
    Ok(map)
}

async fn estimate_fair_probs(
    cfg: &BotConfig,
    http: &Client,
    markets: &[MarketRecord],
    target_count: usize,
) -> Result<HashMap<String, Vec<f64>>> {
    match cfg.llm_mode {
        LlmMode::Openclaw => {
            let mut out: HashMap<String, Vec<f64>> = HashMap::new();
            let total = (markets.len() + cfg.llm_batch_size - 1) / cfg.llm_batch_size;
            for (idx, chunk) in markets.chunks(cfg.llm_batch_size).enumerate() {
                if out.len() >= target_count {
                    break;
                }
                info!(
                    "llm(openclaw) batch {}/{} markets={} collected={}/{}",
                    idx + 1,
                    total,
                    chunk.len(),
                    out.len(),
                    target_count
                );
                match llm_estimate_openclaw(cfg, chunk).await {
                    Ok(part) => out.extend(part),
                    Err(e) => warn!("llm(openclaw) batch failed: {}", e),
                }
                tokio::time::sleep(Duration::from_millis(150)).await;
            }
            Ok(out)
        }
        LlmMode::Ollama => {
            // Clamp to a safe upper bound; local models often fail to return full JSON for huge batches.
            let batch_size = cfg.llm_batch_size.min(40).max(1);
            let mut out: HashMap<String, Vec<f64>> = HashMap::new();
            let total = (markets.len() + batch_size - 1) / batch_size;
            for (idx, chunk) in markets.chunks(batch_size).enumerate() {
                if out.len() >= target_count {
                    break;
                }
                info!(
                    "llm(ollama) batch {}/{} markets={} collected={}/{}",
                    idx + 1,
                    total,
                    chunk.len(),
                    out.len(),
                    target_count
                );
                match llm_estimate_ollama(cfg, http, chunk).await {
                    Ok(part) => out.extend(part),
                    Err(e) => warn!("llm(ollama) batch failed: {}", e),
                }
                tokio::time::sleep(Duration::from_millis(80)).await;
            }
            Ok(out)
        }
        LlmMode::Anthropic => {
            let mut out: HashMap<String, Vec<f64>> = HashMap::new();
            let total = (markets.len() + cfg.llm_batch_size - 1) / cfg.llm_batch_size;
            for (idx, chunk) in markets.chunks(cfg.llm_batch_size).enumerate() {
                if out.len() >= target_count {
                    break;
                }
                info!(
                    "llm(anthropic) batch {}/{} markets={} collected={}/{}",
                    idx + 1,
                    total,
                    chunk.len(),
                    out.len(),
                    target_count
                );
                match llm_estimate_anthropic(cfg, http, chunk).await {
                    Ok(part) => out.extend(part),
                    Err(e) => warn!("llm(anthropic) batch failed: {}", e),
                }
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
            Ok(out)
        }
    }
}

fn kelly_fraction(p_fair: f64, p_mkt: f64) -> f64 {
    if p_fair <= p_mkt {
        return 0.0;
    }
    if p_mkt >= 1.0 {
        return 0.0;
    }
    (p_fair - p_mkt) / (1.0 - p_mkt)
}

fn floor_to_tick(price: f64, tick: f64) -> f64 {
    if !(tick > 0.0) {
        return price;
    }
    let t = (price / tick).floor();
    // Round to micro precision to avoid floating point artifacts like 0.30000000004.
    ((t * tick) * 1_000_000.0).round() / 1_000_000.0
}

fn ceil_to_cents(v: f64) -> f64 {
    ((v * 100.0).ceil() / 100.0).max(0.0)
}

fn logistic_norm_cdf_approx(z: f64) -> f64 {
    // Fast approximation of the standard normal CDF.
    // Φ(z) ≈ 1 / (1 + exp(-1.702 z)) with max error ~0.01 in the tails.
    1.0 / (1.0 + (-1.702 * z).exp())
}

fn parse_btc5m_start_ts(cfg: &BotConfig, market_slug: &str) -> Option<i64> {
    if !cfg.allow_btc_updown_5m {
        return None;
    }
    if !market_slug.starts_with(&cfg.btc_updown_5m_prefix) {
        return None;
    }
    market_slug[cfg.btc_updown_5m_prefix.len()..]
        .trim()
        .parse::<i64>()
        .ok()
}

fn estimate_sigma_1m_from_prices(prices: &[f64]) -> Option<f64> {
    // Use close-to-close log returns to estimate per-1m volatility.
    if prices.len() < 3 {
        return None;
    }
    let mut p: Vec<f64> = prices.iter().copied().collect();
    p.retain(|c| c.is_finite() && *c > 0.0);
    if p.len() < 3 {
        return None;
    }
    let mut rets: Vec<f64> = Vec::with_capacity(p.len() - 1);
    for i in 1..p.len() {
        rets.push((p[i] / p[i - 1]).ln());
    }
    let n = rets.len() as f64;
    if n < 2.0 {
        return None;
    }
    let mean = rets.iter().sum::<f64>() / n;
    let var = rets.iter().map(|r| (r - mean) * (r - mean)).sum::<f64>() / (n - 1.0);
    let sigma = var.sqrt();
    if sigma.is_finite() && sigma > 0.0 {
        Some(sigma)
    } else {
        None
    }
}

fn parse_chainlink_price_1e18(s: &str) -> Option<f64> {
    // Chainlink timescale API returns integers as decimal strings with 18 decimals.
    s.parse::<f64>().ok().map(|v| v / 1e18)
}

fn parse_chainlink_candlestick_val(candlestick: &str, field: &str) -> Option<f64> {
    // Example:
    // (version:1,open:(ts:"2026-02-13 11:16:00.138988+00",val:66854.42976972999),...,close:(ts:"...",val:66865.997...))
    let needle = format!("{field}:(ts:\"");
    let start = candlestick.find(&needle)?;
    let after = &candlestick[start + needle.len()..];
    let val_pos = after.find("val:")?;
    let after_val = &after[val_pos + 4..];
    let end = after_val
        .find(|c: char| c == ')' || c == ',')
        .unwrap_or(after_val.len());
    after_val[..end].trim().parse::<f64>().ok()
}

async fn fetch_chainlink_live_reports_btcusd(http: &Client, feed_id: &str) -> Result<Vec<(i64, f64)>> {
    let vars = serde_json::json!({ "feedId": feed_id }).to_string();
    let resp = http
        .get("https://data.chain.link/api/query-timescale")
        .header("User-Agent", "Mozilla/5.0")
        .header("Accept", "application/json")
        .timeout(Duration::from_secs(15))
        .query(&[("query", "LIVE_STREAM_REPORTS_QUERY"), ("variables", vars.as_str())])
        .send()
        .await
        .context("fetch chainlink live stream reports")?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!(
            "chainlink live reports status={} body={}",
            status,
            txt.chars().take(200).collect::<String>()
        ));
    }
    let txt = resp.text().await.unwrap_or_default();
    let v: Value = serde_json::from_str(&txt).with_context(|| {
        format!(
            "decode chainlink live reports body_prefix={}",
            truncate_str(&txt, 200)
        )
    })?;
    let nodes = v
        .get("data")
        .and_then(|d| d.get("liveStreamReports"))
        .and_then(|l| l.get("nodes"))
        .and_then(|n| n.as_array())
        .cloned()
        .unwrap_or_default();
    let mut out: Vec<(i64, f64)> = Vec::new();
    for n in nodes {
        let ts = n
            .get("validFromTimestamp")
            .and_then(|x| x.as_str())
            .and_then(parse_rfc3339_ts);
        let px = n
            .get("price")
            .and_then(|x| x.as_str())
            .and_then(parse_chainlink_price_1e18);
        if let (Some(ts), Some(px)) = (ts, px) {
            out.push((ts, px));
        }
    }
    Ok(out)
}

async fn fetch_chainlink_minute_candles_btcusd(http: &Client, feed_id: &str) -> Result<Vec<(i64, f64, f64)>> {
    // Uses 1-minute buckets for the last 1D.
    let resp = http
        .get("https://data.chain.link/api/historical-data-engine-stream-data")
        .header("User-Agent", "Mozilla/5.0")
        .header("Accept", "application/json")
        .timeout(Duration::from_secs(45))
        .query(&[
            ("feedId", feed_id),
            ("abiIndex", "0"),
            ("timeRange", "1D"),
        ])
        .send()
        .await
        .context("fetch chainlink minute candles")?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!(
            "chainlink minute candles status={} body={}",
            status,
            txt.chars().take(200).collect::<String>()
        ));
    }
    let txt = resp.text().await.unwrap_or_default();
    let v: Value = serde_json::from_str(&txt).with_context(|| {
        format!(
            "decode chainlink minute candles body_prefix={}",
            truncate_str(&txt, 200)
        )
    })?;
    let nodes = v
        .get("data")
        .and_then(|d| d.get("allStreamValuesGeneric1Minutes"))
        .and_then(|f| f.get("nodes"))
        .and_then(|n| n.as_array())
        .cloned()
        .unwrap_or_default();
    let mut out: Vec<(i64, f64, f64)> = Vec::new();
    for n in nodes {
        // We only use benchmark attribute for pricing.
        let attr = n.get("attributeName").and_then(|x| x.as_str()).unwrap_or("");
        if attr != "benchmark" {
            continue;
        }
        let bucket_ts = n
            .get("bucket")
            .and_then(|x| x.as_str())
            .and_then(parse_rfc3339_ts);
        let candle = n.get("candlestick").and_then(|x| x.as_str()).unwrap_or("");
        let open = parse_chainlink_candlestick_val(candle, "open");
        let close = parse_chainlink_candlestick_val(candle, "close");
        if let (Some(ts), Some(o), Some(c)) = (bucket_ts, open, close) {
            out.push((ts, o, c));
        }
    }
    Ok(out)
}

async fn estimate_btc5m_fair_probs(
    cfg: &BotConfig,
    http: &Client,
    markets: &[MarketRecord],
    now_ts: i64,
) -> HashMap<String, Vec<f64>> {
    let mut out: HashMap<String, Vec<f64>> = HashMap::new();
    let btc_markets: Vec<&MarketRecord> = markets
        .iter()
        .filter(|m| parse_btc5m_start_ts(cfg, &m.market_slug).is_some())
        .collect();
    if btc_markets.is_empty() {
        return out;
    }

    // Polymarket resolves BTC up/down using Chainlink BTC/USD stream.
    let feed_id = std::env::var("CHAINLINK_BTC_USD_FEED_ID").unwrap_or_else(|_| {
        "0x00039d9e45394f473ab1f050a1b963e6b05351e52d71e507509ada0c95ed75b8".to_string()
    });

    let live = match fetch_chainlink_live_reports_btcusd(http, &feed_id).await {
        Ok(v) if !v.is_empty() => v,
        Ok(_) => {
            warn!("btc5m: chainlink live reports empty; fallback fair=0.5");
            for m in btc_markets {
                out.insert(m.market_slug.clone(), vec![0.5; m.outcomes.len()]);
            }
            return out;
        }
        Err(e) => {
            warn!("btc5m: chainlink live reports failed; fallback fair=0.5: {}", e);
            for m in btc_markets {
                out.insert(m.market_slug.clone(), vec![0.5; m.outcomes.len()]);
            }
            return out;
        }
    };
    let (spot_ts, spot) = live
        .iter()
        .max_by_key(|(ts, _)| *ts)
        .copied()
        .unwrap_or_else(|| live[0]);

    let mut candles = match fetch_chainlink_minute_candles_btcusd(http, &feed_id).await {
        Ok(v) => v,
        Err(e) => {
            warn!("btc5m: chainlink minute candles failed; fallback sigma: {}", e);
            Vec::new()
        }
    };
    candles.sort_by_key(|(ts, _, _)| *ts);

    // Estimate short-term volatility from minute closes. Use the most recent 60 data points we have,
    // and apply a conservative floor/multiplier to avoid over-confidence in quiet regimes.
    let closes: Vec<f64> = candles.iter().rev().take(60).map(|(_, _o, c)| *c).collect();
    let sigma_raw = estimate_sigma_1m_from_prices(&closes).unwrap_or(0.001);
    let sigma_1m = (sigma_raw.max(cfg.btc5m_sigma_floor_1m) * cfg.btc5m_sigma_mult).clamp(1e-6, 0.02);

    for m in btc_markets {
        let Some(start_ts) = parse_btc5m_start_ts(cfg, &m.market_slug) else {
            continue;
        };
        let end_ts = start_ts + 300;

        // Future windows: start price not known yet; assume symmetric.
        if now_ts < start_ts {
            out.insert(m.market_slug.clone(), vec![0.5; m.outcomes.len()]);
            continue;
        }

        // Start price: use chainlink minute bucket open at start time; fallback to nearest earlier bucket.
        let start_open = candles
            .iter()
            .rev()
            .find(|(ts, _, _)| *ts <= start_ts)
            .map(|(_ts, o, _c)| *o)
            .unwrap_or(spot);

        let tau = (end_ts - now_ts).max(0) as f64;
        let p_up = if tau <= 0.0 {
            if spot >= start_open {
                1.0
            } else if spot < start_open {
                0.0
            } else {
                0.5
            }
        } else {
            let denom = sigma_1m * (tau / 60.0).sqrt();
            if denom <= 0.0 {
                0.5
            } else {
                let z = (spot / start_open).ln() / denom;
                logistic_norm_cdf_approx(z).clamp(0.001, 0.999)
            }
        };

        let mut probs = vec![0.5; m.outcomes.len()];
        for (i, o) in m.outcomes.iter().enumerate() {
            let ol = o.to_lowercase();
            if ol == "up" {
                probs[i] = p_up;
            } else if ol == "down" {
                probs[i] = 1.0 - p_up;
            }
        }
        info!(
            "btc5m fair market={} spot_ts={} spot={} start_open={} sigma_1m={} tau={} p_up={}",
            m.market_slug,
            spot_ts,
            spot,
            start_open,
            sigma_1m,
            tau as i64,
            p_up
        );
        out.insert(m.market_slug.clone(), probs);
    }

    out
}

fn maker_limit_price(
    p_fair: f64,
    threshold: f64,
    tick: f64,
    safety_ticks: usize,
    best_ask: Option<f64>,
) -> Option<f64> {
    if !(p_fair.is_finite() && threshold.is_finite() && tick.is_finite()) {
        return None;
    }
    let mut price = p_fair - threshold;
    if price <= 0.0 {
        return None;
    }
    if let Some(ask) = best_ask {
        // Post-only maker buy must not cross the best ask.
        let cap = ask - (tick * (1.0 + (safety_ticks as f64)));
        if cap <= 0.0 {
            return None;
        }
        price = price.min(cap);
    }
    price = floor_to_tick(price, tick);
    if best_ask.is_none() && safety_ticks > 0 {
        // When we don't have a live best ask, quote more conservatively to reduce post-only rejects.
        price = floor_to_tick(price - (tick * (safety_ticks as f64)), tick);
    }
    if price < tick {
        return None;
    }
    let max_price = 1.0 - tick;
    if price > max_price {
        price = max_price;
    }
    Some(price)
}

fn pick_candidate_trades(
    cfg: &BotConfig,
    bankroll_usd: f64,
    markets: &[MarketRecord],
    fair: &HashMap<String, Vec<f64>>,
    best_asks_by_token: Option<&HashMap<String, f64>>,
    now_ts: i64,
    require_edge_vs_best_ask: bool,
) -> Vec<CandidateTrade> {
    let bankroll = bankroll_usd;
    let mut out: Vec<CandidateTrade> = Vec::new();

    for m in markets {
        if cfg.intraday_only && !is_intraday(cfg, m, now_ts) {
            continue;
        }
        let mut is_btc5m = false;
        if let Some(start_ts) = parse_btc5m_start_ts(cfg, &m.market_slug) {
            is_btc5m = true;
            // For BTC 5m markets, we only trade once the window has started (so start price is known),
            // and we avoid the very early part of the window where signal is weak.
            if now_ts < start_ts {
                continue;
            }
            let end_ts = start_ts + 300;
            let elapsed = now_ts - start_ts;
            let time_left = end_ts - now_ts;
            if elapsed < cfg.btc5m_min_elapsed_seconds {
                continue;
            }
            if time_left < cfg.btc5m_min_time_left_seconds {
                continue;
            }
            if time_left <= 0 {
                continue;
            }
        }

        let Some(fair_probs) = fair.get(&m.market_slug) else {
            continue;
        };
        if fair_probs.len() != m.outcomes.len() {
            continue;
        }

        for i in 0..m.outcomes.len() {
            let p_fair = fair_probs[i].clamp(0.0, 1.0);
            if is_btc5m && p_fair < cfg.btc5m_min_fair_prob {
                // BTC 5m: prioritize win-rate. Do not buy low-probability long-shots just because they are cheap.
                continue;
            }
            let token_id = &m.token_ids[i];
            let best_ask = best_asks_by_token.and_then(|map| map.get(token_id).copied());

            if require_edge_vs_best_ask {
                // Strict mode: only trade when the current executable best ask is already mispriced.
                let Some(ask) = best_ask else {
                    continue;
                };
                let edge_vs_ask = p_fair - ask;
                if edge_vs_ask < cfg.mispricing_threshold {
                    continue;
                }
            }

            let limit_price = maker_limit_price(
                p_fair,
                cfg.mispricing_threshold,
                m.tick_size,
                cfg.maker_safety_ticks,
                best_ask,
            )
            // Fallback: if post-only maker is not possible (tight book), still compute a limit
            // price from fair value and let execution fall back to non-post-only if needed.
            .or_else(|| {
                maker_limit_price(
                    p_fair,
                    cfg.mispricing_threshold,
                    m.tick_size,
                    cfg.maker_safety_ticks,
                    None,
                )
            });
            let Some(limit_price) = limit_price else {
                continue;
            };
            let p_mkt = limit_price.clamp(0.0, 1.0);
            let edge = p_fair - p_mkt;
            if edge < cfg.mispricing_threshold {
                continue;
            }

            let k = kelly_fraction(p_fair, p_mkt);
            if k <= 0.0 {
                continue;
            }
            let f = k.min(cfg.max_kelly_fraction);
            let mut order_usd = bankroll * f;
            order_usd = order_usd.min(cfg.max_order_usd);
            let required_usd = m.min_size * p_mkt;
            if required_usd > cfg.max_order_usd {
                continue;
            }
            order_usd = order_usd.max(required_usd);
            order_usd = order_usd.max(cfg.min_order_usd);
            order_usd = ceil_to_cents(order_usd);
            if order_usd > cfg.max_order_usd {
                order_usd = cfg.max_order_usd;
            }
            if order_usd < cfg.min_order_usd {
                continue;
            }

            let cand = CandidateTrade {
                event_slug: m.event_slug.clone(),
                market_slug: m.market_slug.clone(),
                token_id: token_id.clone(),
                outcome: m.outcomes[i].clone(),
                market_price: p_mkt,
                fair_prob: p_fair,
                edge_abs: edge,
                kelly_fraction: k,
                order_usd,
                tick_size: m.tick_size,
                min_size: m.min_size,
            };

            out.push(cand);
        }
    }

    out.sort_by(|a, b| {
        let sa = a.edge_abs * a.kelly_fraction.min(cfg.max_kelly_fraction);
        let sb = b.edge_abs * b.kelly_fraction.min(cfg.max_kelly_fraction);
        sb.partial_cmp(&sa).unwrap_or(std::cmp::Ordering::Equal)
    });
    out
}

async fn fetch_best_ask(http: &Client, token_id: &str) -> Result<f64> {
    let resp = http
        .get("https://clob.polymarket.com/book")
        .query(&[("token_id", token_id)])
        .send()
        .await
        .context("fetch orderbook")?;
    let status = resp.status();
    if !status.is_success() {
        let txt = resp.text().await.unwrap_or_default();
        return Err(anyhow!(
            "orderbook status={} body={}",
            status,
            txt.chars().take(200).collect::<String>()
        ));
    }
    let ob: OrderBookRaw = resp.json().await.context("decode orderbook")?;
    let ask = ob
        .asks
        .get(0)
        .ok_or_else(|| anyhow!("empty asks"))?
        .price
        .parse::<f64>()
        .context("parse best ask")?;
    Ok(ask)
}

async fn exec_buy(project_root: &Path, token_id: &str, amount_usd: f64, max_price: f64) -> Result<PyExecResult> {
    let py = project_root.join(".venv").join("bin").join("python");
    let script = project_root.join("execute_market_order.py");
    let output = Command::new(&py)
        .arg(&script)
        .arg("buy")
        .arg("--token-id")
        .arg(token_id)
        .arg("--amount-usd")
        .arg(format!("{amount_usd:.2}"))
        .arg("--max-price")
        .arg(format!("{max_price:.4}"))
        .current_dir(project_root)
        .output()
        .await
        .context("run python executor")?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let last = extract_last_json(&stdout).ok_or_else(|| anyhow!("python executor invalid output: {stdout}"))?;
    let res: PyExecResult = serde_json::from_value(last).context("parse python exec result")?;
    Ok(res)
}

async fn exec_buy_maker(
    project_root: &Path,
    token_id: &str,
    amount_usd: f64,
    limit_price: f64,
) -> Result<PyExecResult> {
    let py = project_root.join(".venv").join("bin").join("python");
    let script = project_root.join("execute_market_order.py");
    let output = Command::new(&py)
        .arg(&script)
        .arg("buy_maker")
        .arg("--token-id")
        .arg(token_id)
        .arg("--amount-usd")
        .arg(format!("{amount_usd:.2}"))
        .arg("--max-price")
        .arg(format!("{limit_price:.6}"))
        .current_dir(project_root)
        .output()
        .await
        .context("run python executor (maker)")?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let last =
        extract_last_json(&stdout).ok_or_else(|| anyhow!("python executor invalid output: {stdout}"))?;
    let res: PyExecResult = serde_json::from_value(last).context("parse python exec result")?;
    Ok(res)
}

async fn exec_buy_limit(
    project_root: &Path,
    token_id: &str,
    amount_usd: f64,
    limit_price: f64,
) -> Result<PyExecResult> {
    let py = project_root.join(".venv").join("bin").join("python");
    let script = project_root.join("execute_market_order.py");
    let output = Command::new(&py)
        .arg(&script)
        .arg("buy_limit")
        .arg("--token-id")
        .arg(token_id)
        .arg("--amount-usd")
        .arg(format!("{amount_usd:.2}"))
        .arg("--max-price")
        .arg(format!("{limit_price:.6}"))
        .current_dir(project_root)
        .output()
        .await
        .context("run python executor (limit)")?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let last =
        extract_last_json(&stdout).ok_or_else(|| anyhow!("python executor invalid output: {stdout}"))?;
    let res: PyExecResult = serde_json::from_value(last).context("parse python exec result")?;
    Ok(res)
}

async fn exec_balance(project_root: &Path) -> Result<BalanceResult> {
    let py = project_root.join(".venv").join("bin").join("python");
    let script = project_root.join("execute_market_order.py");
    let output = Command::new(&py)
        .arg(&script)
        .arg("balance")
        .current_dir(project_root)
        .output()
        .await
        .context("run python balance")?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let last = extract_last_json(&stdout).ok_or_else(|| anyhow!("python balance invalid output: {stdout}"))?;
    let res: BalanceResult = serde_json::from_value(last).context("parse balance result")?;
    Ok(res)
}

async fn exec_cancel_all(project_root: &Path) -> Result<CancelResult> {
    let py = project_root.join(".venv").join("bin").join("python");
    let script = project_root.join("execute_market_order.py");
    let output = Command::new(&py)
        .arg(&script)
        .arg("cancel_all")
        .current_dir(project_root)
        .output()
        .await
        .context("run python cancel_all")?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let last = extract_last_json(&stdout).ok_or_else(|| anyhow!("python cancel_all invalid output: {stdout}"))?;
    let res: CancelResult = serde_json::from_value(last).context("parse cancel_all result")?;
    Ok(res)
}

async fn exec_claim_resolved(project_root: &Path, max_claim: usize) -> Result<ClaimResolvedResult> {
    let py = project_root.join(".venv").join("bin").join("python");
    let script = project_root.join("execute_market_order.py");
    let output = Command::new(&py)
        .arg(&script)
        .arg("claim_resolved")
        .arg("--max")
        .arg(max_claim.to_string())
        .current_dir(project_root)
        .output()
        .await
        .context("run python claim_resolved")?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let last = extract_last_json(&stdout).ok_or_else(|| anyhow!("python claim_resolved invalid output: {stdout}"))?;
    let res: ClaimResolvedResult = serde_json::from_value(last).context("parse claim_resolved result")?;
    Ok(res)
}

async fn execute_selected_trades(
    cfg: &BotConfig,
    http: &Client,
    project_root: &Path,
    selected: &[CandidateTrade],
    remaining_usd: &mut f64,
    label: &str,
) -> Result<usize> {
    let mut placed = 0usize;
    for (idx, t) in selected.iter().enumerate() {
        if *remaining_usd < cfg.min_order_usd {
            info!(
                "{} stop: remaining_usd={} < min_order_usd={} (placed={})",
                label, *remaining_usd, cfg.min_order_usd, placed
            );
            break;
        }

        // Refresh best ask for final maker price cap (avoid post-only rejection).
        let best_ask = match fetch_best_ask(http, &t.token_id).await {
            Ok(v) if v > 0.0 && v < 1.0 => Some(v),
            Ok(_) => None,
            Err(e) => {
                warn!("{} best ask refresh failed token={}: {}", label, t.token_id, e);
                None
            }
        };
        let exec_price = maker_limit_price(
            t.fair_prob,
            cfg.mispricing_threshold,
            t.tick_size,
            cfg.maker_safety_ticks,
            best_ask,
        )
        .unwrap_or(t.market_price);

        let edge_exec = t.fair_prob - exec_price;
        if edge_exec < cfg.mispricing_threshold {
            info!(
                "{} skip trade[{}]: edge too small at maker price (market={} fair={} price={} edge_exec={} < threshold={})",
                label,
                idx + 1,
                t.market_slug,
                t.fair_prob,
                exec_price,
                edge_exec,
                cfg.mispricing_threshold
            );
            continue;
        }

        let k = kelly_fraction(t.fair_prob, exec_price);
        if k <= 0.0 {
            continue;
        }
        let f = k.min(cfg.max_kelly_fraction);

        let required_usd = t.min_size * exec_price;
        if required_usd > cfg.max_order_usd {
            info!(
                "{} skip trade[{}]: min_size constraint too large (market={} min_size={} price={} required_usd={} > max_order_usd={})",
                label,
                idx + 1,
                t.market_slug,
                t.min_size,
                exec_price,
                required_usd,
                cfg.max_order_usd
            );
            continue;
        }

        let mut order_usd = (*remaining_usd * f).min(cfg.max_order_usd);
        order_usd = order_usd.max(required_usd).max(cfg.min_order_usd);
        order_usd = ceil_to_cents(order_usd);
        if order_usd > cfg.max_order_usd {
            order_usd = cfg.max_order_usd;
        }
        if order_usd > *remaining_usd {
            order_usd = *remaining_usd;
        }
        if order_usd < cfg.min_order_usd || order_usd + 1e-9 < required_usd {
            info!(
                "{} skip trade[{}]: not enough remaining collateral for min order (market={} order_usd={} remaining_usd={} required_usd={} min_order_usd={})",
                label,
                idx + 1,
                t.market_slug,
                order_usd,
                *remaining_usd,
                required_usd,
                cfg.min_order_usd
            );
            continue;
        }

        info!(
            "{} placing maker GTC post-only trade[{}]: market={} token={} outcome={} limit_price={} order_usd={} remaining_usd={}",
            label,
            idx + 1,
            t.market_slug,
            t.token_id,
            t.outcome,
            exec_price,
            order_usd,
            *remaining_usd
        );

        journal_append(
            project_root,
            &serde_json::json!({
                "ts_utc": Utc::now().to_rfc3339(),
                "kind": "order_attempt",
                "label": label,
                "trade_index": idx + 1,
                "market_slug": t.market_slug,
                "token_id": t.token_id,
                "outcome": t.outcome,
                "fair_prob": t.fair_prob,
                "market_price": t.market_price,
                "best_ask": best_ask,
                "limit_price": exec_price,
                "edge_exec": edge_exec,
                "kelly_raw": k,
                "kelly_capped": f,
                "order_usd": order_usd,
                "remaining_usd": *remaining_usd,
                "order_type": "maker",
                "post_only": true,
            }),
        );

        let res = exec_buy_maker(project_root, &t.token_id, order_usd, exec_price).await?;
        let mut ok = res.ok;
        if !ok {
            let err = res.error.clone().unwrap_or_else(|| "unknown".to_string());
            if err.contains("invalid post-only order") || err.contains("crosses book") {
                warn!(
                    "{} maker post-only rejected (crosses book). retry as GTC limit (non-post-only): {}",
                    label, err
                );
                journal_append(
                    project_root,
                    &serde_json::json!({
                        "ts_utc": Utc::now().to_rfc3339(),
                        "kind": "order_result",
                        "label": label,
                        "trade_index": idx + 1,
                        "attempt": "maker",
                        "ok": res.ok,
                        "error": res.error,
                        "posted": res.posted,
                    }),
                );
                let res2 = exec_buy_limit(project_root, &t.token_id, order_usd, exec_price).await?;
                ok = res2.ok;
                if !res2.ok {
                    warn!(
                        "{} limit order failed: {}",
                        label,
                        res2.error.clone().unwrap_or_else(|| "unknown".to_string())
                    );
                    journal_append(
                        project_root,
                        &serde_json::json!({
                            "ts_utc": Utc::now().to_rfc3339(),
                            "kind": "order_result",
                            "label": label,
                            "trade_index": idx + 1,
                            "attempt": "limit",
                            "ok": res2.ok,
                            "error": res2.error,
                            "posted": res2.posted,
                        }),
                    );
                    continue;
                }
                info!(
                    "{} order posted ok trade[{}] maker_amount={:?} taker_amount={:?}",
                    label,
                    idx + 1,
                    res2.maker_amount,
                    res2.taker_amount
                );
                journal_append(
                    project_root,
                    &serde_json::json!({
                        "ts_utc": Utc::now().to_rfc3339(),
                        "kind": "order_result",
                        "label": label,
                        "trade_index": idx + 1,
                        "attempt": "limit",
                        "ok": res2.ok,
                        "error": res2.error,
                        "posted": res2.posted,
                        "maker_amount": res2.maker_amount,
                        "taker_amount": res2.taker_amount,
                    }),
                );
            } else {
                warn!("{} order exec failed trade[{}]: {}", label, idx + 1, err);
                journal_append(
                    project_root,
                    &serde_json::json!({
                        "ts_utc": Utc::now().to_rfc3339(),
                        "kind": "order_result",
                        "label": label,
                        "trade_index": idx + 1,
                        "attempt": "maker",
                        "ok": res.ok,
                        "error": res.error,
                        "posted": res.posted,
                    }),
                );
                continue;
            }
        } else {
            info!(
                "{} order posted ok trade[{}] maker_amount={:?} taker_amount={:?}",
                label,
                idx + 1,
                res.maker_amount,
                res.taker_amount
            );
            journal_append(
                project_root,
                &serde_json::json!({
                    "ts_utc": Utc::now().to_rfc3339(),
                    "kind": "order_result",
                    "label": label,
                    "trade_index": idx + 1,
                    "attempt": "maker",
                    "ok": res.ok,
                    "error": res.error,
                    "posted": res.posted,
                    "maker_amount": res.maker_amount,
                    "taker_amount": res.taker_amount,
                }),
            );
        }

        if ok {
            if let Err(e) = record_traded_slug(project_root, &t.market_slug) {
                warn!("record_traded_slug failed market={} err={}", t.market_slug, e);
            }
            placed += 1;
            *remaining_usd = (*remaining_usd - order_usd).max(0.0);
        }
    }

    Ok(placed)
}

async fn run_cycle(cfg: &BotConfig, http: &Client, project_root: &Path) -> Result<()> {
    info!(
        "cycle start dry_run={} llm_mode={:?} scan_target_markets={} threshold={} total_capital={} min_order={} max_order={} max_trades_per_cycle={} llm_batch_size={} intraday_only={} intraday_max_hours={}",
        cfg.dry_run,
        cfg.llm_mode,
        cfg.scan_target_markets,
        cfg.mispricing_threshold,
        cfg.total_capital_usd,
        cfg.min_order_usd,
        cfg.max_order_usd,
        cfg.max_trades_per_cycle,
        cfg.llm_batch_size,
        cfg.intraday_only,
        cfg.intraday_max_hours
    );

    if !cfg.dry_run && cfg.enable_auto_claim && cfg.claim_max_per_cycle > 0 {
        match exec_claim_resolved(project_root, cfg.claim_max_per_cycle).await {
            Ok(r) => {
                if r.ok {
                    let n = r.claimed.unwrap_or(0);
                    if n > 0 {
                        info!(
                            "claim_resolved ok claimed={} slugs={:?} txs={:?}",
                            n,
                            r.claimed_slugs.unwrap_or_default(),
                            r.tx_hashes.unwrap_or_default()
                        );
                    } else {
                        info!(
                            "claim_resolved ok claimed=0 attempted={}",
                            r.attempted.unwrap_or(0)
                        );
                    }
                } else {
                    warn!(
                        "claim_resolved failed: {}",
                        r.error.unwrap_or_else(|| "unknown".to_string())
                    );
                }
            }
            Err(e) => warn!("claim_resolved error: {}", e),
        }
    }

    let bal = exec_balance(project_root).await?;
    if !bal.ok {
        return Err(anyhow!(
            "balance check failed: {}",
            bal.error.unwrap_or_else(|| "unknown".to_string())
        ));
    }
    let balance_usd = bal.balance_usd.unwrap_or(0.0);
    let allowance_usd = bal.allowance_usd.unwrap_or(0.0);
    info!("collateral balance_usd={} allowance_usd={}", balance_usd, allowance_usd);
    if balance_usd < cfg.min_order_usd {
        info!(
            "insufficient collateral balance_usd={} (< min_order_usd={}); skip trading this cycle",
            balance_usd, cfg.min_order_usd
        );
        return Ok(());
    }

    let mut markets = fetch_tradable_markets(cfg, http).await?;
    info!("scanned tradable markets={}", markets.len());
    if markets.len() < 500 {
        return Err(anyhow!(
            "too few tradable markets scanned: {} (<500)",
            markets.len()
        ));
    }

    let now_ts = Utc::now().timestamp();
    let intraday_count = markets.iter().filter(|m| is_intraday(cfg, m, now_ts)).count();
    info!("intraday markets scanned={} (max_hours={})", intraday_count, cfg.intraday_max_hours);

    // Prefer valuing more liquid markets first.
    markets.sort_by(|a, b| {
        // Intraday markets first when configured.
        if cfg.intraday_only {
            let ai = is_intraday(cfg, a, now_ts);
            let bi = is_intraday(cfg, b, now_ts);
            if ai != bi {
                return bi.cmp(&ai);
            }
        }
        let sa = (a.volume_24h.ln_1p() * 0.7) + (a.liquidity.ln_1p() * 0.3);
        let sb = (b.volume_24h.ln_1p() * 0.7) + (b.liquidity.ln_1p() * 0.3);
        sb.partial_cmp(&sa).unwrap_or(std::cmp::Ordering::Equal)
    });

    let markets_for_value: Cow<'_, [MarketRecord]> = if cfg.intraday_only {
        Cow::Owned(
            markets
                .iter()
                .filter(|m| is_intraday(cfg, m, now_ts))
                .cloned()
                .collect::<Vec<_>>(),
        )
    } else {
        Cow::Borrowed(&markets)
    };
    if markets_for_value.is_empty() {
        info!("no markets to value under current filters (intraday_only={})", cfg.intraday_only);
        return Ok(());
    }

    let target_value = if cfg.intraday_only {
        // Only value what we can actually trade (intraday markets). This keeps the 10-min loop bounded.
        env_usize("VALUE_MARKETS", markets_for_value.len()).clamp(1, markets_for_value.len())
    } else {
        let mut t =
            env_usize("VALUE_MARKETS", cfg.scan_target_markets).clamp(500, cfg.scan_target_markets);
        t = t.min(markets_for_value.len());
        t
    };

    info!(
        "valuing markets target={} available={}",
        target_value,
        markets_for_value.len()
    );
    let btc_fair = estimate_btc5m_fair_probs(cfg, http, markets_for_value.as_ref(), now_ts).await;
    if !btc_fair.is_empty() {
        info!("btc5m fair probs computed markets={}", btc_fair.len());
    }

    let bankroll_usd = balance_usd.min(cfg.total_capital_usd);
    if cfg.max_trades_per_cycle == 0 {
        info!("max_trades_per_cycle=0; skip trading");
        return Ok(());
    }

    // Execute BTC 5m trades as early as possible (before LLM) so we don't miss the 5-minute window.
    let mut remaining_usd = bankroll_usd;
    let mut placed_total = 0usize;
    let mut btc_placed = 0usize;

    if !cfg.dry_run {
        match exec_cancel_all(project_root).await {
            Ok(r) => {
                if r.ok {
                    info!("cancel_all ok cancelled={}", r.cancelled.unwrap_or(0));
                } else {
                    warn!(
                        "cancel_all failed: {}",
                        r.error.unwrap_or_else(|| "unknown".to_string())
                    );
                }
            }
            Err(e) => warn!("cancel_all error: {}", e),
        }
    }

    if !cfg.dry_run && cfg.allow_btc_updown_5m && placed_total < cfg.max_trades_per_cycle {
        let btc_current: Vec<MarketRecord> = markets_for_value
            .as_ref()
            .iter()
            .filter(|m| {
                let Some(start_ts) = parse_btc5m_start_ts(cfg, &m.market_slug) else {
                    return false;
                };
                if now_ts < start_ts {
                    return false;
                }
                let end_ts = start_ts + 300;
                let time_left = end_ts - now_ts;
                time_left >= 60
            })
            .cloned()
            .collect();

        if !btc_current.is_empty() {
            let mut btc_tokens: HashSet<String> = HashSet::new();
            for m in &btc_current {
                for t in &m.token_ids {
                    btc_tokens.insert(t.clone());
                }
            }
            let mut best_asks_btc: HashMap<String, f64> = HashMap::new();
            for token in btc_tokens {
                match fetch_best_ask(http, &token).await {
                    Ok(ask) if ask > 0.0 && ask < 1.0 => {
                        best_asks_btc.insert(token, ask);
                    }
                    Ok(_) => {}
                    Err(e) => warn!("btc5m best ask fetch failed token={}: {}", token, e),
                }
            }

            let btc_cands = pick_candidate_trades(
                cfg,
                remaining_usd,
                &btc_current,
                &btc_fair,
                Some(&best_asks_btc),
                now_ts,
                true,
            );
            let mut btc_best = btc_cands.into_iter().take(1).collect::<Vec<_>>();
            if btc_best.is_empty() {
                let btc_cands_relaxed = pick_candidate_trades(
                    cfg,
                    remaining_usd,
                    &btc_current,
                    &btc_fair,
                    Some(&best_asks_btc),
                    now_ts,
                    false,
                );
                btc_best = btc_cands_relaxed.into_iter().take(1).collect::<Vec<_>>();
            }
            if !btc_best.is_empty() {
                info!("btc5m early selected trades={}", btc_best.len());
                btc_placed = execute_selected_trades(
                    cfg,
                    http,
                    project_root,
                    &btc_best,
                    &mut remaining_usd,
                    "btc5m",
                )
                .await?;
                placed_total += btc_placed;
            }
        }
    }

    if cfg.dry_run {
        info!("dry-run: skip execution");
        return Ok(());
    }
    if placed_total >= cfg.max_trades_per_cycle {
        info!(
            "cycle end placed_total={} remaining_usd={}",
            placed_total, remaining_usd
        );
        return Ok(());
    }
    if remaining_usd < cfg.min_order_usd {
        info!(
            "cycle end: remaining_usd={} < min_order_usd={} placed_total={}",
            remaining_usd, cfg.min_order_usd, placed_total
        );
        return Ok(());
    }

    let other_markets: Vec<MarketRecord> = markets_for_value
        .as_ref()
        .iter()
        .filter(|m| parse_btc5m_start_ts(cfg, &m.market_slug).is_none())
        .cloned()
        .collect();
    let mut fair = if other_markets.is_empty() {
        HashMap::new()
    } else {
        let target_other = target_value.min(other_markets.len()).max(1);
        estimate_fair_probs(cfg, http, &other_markets, target_other).await?
    };
    if btc_placed == 0 {
        for (k, v) in btc_fair.iter() {
            fair.insert(k.clone(), v.clone());
        }
    }

    info!(
        "fair probs returned markets={} (llm+btc5m) target={}",
        fair.len(),
        target_value
    );
    if fair.is_empty() {
        return Err(anyhow!("no fair-prob markets (llm returned 0 and btc5m empty)"));
    }
    if fair.len() < target_value {
        warn!(
            "fair probs returned partial set (got={} target={}); continuing with partial set",
            fair.len(),
            target_value
        );
    }

    // Use executable prices (best ask) for trade selection to avoid Gamma snapshot mismatches.
    // Only crawl orderbooks for markets we have fair values for (and skip BTC once we've traded it).
    let mut tokens: HashSet<String> = HashSet::new();
    for m in markets_for_value.as_ref() {
        if btc_placed > 0 && parse_btc5m_start_ts(cfg, &m.market_slug).is_some() {
            continue;
        }
        if !fair.contains_key(&m.market_slug) {
            continue;
        }
        for t in &m.token_ids {
            tokens.insert(t.clone());
        }
    }
    let mut best_asks_by_token: HashMap<String, f64> = HashMap::new();
    for token in tokens {
        match fetch_best_ask(http, &token).await {
            Ok(ask) => {
                if ask > 0.0 && ask < 1.0 {
                    best_asks_by_token.insert(token, ask);
                }
            }
            Err(e) => warn!("best ask fetch failed token={}: {}", token, e),
        }
    }

    let slots = cfg.max_trades_per_cycle.saturating_sub(placed_total);
    if slots == 0 {
        info!(
            "cycle end placed_total={} remaining_usd={}",
            placed_total, remaining_usd
        );
        return Ok(());
    }

    let mut candidates = pick_candidate_trades(
        cfg,
        remaining_usd,
        &markets,
        &fair,
        Some(&best_asks_by_token),
        now_ts,
        true,
    );
    if candidates.is_empty() {
        info!("no candidates under live best-ask mispricing; fallback to maker quoting");
        candidates = pick_candidate_trades(
            cfg,
            remaining_usd,
            &markets,
            &fair,
            Some(&best_asks_by_token),
            now_ts,
            false,
        );
    }
    if candidates.is_empty() {
        info!("no candidate trade found (edge < threshold or order < min)");
        info!(
            "cycle end placed_total={} remaining_usd={}",
            placed_total, remaining_usd
        );
        return Ok(());
    }

    let mut selected: Vec<CandidateTrade> = Vec::new();
    let mut used_markets: HashSet<String> = HashSet::new();
    let mut used_events: HashSet<String> = HashSet::new();
    for cand in candidates {
        if btc_placed > 0 && parse_btc5m_start_ts(cfg, &cand.market_slug).is_some() {
            continue;
        }
        if used_markets.contains(&cand.market_slug) {
            continue;
        }
        if !cand.event_slug.is_empty() && used_events.contains(&cand.event_slug) {
            continue;
        }
        used_markets.insert(cand.market_slug.clone());
        if !cand.event_slug.is_empty() {
            used_events.insert(cand.event_slug.clone());
        }
        selected.push(cand);
        if selected.len() >= slots {
            break;
        }
    }
    if selected.is_empty() {
        info!("no selectable trades after de-duplication");
        info!(
            "cycle end placed_total={} remaining_usd={}",
            placed_total, remaining_usd
        );
        return Ok(());
    }

    info!(
        "selected trades={} slots={} placed_total={} bankroll_remaining={}",
        selected.len(),
        slots,
        placed_total,
        remaining_usd
    );
    for (idx, t) in selected.iter().enumerate() {
        info!(
            "trade[{}] market={} outcome={} token={} price={} fair={} edge={} kelly={} usd_est={}",
            idx + 1,
            t.market_slug,
            t.outcome,
            t.token_id,
            t.market_price,
            t.fair_prob,
            t.edge_abs,
            t.kelly_fraction,
            t.order_usd
        );
    }

    let placed_main = execute_selected_trades(
        cfg,
        http,
        project_root,
        &selected,
        &mut remaining_usd,
        "main",
    )
    .await?;
    placed_total += placed_main;

    info!(
        "cycle end placed_total={} (btc5m={} main={}) remaining_usd={}",
        placed_total, btc_placed, placed_main, remaining_usd
    );
    Ok(())
}

fn project_root() -> Result<PathBuf> {
    let cwd = std::env::current_dir().context("get cwd")?;
    // Expect running from polymarket_bot/; if running from rust_bot, use parent.
    if cwd.join(".env").exists() {
        return Ok(cwd);
    }
    if let Some(p) = cwd.parent() {
        if p.join(".env").exists() {
            return Ok(p.to_path_buf());
        }
    }
    Err(anyhow!(
        "cannot locate project root with .env from cwd={}",
        cwd.display()
    ))
}

#[tokio::main]
async fn main() -> Result<()> {
    dotenvy::dotenv().ok();
    // Optional local overrides written by auto-tuning scripts (kept out of git via .gitignore).
    dotenvy::from_filename_override(".env.autotune").ok();
    tracing_subscriber::fmt()
        .with_ansi(false)
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env().add_directive("info".parse().unwrap()))
        .init();

    let args = Args::parse();
    let cfg = BotConfig::from_env()?;

    let root = project_root()?;
    let http = Client::builder()
        .timeout(Duration::from_secs(20))
        .user_agent("polymarket_rust_bot/0.1")
        .build()
        .context("build http client")?;

    loop {
        let start = Utc::now();
        let cycle_res = run_cycle(&cfg, &http, &root).await;
        match cycle_res {
            Ok(()) => {}
            Err(e) => {
                warn!("cycle error: {:#}", e);
                if args.once {
                    return Err(e);
                }
                let backoff = Duration::from_secs(cfg.cycle_error_backoff_seconds);
                info!("cycle error backoff sleep_for={:?}", backoff);
                tokio::time::sleep(backoff).await;
                continue;
            }
        }

        if args.once {
            break;
        }

        let elapsed = (Utc::now() - start).to_std().unwrap_or(Duration::from_secs(cfg.loop_seconds));
        let sleep_for = Duration::from_secs(cfg.loop_seconds).saturating_sub(elapsed);
        info!("cycle done elapsed={:?} sleep_for={:?}", elapsed, sleep_for);
        tokio::time::sleep(sleep_for).await;
    }

    Ok(())
}
