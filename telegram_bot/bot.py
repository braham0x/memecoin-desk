#!/usr/bin/env python3
"""Telegram bot for the Memecoin Desk — PAPER MODE ONLY.

The bot is a read-only window into the desk plus a button to trigger a
paper run. It can NEVER place a real trade, move real money, or touch
keys: there is no real-execution code in this project at all, and the
bot refuses any message asking for it.

Auth: the bot token lives in the Secure Vault (connection
custom.telegram) and never appears in a file, env var, log or chat.
At startup the bot fetches an "hsurr:..." surrogate from authd and
passes it to python-telegram-bot as the token. The surrogate goes
RAW into the request URL path, where Sentinel swaps it for the real
token on egress to api.telegram.org. Never percent-encode it and
never log it. A stale surrogate (Telegram 401/InvalidToken) is
re-fetched and the bot rebuilds itself.

Allowed chat: TELEGRAM_ALLOWED_CHAT_ID env var, else the file
telegram_bot/allowed_chat_id (one chat id, digits only). Until one
is set the bot starts fine but replies to nobody. Every other chat
is ignored silently (no reply).

Usage:
  TELEGRAM_ALLOWED_CHAT_ID=... .venv/bin/python telegram_bot/bot.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import Update
from telegram.error import InvalidToken, NetworkError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import desk  # noqa: E402

logger = logging.getLogger("memecoin-desk-bot")

DESK_DIR = desk.DESK_DIR
RUN_STATE_FILE = Path(__file__).resolve().parent / ".last_run"
ALLOWED_CHAT_FILE = Path(__file__).resolve().parent / "allowed_chat_id"
RUN_COOLDOWN = timedelta(minutes=30)
RUN_TIMEOUT_SECS = 900  # a full live-API run takes ~2 minutes; allow 15

# The egress proxy + Sentinel swap are slow: PTB's 5s default read
# timeout is too short. Long-polling needs a read timeout above the
# getUpdates long-poll window as well.
REQUEST_TIMEOUTS = dict(connect_timeout=15, read_timeout=65,
                        write_timeout=15, pool_timeout=10)

# A Telegram bot token looks like 123456789:AAE... (35 chars after the colon).
TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{35}\b")
# Words that mean "do this for real" — the desk is paper-only, always.
REAL_TRADE_RE = re.compile(
    r"\b(real trade|real money|real buy|buy for real|spend real|withdraw|"
    r"private key|seed phrase|mnemonic)\b",
    re.IGNORECASE,
)

_RUN_LOCK = asyncio.Lock()


def _sanitize_no_proxy() -> None:
    """httpx chokes parsing IPv6 entries ([::1], ::1, fd8b:...) in
    no_proxy as URL patterns, which breaks client construction. The
    VM's no_proxy carries several. Keep plain hostnames and IPv4
    only; the bot never talks to the dropped hosts directly. Safe to
    call repeatedly."""
    for name in ("no_proxy", "NO_PROXY"):
        value = os.environ.get(name, "")
        if not value:
            continue
        kept = [e.strip() for e in value.split(",")
                if e.strip() and re.fullmatch(r"[A-Za-z0-9_.-]+", e.strip())]
        os.environ[name] = ",".join(kept)


def _fetch_surrogate() -> str | None:
    """Fetch the authd surrogate for the registered custom.telegram
    credential. Returns None (never raises) when authd cannot supply
    one. The surrogate is a reference, not the token: it only works
    on this VM's approved egress, and it is never stored or logged."""
    try:
        sys.path.insert(
            0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import (
            DynamicCredentialError,
            dynamic_credential_entry,
        )
        entry = dynamic_credential_entry("custom.telegram")
        surrogate = str(entry["surrogate"]).strip()
        if not surrogate.startswith("hsurr:"):
            logger.warning("authd returned a non-surrogate value")
            return None
        return surrogate
    except (DynamicCredentialError, OSError) as exc:
        logger.warning("could not fetch Telegram surrogate: %s", exc)
        return None


# ------------------------------------------------------------ access control
def allowed_chat_id() -> str | None:
    """Whitelisted chat id: env var first, else the allowed_chat_id
    file next to this module. A chat id is not a secret."""
    v = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    if v:
        return v
    try:
        v = ALLOWED_CHAT_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return v or None


def is_allowed(update: Update) -> bool:
    """True only for the whitelisted chat. Default-deny: anything else,
    including when no ID is configured yet, is ignored silently."""
    allowed = allowed_chat_id()
    chat = update.effective_chat
    if not allowed or chat is None:
        return False
    return str(chat.id) == allowed


def _log_command(update: Update, command: str) -> None:
    # Log command names + chat id only — never message text.
    chat = update.effective_chat
    logger.info("command /%s from chat %s", command, chat.id if chat else "?")

# ------------------------------------------------------------ run scheduling
def check_run_allowed(now: datetime | None = None) -> tuple[bool, int]:
    """Rate limit for /run: at most one run per 30 minutes.

    Returns (allowed, wait_seconds). The timestamp is kept in a file so
    a bot restart does not reset the cooldown."""
    now = now or datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(RUN_STATE_FILE.read_text().strip())
    except (OSError, ValueError):
        return True, 0
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    wait = RUN_COOLDOWN - (now - last)
    if wait.total_seconds() > 0:
        return False, int(wait.total_seconds())
    return True, 0


def mark_run_started(now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    RUN_STATE_FILE.write_text(now.isoformat(), encoding="utf-8")


async def _do_run(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run the orchestrator in the background, then report the outcome."""
    async with _RUN_LOCK:
        mark_run_started()
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["./run-live.sh", "run"],
                cwd=str(DESK_DIR),
                capture_output=True,
                text=True,
                timeout=RUN_TIMEOUT_SECS,
            )
        except subprocess.TimeoutExpired:
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ The desk run timed out (over 15 min). "
                     "No result to report — check the desk logs.",
            )
            return
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-800:]
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ The desk run failed (exit "
                     f"{proc.returncode}). Paper mode — nothing moved.\n\n{tail}",
            )
            return
        try:
            handoffs = json.loads(proc.stdout)
        except json.JSONDecodeError:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ The run finished but its output was not valid JSON, "
                     "so I can't summarise it. Check the desk logs.",
            )
            return
        await context.bot.send_message(
            chat_id=chat_id,
            text=desk.summarise_run(handoffs),
            parse_mode="Markdown",
        )


# ----------------------------------------------------------------- handlers
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "start")
        return
    _log_command(update, "start")
    await update.message.reply_text(
        "👋 Memecoin Desk bot — *paper trading only.*\n\n"
        "I watch the desk for you. No real money ever moves here; "
        "there is no real-trading code in this project.\n\n"
        "• /status — open paper positions + P&L\n"
        "• /run — run today's scan now (paper, ~2 min)\n"
        "• /watchlist — tomorrow's watchlist\n"
        "• /decisions — recent agent decisions\n"
        "• /help — this list",
        parse_mode="Markdown",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "help")
        return
    _log_command(update, "help")
    await update.message.reply_text(
        "Commands (paper mode only):\n"
        "/status — open positions, P&L, today's decisions\n"
        "/run — trigger a full paper run now (max 1 per 30 min)\n"
        "/watchlist — tomorrow's watchlist from the Analyst\n"
        "/decisions — last 10 agent decisions\n"
        "/help — this list\n\n"
        "I can't do real trades, move real money, or handle keys.",
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "status")
        return
    _log_command(update, "status")
    try:
        text = desk.format_status()
    except Exception as exc:  # state unreadable — say so, don't crash
        logger.warning("status failed: %s", exc)
        text = "Couldn't read desk state right now. Try again later."
    await update.message.reply_text(text, parse_mode="Markdown")


async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "watchlist")
        return
    _log_command(update, "watchlist")
    try:
        text = desk.format_watchlist()
    except Exception as exc:
        logger.warning("watchlist failed: %s", exc)
        text = "Couldn't read the watchlist right now. Try again later."
    await update.message.reply_text(text)


async def cmd_decisions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "decisions")
        return
    _log_command(update, "decisions")
    try:
        text = desk.format_decisions()
    except Exception as exc:
        logger.warning("decisions failed: %s", exc)
        text = "Couldn't read decisions right now. Try again later."
    await update.message.reply_text(text)


async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "run")
        return
    _log_command(update, "run")
    if _RUN_LOCK.locked():
        await update.message.reply_text(
            "A run is already in progress — I'll report when it finishes.")
        return
    allowed, wait = check_run_allowed()
    if not allowed:
        mins = wait // 60
        await update.message.reply_text(
            f"⏳ Only one run per 30 min — next run available in "
            f"{mins} min {wait % 60}s.")
        return
    await update.message.reply_text(
        "🔍 Running today's scan… about 2 minutes. "
        "I'll report back when it's done. (Paper mode — no real money.)")
    asyncio.create_task(_do_run(update.effective_chat.id, context))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Non-command text, allowed chat only. Guards: never accept a token
    or key pasted in chat, and refuse anything asking for real trading."""
    if not is_allowed(update):
        return
    text = update.message.text or ""
    if TOKEN_RE.search(text) or "hsurr:" in text:
        # Do NOT store or log the token/surrogate (or the message) —
        # refuse only.
        logger.info("refused a pasted token-like string from the allowed chat")
        await update.message.reply_text(
            "I can't take tokens here. Bot tokens go through the secure "
            "flow only — never paste one in chat.")
        return
    if REAL_TRADE_RE.search(text):
        await update.message.reply_text(
            "This desk is paper trading only. I can't place real trades, "
            "move real money, or handle keys — and there is no code here "
            "that could.")
        return
    await update.message.reply_text(
        "I only answer commands — try /help for the list.")


def _log_unregistered(update: Update, command: str) -> None:
    # Log the chat id only (so Braham can find his own id in the logs
    # and whitelist it). Never log message text.
    chat = update.effective_chat
    if chat is not None:
        logger.info("ignored /%s from unregistered chat %s", command, chat.id)


async def _on_polling_error(update: object,
                            context: ContextTypes.DEFAULT_TYPE) -> None:
    """Error handler for polling (and handler) errors.

    PTB's polling loop already retries a dropped long-poll forever
    (network_retry_loop, max_retries=-1), so a NetworkError here is
    routine, not a crash: log one warning line and let polling
    continue. Without a registered handler PTB logs every transient
    drop as a full ERROR traceback ("No error handlers are
    registered"), which looks like a crash when it is not. Anything
    that is not a NetworkError is a real bug — keep the full
    traceback so it stays visible. Must never raise.
    """
    err = context.error
    if isinstance(err, NetworkError):
        logger.warning("long-poll dropped (%s); retrying", err)
        return
    logger.error("bot error: %s", err, exc_info=err)


# ---------------------------------------------------------------------- main
def _build_app(surrogate: str) -> Application:
    """Build the PTB application with the surrogate as the token and
    generous timeouts (see REQUEST_TIMEOUTS). The surrogate is passed
    RAW: PTB puts it in the request URL path, where Sentinel swaps it
    for the real token on egress."""
    request = HTTPXRequest(**REQUEST_TIMEOUTS)
    app = (Application.builder().token(surrogate).request(request)
           .get_updates_request(request).build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("watchlist", cmd_watchlist))
    app.add_handler(CommandHandler("decisions", cmd_decisions))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    # Polling drops are retried by PTB's loop already; this handler
    # only makes them log as one warning line instead of a crash-like
    # ERROR traceback. It never raises.
    app.add_error_handler(_on_polling_error)
    return app


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # httpx logs every request URL at INFO, and the URL carries the
    # surrogate in its path. The surrogate is not the real token, but
    # it must never land in a log file. Silence httpx/httpcore INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    _sanitize_no_proxy()
    if allowed_chat_id():
        logger.info("Whitelisted chat: %s", allowed_chat_id())
    else:
        logger.warning(
            "No whitelisted chat configured — the bot will reply to "
            "nobody until TELEGRAM_ALLOWED_CHAT_ID is set or the chat id "
            "is written to telegram_bot/allowed_chat_id. Send /start to "
            "the bot and read its chat id from this log.")
    # Poll forever, rebuilding on a stale surrogate. InvalidToken means
    # Telegram rejected the credential: re-fetch a fresh surrogate and
    # retry. Back off between failures so a persistent auth problem
    # never becomes a tight crash loop.
    failures = 0
    while True:
        surrogate = _fetch_surrogate()
        if surrogate is None:
            logger.error(
                "No Telegram credential available from the Secure Vault "
                "(custom.telegram). Retrying in 60s.")
            time.sleep(60)
            failures += 1
            if failures >= 5:
                logger.error("Credential unavailable 5 times in a row — "
                             "backing off 10 minutes.")
                time.sleep(600)
                failures = 0
            continue
        failures = 0
        try:
            app = _build_app(surrogate)
            logger.info("Bot starting (polling).")
            # Drop stale updates: a /run queued while the bot was down
            # must not fire on restart.
            app.run_polling(drop_pending_updates=True)
            return 0
        except InvalidToken:
            logger.warning(
                "Telegram rejected the credential (stale surrogate?) — "
                "re-fetching a fresh one and rebuilding.")
            time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
