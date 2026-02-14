#!/usr/bin/env bash
set -euo pipefail

BOT_DIR="/Users/xyu/Documents/New project/polymarket_bot"
PID_FILE="$BOT_DIR/.bot.pid"
LOG_FILE="$BOT_DIR/rust_bot.log"
RUST_DIR="$BOT_DIR/rust_bot"
RUST_BIN="$RUST_DIR/target/release/polymarket_rust_bot"

is_running() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  ps -p "$pid" -o command= 2>/dev/null | grep -Eiq "polymarket_rust_bot"
}

get_pid_from_file() {
  if [[ -f "$PID_FILE" ]]; then
    tr -d '[:space:]' < "$PID_FILE"
  fi
}

cleanup_stale_pid_file() {
  local pid
  pid="$(get_pid_from_file || true)"
  if [[ -n "$pid" ]] && ! is_running "$pid"; then
    rm -f "$PID_FILE"
  fi
}

status() {
  cleanup_stale_pid_file
  local pid
  pid="$(get_pid_from_file || true)"
  if [[ -n "$pid" ]] && is_running "$pid"; then
    echo "running pid=$pid"
  else
    echo "stopped"
  fi
}

stop_bot() {
  cleanup_stale_pid_file
  local pid
  pid="$(get_pid_from_file || true)"

  if [[ -n "$pid" ]] && is_running "$pid"; then
    kill "$pid" || true
    sleep 1
  fi

  # Defensive cleanup of duplicate bot processes.
  pgrep -f "polymarket_rust_bot" >/dev/null 2>&1 && pkill -f "polymarket_rust_bot" || true
  rm -f "$PID_FILE"
  echo "stopped"
}

start_bot() {
  cleanup_stale_pid_file
  local pid
  pid="$(get_pid_from_file || true)"
  if [[ -n "$pid" ]] && is_running "$pid"; then
    echo "already_running pid=$pid"
    return 0
  fi

  # Ensure no duplicates survive before launching a single instance.
  pgrep -f "polymarket_rust_bot" >/dev/null 2>&1 && pkill -f "polymarket_rust_bot" || true

  cd "$BOT_DIR"

  (cd "$RUST_DIR" && cargo build --release)

  nohup "$RUST_BIN" >> "$LOG_FILE" 2>&1 &
  local new_pid=$!
  echo "$new_pid" > "$PID_FILE"
  sleep 1
  if is_running "$new_pid"; then
    echo "started pid=$new_pid"
  else
    echo "failed_to_start"
    exit 1
  fi
}

restart_bot() {
  stop_bot
  start_bot
}

case "${1:-}" in
  start)
    start_bot
    ;;
  stop)
    stop_bot
    ;;
  restart)
    restart_bot
    ;;
  status)
    status
    ;;
  *)
    echo "usage: $0 {start|stop|restart|status}"
    exit 2
    ;;
esac
