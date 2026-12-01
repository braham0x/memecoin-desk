#!/bin/bash
# Start the Memecoin Desk Telegram bot (polling, paper mode only).
# No token lives here or in any env file: the bot fetches an authd
# surrogate for the registered custom.telegram credential at startup
# (token in the Secure Vault only). The whitelisted chat id comes from
# TELEGRAM_ALLOWED_CHAT_ID or telegram_bot/allowed_chat_id.
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python telegram_bot/bot.py
