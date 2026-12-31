#!/bin/bash
# Memecoin Desk Telegram bot — liveness check (cron, every 5 min).
# Final safety net only: bot.py self-heals polling failures and
# supervisor.sh restarts hard crashes within seconds. This cron
# starts the supervisor if neither bot nor supervisor is running.
# systemd user services do not work on this VM (no user bus), so this
# cron check is the durable route. No secrets in this file.
set -u
BOT_DIR="$HOME/workspace/memecoin-desk"
LOG="$BOT_DIR/telegram_bot/bot.log"
if pgrep -f "telegram_bot/bot.p[y]" >/dev/null 2>&1; then
  exit 0
fi
if pgrep -f "telegram_bot/superviso[r].sh" >/dev/null 2>&1; then
  exit 0
fi
cd "$BOT_DIR" || exit 1
echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: bot+supervisor not running, starting supervisor" >> "$LOG"
nohup bash telegram_bot/supervisor.sh >> "$LOG" 2>&1 &
