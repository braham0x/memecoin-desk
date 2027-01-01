#!/usr/bin/env python3
"""Telegram bot for the Memecoin Desk — the desk's front door.

Braham runs the desk from here with taps: a main menu (/start) with a
button for every service — Status, Run desk, Decisions, Watchlist,
Check a token, Wallet & funding, Help. No command typing needed, and
no trip to the main chat to ask questions or start things.

The bot is READ-ONLY plus one run trigger and one key reveal. It
reads the desk DB (mode=ro), runs ad-hoc Rug Checker verdicts, and
shows the hot wallet. On Braham's explicit tap-through confirmation
(and only in his whitelisted chat) it shows him his own wallet
private key in a copyable code block that auto-deletes after 60
seconds, so he can import the wallet into Phantom himself; the key
is read from the key file at reveal time only and is never logged
or stored. It can NEVER flip execution flags, arm live trading, or
move funds: there is no code here that writes config, signs, or
sends a transaction. Arming stays a deliberate step in the main
chat. The desk run it triggers (./run-live.sh run) follows whatever
mode config.yaml says — paper unless Braham armed it there.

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
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, InvalidToken, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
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
# getUpdates long-poll window. Must stay well under read_timeout so a
# slow egress proxy cannot make every poll look like a read timeout.
POLL_TIMEOUT_SECS = 20
BOOTSTRAP_RETRIES = 5
# Sync desk calls run in a thread with a hard cap, so a hung DB/RPC
# lookup can never freeze the event loop (and with it, polling and
# every other tap). The thread itself may linger; the handler replies
# with the fallback instead of going silent.
DESK_TIMEOUT_SECS = 20
WALLET_TIMEOUT_SECS = 30
CHECK_TIMEOUT_SECS = 90

# A Telegram bot token looks like 123456789:AAE... (35 chars after the colon).
TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{35}\b")
# Words that mean "do this for real" — the desk is paper-only, always.
REAL_TRADE_RE = re.compile(
    r"\b(real trade|real money|real buy|buy for real|spend real|withdraw|"
    r"private key|seed phrase|mnemonic)\b",
    re.IGNORECASE,
)

_RUN_LOCK = asyncio.Lock()
# Set by our SIGINT/SIGTERM handler so the self-healing main loop can
# tell "operator stopped us" apart from "polling died, restart".
_STOP_REQUESTED = False


def _is_message_not_modified(err: BaseException) -> bool:
    return isinstance(err, BadRequest) and \
        "message is not modified" in str(err).lower()


async def _safe_edit(query, text: str, **kwargs) -> bool:
    """edit_message_text that never raises for the routine failures.

    Tapping the same menu button twice makes Telegram reject the edit
    with BadRequest "Message is not modified" — that is success (the
    user already sees exactly this), not an error, and it must never
    bubble into the error handler or kill polling. Other BadRequest /
    NetworkError failures are logged (type only, never message text)
    and swallowed so one failed edit cannot take the bot down."""
    try:
        await query.edit_message_text(text, **kwargs)
        return True
    except BadRequest as err:
        if _is_message_not_modified(err):
            logger.info("edit skipped: message already shows this content")
        else:
            logger.warning("edit rejected by Telegram (%s)",
                           type(err).__name__)
        return False
    except NetworkError as err:
        logger.warning("edit failed on network (%s)", type(err).__name__)
        return False


async def _safe_edit_message(message, text: str, **kwargs) -> bool:
    """Same as _safe_edit but for a Message we sent (the ack message
    a command handler edits into its result)."""
    try:
        await message.edit_text(text, **kwargs)
        return True
    except BadRequest as err:
        if _is_message_not_modified(err):
            logger.info("edit skipped: message already shows this content")
        else:
            logger.warning("edit rejected by Telegram (%s)",
                           type(err).__name__)
        return False
    except NetworkError as err:
        logger.warning("edit failed on network (%s)", type(err).__name__)
        return False


async def _call_sync(func, timeout: float, *args):
    """Run a blocking desk call off the event loop, with a timeout."""
    return await asyncio.wait_for(asyncio.to_thread(func, *args), timeout)


async def _desk_text(func, fallback: str, label: str,
                     timeout: float | None = None, *args) -> str:
    """Sync desk formatter -> text, off-loop and time-capped. Any
    failure (including timeout) yields the fallback, never silence."""
    try:
        return await _call_sync(func, timeout or DESK_TIMEOUT_SECS, *args)
    except Exception as exc:  # noqa: BLE001 - handler must still reply
        logger.warning("%s failed (%s)", label, type(exc).__name__)
        return fallback


def _format_watchlist_combined() -> str:
    return (desk.format_smart_wallet_watchlist() + "\n\n"
            + desk.format_watchlist())


async def _ack_then_edit(update: Update, ack_text: str, result_coro,
                         **edit_kwargs) -> None:
    """Command path: reply IMMEDIATELY with an ack so Braham always
    sees the bot heard him, then edit that ack into the result."""
    ack = await update.message.reply_text(ack_text)
    text = await result_coro
    if ack is not None and hasattr(ack, "edit_text"):
        await _safe_edit_message(ack, text, **edit_kwargs)
    else:  # ack message unavailable — send the result fresh
        await update.message.reply_text(text, **edit_kwargs)

# ------------------------------------------------------------ main menu
# Every service as a tap. Callback data is "menu:<action>"; the
# handler in on_menu_callback dispatches on it.
MENU_BUTTONS = [
    [InlineKeyboardButton("📊 Status", callback_data="menu:status"),
     InlineKeyboardButton("▶️ Run desk", callback_data="menu:run")],
    [InlineKeyboardButton("📝 Decisions", callback_data="menu:decisions"),
     InlineKeyboardButton("👀 Watchlist", callback_data="menu:watchlist")],
    [InlineKeyboardButton("🔍 Check a token", callback_data="menu:check"),
     InlineKeyboardButton("👛 Wallet", callback_data="menu:wallet")],
    [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
]
MAIN_MENU_MARKUP = InlineKeyboardMarkup(MENU_BUTTONS)
BACK_MARKUP = InlineKeyboardMarkup(
    [[InlineKeyboardButton("🏠 Main menu", callback_data="menu:menu")]])
WALLET_MARKUP = InlineKeyboardMarkup([
    [InlineKeyboardButton("🔑 My wallet key", callback_data="menu:key")],
    [InlineKeyboardButton("🔑 Ink wallet key", callback_data="menu:inkkey")],
    [InlineKeyboardButton("🏠 Main menu", callback_data="menu:menu")],
])
INK_KEY_CONFIRM_MARKUP = InlineKeyboardMarkup([
    [InlineKeyboardButton("Yes, show my Ink key",
                          callback_data="menu:inkkey_confirm")],
    [InlineKeyboardButton("Cancel", callback_data="menu:wallet")],
])
KEY_CONFIRM_MARKUP = InlineKeyboardMarkup([
    [InlineKeyboardButton("Yes, show my key",
                          callback_data="menu:key_confirm")],
    [InlineKeyboardButton("Cancel", callback_data="menu:wallet")],
])
KEY_AUTO_DELETE_SECS = 60


def main_menu_text() -> str:
    """Text for /start and the 🏠 Main menu button. The mode line is
    read live from config.yaml so it never claims paper when live."""
    return (
        "👋 Memecoin Desk bot\n\n"
        f"Mode: {desk.execution_mode_label()}\n\n"
        "Tap a button below — no commands needed.\n\n"
        "• Status — positions, P&L, today's scan\n"
        "• Run desk — run today's scan now (max 1 per 30 min)\n"
        "• Decisions — recent agent decisions\n"
        "• Watchlist — smart wallets + Analyst picks\n"
        "• Check a token — safety check any Solana mint\n"
        "• Wallet — balance, funding address, your wallet key\n"
        "• Help — simple guide + command list\n\n"
        "Commands work too: /status /run /watchlist /decisions /help"
    )


HELP_TEXT = (
    "📖 Simple guide\n\n"
    "1) Copy your wallet address: tap 👛 Wallet, then tap the "
    "address to copy it.\n"
    "2) Send SOL to it: from Phantom or an exchange, send SOL on "
    "Solana mainnet to that address. Plain transfer, no swap. "
    "Start small — only what you can afford to lose.\n"
    "3) Auto-buy: tap ▶️ Run desk. The desk scans new tokens, the "
    "Rug Checker kills the unsafe ones, and the Sniper buys only "
    "clean tokens that smart wallets are already holding. It sells "
    "half at 3x and cuts at -50%. While the mode says PAPER, no "
    "real money moves; live trading is armed in the main chat.\n"
    "4) Stop: don't tap Run desk, and tell Muse in the main chat "
    "to switch execution off. Nothing trades between runs.\n"
    "5) Withdraw: tap 👛 Wallet → 🔑 My wallet key → Yes, show my "
    "key. Copy the key, open Phantom → Add wallet → Import Private "
    "Key, paste it. Your funds are now in Phantom — send them "
    "anywhere. Never share that key with anyone.\n\n"
    "Commands (buttons do the same):\n"
    "/status — open positions, P&L, today's scan\n"
    "/run — trigger a full run now (max 1 per 30 min)\n"
    "/watchlist — smart wallets + Analyst picks\n"
    "/decisions — last 10 agent decisions\n"
    "/help — this guide\n"
    "/inkkey — backup your Ink wallet key (confirm first, "
    "auto-deletes in 60 seconds)\n\n"
    "Check a token: tap 🔍 Check a token, then paste a Solana mint "
    "address. I run the desk's Rug Checker on it live and reply with "
    "the verdict — nothing is bought or sold.\n\n"
    "This bot cannot enable live trading, arm the desk, or move "
    "funds. Arming stays in the main chat."
)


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
            text=await _desk_text(desk.summarise_run,
                                  "✅ Desk run finished. See /status.",
                                  "summarise run", DESK_TIMEOUT_SECS,
                                  handoffs),
            parse_mode="Markdown",
        )


# ----------------------------------------------------------------- handlers
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "start")
        return
    _log_command(update, "start")
    # main_menu_text reads config.yaml (sync file I/O) — off-loop.
    text = await _desk_text(
        main_menu_text,
        "👋 Memecoin Desk bot\n\nTap a button below — no commands needed.",
        "main menu")
    await update.message.reply_text(text, reply_markup=MAIN_MENU_MARKUP)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "help")
        return
    _log_command(update, "help")
    await update.message.reply_text(HELP_TEXT)


async def cmd_inkkey(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "inkkey")
        return
    _log_command(update, "inkkey")
    await update.message.reply_text(
        "🔑 Your Ink wallet private key\n\n"
        "⚠️ Anyone with this key controls the funds in the Ink "
        "wallet. Never share it, never paste it into a website, "
        "and delete the message after copying.\n\n"
        "It will appear in a code block — tap it to copy. The "
        f"message deletes itself after {KEY_AUTO_DELETE_SECS} "
        "seconds.\n\n"
        "Show it now?",
        reply_markup=INK_KEY_CONFIRM_MARKUP)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "status")
        return
    _log_command(update, "status")
    await _ack_then_edit(
        update, "⏳ Checking desk status…",
        _desk_text(desk.format_status,
                   "Couldn't read desk state right now. Try again later.",
                   "status"),
        parse_mode="Markdown")


async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "watchlist")
        return
    _log_command(update, "watchlist")
    await _ack_then_edit(
        update, "⏳ Loading watchlist…",
        _desk_text(_format_watchlist_combined,
                   "Couldn't read the watchlist right now. Try again later.",
                   "watchlist"))


async def cmd_decisions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        _log_unregistered(update, "decisions")
        return
    _log_command(update, "decisions")
    await _ack_then_edit(
        update, "⏳ Loading decisions…",
        _desk_text(desk.format_decisions,
                   "Couldn't read decisions right now. Try again later.",
                   "decisions"))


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


async def cmd_nft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """NFT Auto-Minter via Telegram: /nft scan|status (dry-run only)."""
    if not is_allowed(update):
        _log_unregistered(update, "nft")
        return
    _log_command(update, "nft")
    arg = (context.args[0].lower() if context.args else "status")
    await update.message.reply_text("⏳ NFT Auto-Minter working…")
    import subprocess
    base = [sys.executable, "-m", "nft_auto_minter.cli"]
    cwd = str(Path.home() / "workspace/nft-auto-minter")
    if arg == "scan":
        cmd = base + ["scan", "--chains", "xlayer,ink"]
    elif arg == "wallets":
        cmd = base + ["wallets", "1"]
    else:
        await update.message.reply_text(
            "⛏️ NFT Auto-Minter\n/nft scan — find mints now (dry-run)\n"
            "/nft wallets — your mint wallets\n"
            "Dashboard/domain later; keys stay on server, never in Telegram.")
        return
    try:
        r = await asyncio.to_thread(subprocess.run, cmd, cwd=cwd,
                                    capture_output=True, text=True, timeout=120)
        out = (r.stdout or r.stderr or "No output").strip()[-3500:]
    except Exception as e:
        out = f"Failed: {e}"
    await update.message.reply_text(out)


async def _auto_delete(context: ContextTypes.DEFAULT_TYPE,
                       chat_id: int, message_id: int) -> None:
    """Delete the key message after KEY_AUTO_DELETE_SECS. Best-effort:
    if Telegram refuses (already deleted by Braham, etc.) stay quiet."""
    await asyncio.sleep(KEY_AUTO_DELETE_SECS)
    try:
        await context.bot.delete_message(chat_id=chat_id,
                                         message_id=message_id)
    except Exception as exc:  # never raise from a background task
        logger.warning("key message auto-delete failed: %s",
                       type(exc).__name__)


# ---------------------------------------------------------- menu callbacks
async def on_menu_callback(update: Update,
                           context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every menu button tap. Same actions as the /commands, done by
    editing the menu message in place (plus a 🏠 Main menu button to
    get back). Non-whitelisted chats are ignored silently, like
    everywhere else. The query is always answered so the spinner
    clears."""
    query = update.callback_query
    if query is None:
        return
    if not is_allowed(update):
        _log_unregistered(update, "menu")
        return
    data = query.data or ""
    logger.info("menu callback %s from chat %s", data,
                update.effective_chat.id if update.effective_chat else "?")
    # Immediate ack: the toast fires before any desk work, so a tap
    # is never met with silence while a slow lookup runs.
    ack = ("⏳ Working…" if data in ("menu:status", "menu:decisions",
                                     "menu:watchlist", "menu:wallet",
                                     "menu:run") else None)
    try:
        await query.answer(text=ack)
    except NetworkError as err:
        logger.warning("callback ack failed (%s)", type(err).__name__)
    user_data = getattr(context, "user_data", None)
    if user_data is None:
        user_data = {}

    if data == "menu:menu":
        user_data.pop("awaiting_mint", None)
        text = await _desk_text(
            main_menu_text,
            "👋 Memecoin Desk bot\n\nTap a button below.",
            "main menu")
        await _safe_edit(query, text, reply_markup=MAIN_MENU_MARKUP)
        return

    if data == "menu:status":
        text = await _desk_text(
            desk.format_status,
            "Couldn't read desk state right now. Try again later.",
            "status")
        await _safe_edit(query, text, parse_mode="Markdown",
                         reply_markup=BACK_MARKUP)
        return

    if data == "menu:decisions":
        text = await _desk_text(
            desk.format_decisions,
            "Couldn't read decisions right now. Try again later.",
            "decisions")
        await _safe_edit(query, text, reply_markup=BACK_MARKUP)
        return

    if data == "menu:watchlist":
        text = await _desk_text(
            _format_watchlist_combined,
            "Couldn't read the watchlist right now. Try again later.",
            "watchlist")
        await _safe_edit(query, text, reply_markup=BACK_MARKUP)
        return

    if data == "menu:help":
        await _safe_edit(query, HELP_TEXT, reply_markup=BACK_MARKUP)
        return

    if data == "menu:wallet":
        text = await _desk_text(
            desk.format_wallet,
            "Couldn't read the wallet right now. Try again later.",
            "wallet", WALLET_TIMEOUT_SECS)
        await _safe_edit(query, text, parse_mode="Markdown",
                         reply_markup=WALLET_MARKUP)
        return

    if data == "menu:key":
        # Warning + explicit confirmation before any reveal. Nothing
        # is read from the key file at this step.
        await _safe_edit(query, 
            "🔑 Your wallet private key\n\n"
            "⚠️ Anyone with this key controls the funds in this "
            "wallet. Never share it, never paste it into a website, "
            "and delete the message after copying.\n\n"
            "It will appear in a code block — tap it to copy. The "
            f"message deletes itself after {KEY_AUTO_DELETE_SECS} "
            "seconds.\n\n"
            "Show it now?",
            reply_markup=KEY_CONFIRM_MARKUP)
        return

    if data == "menu:key_confirm":
        # Whitelisted chat only (checked above). Read the key at
        # reveal time only; never log it or the message text.
        try:
            key = await _call_sync(desk.read_wallet_key_base58,
                                   DESK_TIMEOUT_SECS)
        except Exception as exc:
            logger.warning("wallet key reveal failed: %s",
                           type(exc).__name__)
            await _safe_edit(query, 
                "Couldn't read the wallet key right now. Nothing was "
                "shown. Try again later, or ask in the main chat.",
                reply_markup=WALLET_MARKUP)
            return
        chat_id = update.effective_chat.id
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=("🔑 Your private key — tap the block to copy:\n"
                  f"```\n{key}\n```\n"
                  "⚠️ Anyone with this key controls the funds. Never "
                  "share it. Import it into Phantom (Add wallet → "
                  "Import Private Key) to withdraw. This message "
                  f"deletes itself in {KEY_AUTO_DELETE_SECS} seconds "
                  "— delete it yourself sooner once copied."),
            parse_mode="Markdown")
        del key  # drop our reference as soon as it is sent
        logger.info("wallet key revealed to whitelisted chat %s", chat_id)
        await _safe_edit(query, 
            "🔑 Key sent below. Copy it now — it deletes itself in "
            f"{KEY_AUTO_DELETE_SECS} seconds.",
            reply_markup=WALLET_MARKUP)
        asyncio.create_task(
            _auto_delete(context, chat_id, sent.message_id))
        return

    if data == "menu:inkkey":
        await _safe_edit(query, 
            "🔑 Your Ink wallet private key\n\n"
            "⚠️ Anyone with this key controls the funds in the Ink "
            "wallet. Never share it, never paste it into a website, "
            "and delete the message after copying.\n\n"
            "It will appear in a code block — tap it to copy. The "
            f"message deletes itself after {KEY_AUTO_DELETE_SECS} "
            "seconds.\n\n"
            "Show it now?",
            reply_markup=INK_KEY_CONFIRM_MARKUP)
        return

    if data == "menu:inkkey_confirm":
        try:
            key = await _call_sync(desk.read_ink_key_hex,
                                   DESK_TIMEOUT_SECS)
        except Exception as exc:
            logger.warning("ink key reveal failed: %s", type(exc).__name__)
            await _safe_edit(query, 
                "Couldn't read the Ink wallet key right now. Nothing "
                "was shown. Try again later, or ask in the main chat.",
                reply_markup=WALLET_MARKUP)
            return
        chat_id = update.effective_chat.id
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=("🔑 Your Ink private key — tap the block to copy:\n"
                  f"```\n{key}\n```\n"
                  "⚠️ Anyone with this key controls the Ink funds. "
                  "Never share it. Store it offline. This message "
                  f"deletes itself in {KEY_AUTO_DELETE_SECS} seconds "
                  "— delete it yourself sooner once copied."),
            parse_mode="Markdown")
        del key
        logger.info("ink key revealed to whitelisted chat %s", chat_id)
        await _safe_edit(query, 
            "🔑 Ink key sent below. Copy it now — it deletes itself "
            f"in {KEY_AUTO_DELETE_SECS} seconds.",
            reply_markup=WALLET_MARKUP)
        asyncio.create_task(
            _auto_delete(context, chat_id, sent.message_id))
        return

    if data == "menu:check":
        user_data["awaiting_mint"] = True
        await _safe_edit(query, 
            "🔍 Check a token\n\n"
            "Paste a Solana mint address (32–44 base58 characters).\n\n"
            "I'll run the desk's Rug Checker on it live and reply with "
            "the verdict — CLEAN or DEAD, risk score, LP lock, top "
            "holder, liquidity, mint/freeze authority. Nothing is "
            "bought or sold.\n\n"
            "Send \"cancel\" to go back.",
            reply_markup=BACK_MARKUP)
        return

    if data == "menu:run":
        if _RUN_LOCK.locked():
            await _safe_edit(query, 
                "A run is already in progress — I'll report when it "
                "finishes.", reply_markup=BACK_MARKUP)
            return
        allowed, wait = check_run_allowed()
        if not allowed:
            await _safe_edit(query, 
                f"⏳ Only one run per 30 min — next run available in "
                f"{wait // 60} min {wait % 60}s.",
                reply_markup=BACK_MARKUP)
            return
        await _safe_edit(query, 
            "🔍 Running today's scan… about 2 minutes. "
            "I'll report back when it's done.",
            reply_markup=BACK_MARKUP)
        asyncio.create_task(_do_run(update.effective_chat.id, context))
        return

    await _safe_edit(query, 
        "Unknown button — tap 🏠 Main menu to start over.",
        reply_markup=BACK_MARKUP)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Non-command text, allowed chat only. Guards: never accept a token
    or key pasted in chat, and refuse anything asking for real trading."""
    if not is_allowed(update):
        return
    user_data = getattr(context, "user_data", None) or {}
    if user_data.get("awaiting_mint"):
        # Check-a-token flow: the next message must be a mint address.
        text = (update.message.text or "").strip()
        if text.lower() == "cancel":
            user_data.pop("awaiting_mint", None)
            menu = await _desk_text(main_menu_text,
                                    "👋 Memecoin Desk bot", "main menu")
            await update.message.reply_text(
                menu, reply_markup=MAIN_MENU_MARKUP)
            return
        if not desk.validate_mint_address(text):
            # Never echo the input back — it may be a mistyped secret.
            await update.message.reply_text(
                "That doesn't look like a Solana mint address — 32–44 "
                "base58 characters, no spaces. Paste the mint address "
                "again, or send \"cancel\" to go back.")
            return
        user_data.pop("awaiting_mint", None)
        await update.message.reply_text(
            "🔍 Checking that token with the Rug Checker… "
            "(nothing is bought or sold.)")
        try:
            result = await _call_sync(desk.check_token,
                                      CHECK_TIMEOUT_SECS, text)
        except Exception as exc:
            logger.warning("token check failed (%s)", type(exc).__name__)
            result = ("Couldn't check that token right now — the check "
                      "failed. Try again later.")
        await update.message.reply_text(result, reply_markup=BACK_MARKUP)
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
            "Never paste a private key or seed phrase in chat — I "
            "won't accept one. To see your own wallet key, tap "
            "👛 Wallet → 🔑 My wallet key. Trading follows the mode "
            "in 👛 Wallet (paper trading only until armed in the "
            "main chat); this bot can't move funds.")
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
    # NOTE ordering: in PTB, BadRequest is a SUBCLASS of NetworkError,
    # so it must be checked first — otherwise a harmless
    # "Message is not modified" is mislogged as a dropped long-poll
    # (exactly what bot.log showed on 2026-12-31).
    try:
        err = context.error
        if _is_message_not_modified(err):
            logger.info("ignored Message-not-modified (same button "
                        "tapped twice); polling continues")
            return
        if isinstance(err, BadRequest):
            logger.warning("Telegram rejected a request (BadRequest); "
                           "polling continues")
            return
        if isinstance(err, InvalidToken):
            logger.error("Telegram rejected the credential; the main "
                         "loop will re-fetch and rebuild")
            return
        if isinstance(err, (NetworkError, TimedOut)):
            logger.warning("long-poll dropped (%s); retrying",
                           type(err).__name__)
            return
        logger.error("bot error: %s", type(err).__name__,
                     exc_info=(type(err), err, err.__traceback__))
    except Exception:  # the error handler itself must never raise
        logger.warning("error handler failed; polling continues")


# ---------------------------------------------------------------------- main
def _build_app(surrogate: str) -> Application:
    """Build the PTB application with the surrogate as the token and
    generous timeouts (see REQUEST_TIMEOUTS). The surrogate is passed
    RAW: PTB puts it in the request URL path, where Sentinel swaps it
    for the real token on egress."""
    # Separate request objects/pools: previously ONE HTTPXRequest
    # (pool size 1) served both the getUpdates long-poll and every
    # reply, so a poll in flight starved handler replies until
    # pool_timeout. Polling gets its own small pool; replies get 8.
    request = HTTPXRequest(connection_pool_size=8, **REQUEST_TIMEOUTS)
    updates_request = HTTPXRequest(connection_pool_size=2,
                                   **REQUEST_TIMEOUTS)
    app = (Application.builder().token(surrogate).request(request)
           .get_updates_request(updates_request)
           .concurrent_updates(8).build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("watchlist", cmd_watchlist))
    app.add_handler(CommandHandler("decisions", cmd_decisions))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("inkkey", cmd_inkkey))
    app.add_handler(CommandHandler("nft", cmd_nft))
    app.add_handler(CallbackQueryHandler(on_menu_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    # Polling drops are retried by PTB's loop already; this handler
    # only makes them log as one warning line instead of a crash-like
    # ERROR traceback. It never raises.
    app.add_error_handler(_on_polling_error)
    return app


def _restart_backoff(failures: int) -> float:
    """2s, 4s, 8s … capped at 60s between polling restarts."""
    return float(min(60, 2 ** max(1, min(failures, 6))))


def _install_stop_handlers() -> None:
    """SIGINT/SIGTERM = operator stop: flag it, then raise so PTB
    shuts down gracefully and main() exits instead of restarting.
    (PTB is told stop_signals=None so it does not overwrite these.)"""
    def _handler(signum, frame):  # noqa: ANN001 - signal signature
        global _STOP_REQUESTED
        _STOP_REQUESTED = True
        raise KeyboardInterrupt
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass  # not main thread (tests) — nothing to install


def main(_fetch=None, _build=None, _sleep=None,
         _max_cycles: int | None = None) -> int:
    """Poll forever and SELF-HEAL: if run_polling returns or raises
    anything other than an operator stop, log it and rebuild with
    backoff instead of exiting. Previously a dropped long-poll left
    the process dead until the 5-min watchdog cron noticed — Braham
    saw silence and had to come back to the main chat. The watchdog
    + supervisor remain as outer safety nets for hard crashes.
    Underscore args are test seams only."""
    global _RUN_LOCK, _STOP_REQUESTED
    fetch = _fetch or _fetch_surrogate
    build = _build or _build_app
    sleep = _sleep or time.sleep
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
    _install_stop_handlers()
    if allowed_chat_id():
        logger.info("Whitelisted chat: %s", allowed_chat_id())
    else:
        logger.warning(
            "No whitelisted chat configured — the bot will reply to "
            "nobody until TELEGRAM_ALLOWED_CHAT_ID is set or the chat id "
            "is written to telegram_bot/allowed_chat_id. Send /start to "
            "the bot and read its chat id from this log.")
    failures = 0
    cycles = 0
    while not _STOP_REQUESTED:
        if _max_cycles is not None and cycles >= _max_cycles:
            return 0
        cycles += 1
        surrogate = fetch()
        if surrogate is None:
            failures += 1
            delay = 60 if failures < 5 else 600
            logger.error(
                "No Telegram credential available from the Secure Vault "
                "(custom.telegram). Retrying in %ss.", delay)
            sleep(delay)
            continue
        started = time.monotonic()
        try:
            # run_polling closes its event loop on exit; a fresh loop
            # (and a fresh run lock) is required before rebuilding.
            try:
                asyncio.set_event_loop(asyncio.new_event_loop())
            except RuntimeError:
                pass
            _RUN_LOCK = asyncio.Lock()
            app = build(surrogate)
            logger.info("Bot starting (polling).")
            # Drop stale updates: a /run queued while the bot was down
            # must not fire on restart. Explicit allowed_updates:
            # Telegram remembers the last getUpdates filter
            # server-side, so a prior message-only poll would
            # silently drop callback_query (button taps).
            app.run_polling(drop_pending_updates=True,
                            allowed_updates=Update.ALL_TYPES,
                            timeout=POLL_TIMEOUT_SECS,
                            poll_interval=0.5,
                            bootstrap_retries=BOOTSTRAP_RETRIES,
                            stop_signals=None)
            if _STOP_REQUESTED:
                logger.info("Bot stopped by signal; exiting.")
                return 0
            failures = failures + 1 if time.monotonic() - started < 300 else 1
            delay = _restart_backoff(failures)
            logger.warning(
                "Polling returned unexpectedly; restarting in %ss "
                "(self-heal, no watchdog wait).", delay)
            sleep(delay)
        except InvalidToken:
            failures += 1
            delay = _restart_backoff(failures)
            logger.warning(
                "Telegram rejected the credential (stale surrogate?) — "
                "re-fetching a fresh one in %ss and rebuilding.", delay)
            sleep(delay)
        except (KeyboardInterrupt, SystemExit):
            if _STOP_REQUESTED:
                logger.info("Bot stopped by signal; exiting.")
                return 0
            failures += 1
            delay = _restart_backoff(failures)
            logger.warning("Polling interrupted; restarting in %ss.",
                           delay)
            sleep(delay)
        except Exception as exc:  # noqa: BLE001 - self-heal, never exit
            failures = failures + 1 if time.monotonic() - started < 300 else 1
            delay = _restart_backoff(failures)
            logger.error(
                "Polling crashed (%s); restarting in %ss "
                "(self-heal, no watchdog wait).",
                type(exc).__name__, delay)
            sleep(delay)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
