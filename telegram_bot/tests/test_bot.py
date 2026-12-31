"""Unit tests for the Memecoin Desk Telegram bot.

No network, no token, no live Telegram connection. Handlers are tested
with mocked Update/Context objects, and /status is tested against a
COPY of the real desk DB (so the demo NeonCat position + $550 mock P&L
must show up, labelled DEMO).

Run from the desk root:
  .venv/bin/python -m unittest discover -s telegram_bot/tests -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import BadRequest, InvalidToken, NetworkError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import alerts  # noqa: E402
import bot  # noqa: E402
import desk  # noqa: E402

# Keep tests hermetic: never read a real allowed_chat_id file.
bot.ALLOWED_CHAT_FILE = Path(tempfile.gettempdir()) / "no-such-allowed-chat-id"
alerts.ALLOWED_CHAT_FILE = Path(tempfile.gettempdir()) / "no-such-allowed-chat-id"

DESK_DIR = Path(__file__).resolve().parent.parent.parent
REAL_DB = DESK_DIR / "state" / "desk.db"
REAL_LOGS = DESK_DIR / "state" / "logs"

ALLOWED_CHAT = 123456789
OTHER_CHAT = 999999999
FAKE_TOKEN = "123456789:" + "A" * 35


def make_update(chat_id: int, text: str = "/start"):
    """A fake Update with an AsyncMock reply_text."""
    sent = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(
        text=text,
        reply_text=AsyncMock(return_value=sent),
    )
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
    )


def make_callback_update(chat_id: int, data: str):
    """A fake Update carrying an inline-button tap (callback query)."""
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="menu"),
    )
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        callback_query=query,
        message=None,
    )


def make_context(user_data=None):
    return SimpleNamespace(
        bot=SimpleNamespace(send_message=AsyncMock()),
        user_data={} if user_data is None else user_data,
    )


class AccessControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)

    async def test_start_allowed_chat_gets_reply(self):
        update = make_update(ALLOWED_CHAT, "/start")
        await bot.cmd_start(update, make_context())
        update.message.reply_text.assert_awaited_once()
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("Memecoin Desk", text)
        self.assertIn("Mode:", text)
        markup = update.message.reply_text.call_args[1]["reply_markup"]
        data = [b.callback_data for row in markup.inline_keyboard
                for b in row]
        self.assertEqual(data, ["menu:status", "menu:run", "menu:decisions",
                                "menu:watchlist", "menu:check", "menu:wallet",
                                "menu:help"])

    async def test_start_other_chat_ignored_silently(self):
        update = make_update(OTHER_CHAT, "/start")
        await bot.cmd_start(update, make_context())
        update.message.reply_text.assert_not_called()

    async def test_help_other_chat_ignored(self):
        update = make_update(OTHER_CHAT, "/help")
        await bot.cmd_help(update, make_context())
        update.message.reply_text.assert_not_called()

    async def test_status_other_chat_ignored(self):
        update = make_update(OTHER_CHAT, "/status")
        await bot.cmd_status(update, make_context())
        update.message.reply_text.assert_not_called()

    async def test_no_whitelist_configured_replies_to_nobody(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TELEGRAM_ALLOWED_CHAT_ID", None)
            update = make_update(ALLOWED_CHAT, "/start")
            await bot.cmd_start(update, make_context())
            update.message.reply_text.assert_not_called()


class StatusTests(unittest.TestCase):
    """Against a COPY of the real desk.db — the demo position must show."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_copy = Path(self.tmp) / "desk.db"
        shutil.copy(REAL_DB, self.db_copy)
        self._seed_demo_rows()
        self._orig_db = desk.DB_PATH
        desk.DB_PATH = self.db_copy
        self.addCleanup(setattr, desk, "DB_PATH", self._orig_db)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _seed_demo_rows(self):
        """Re-create the --demo-day rows the live DB no longer has
        (demo state was cleared 2026-12-03, which left these tests
        asserting on rows that no longer exist): a NeonCat position,
        the trades behind its $550 mock P&L, and a RugPull Inu kill.
        The $550 comes from desk.realised_pnl's own math: TAKE_50 of
        $800 @ $0.00384 against a $0.0012 entry = 800 - 250 = $550."""
        import sqlite3
        import uuid
        conn = sqlite3.connect(str(self.db_copy))
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT OR REPLACE INTO positions (token, symbol, address,"
            " entry_price, size_usd, remaining_usd, quantity,"
            " remaining_qty, opened_at, peak_price, status)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("NeonCat", "NEON", "NEON" + "1" * 40, 0.0012, 500.0, 250.0,
             500.0 / 0.0012, 250.0 / 0.0012, "2026-11-30T06:00:00+00:00",
             0.00384, "OPEN"))
        conn.execute(
            "INSERT INTO trades (id, ts, token, side, size_usd, price,"
            " tx, reason) VALUES (?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), "2026-11-30T07:00:00+00:00", "NeonCat",
             "BUY", 500.0, 0.0012, "PAPER-demo-buy", "demo"))
        conn.execute(
            "INSERT INTO trades (id, ts, token, side, size_usd, price,"
            " tx, reason) VALUES (?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), "2026-11-30T08:00:00+00:00", "NeonCat",
             "TAKE_50", 800.0, 0.00384, "PAPER-demo-take50",
             "3.2x; took 50% off"))
        conn.execute(
            "INSERT INTO decisions (ts, agent, token, decision, reasoning)"
            " VALUES (?,?,?,?,?)",
            (now, "rug_checker", "RugPull Inu", "DEAD",
             "mint authority NOT renounced"))
        conn.commit()
        conn.close()

    def test_status_shows_demo_position_labelled(self):
        text = desk.format_status()
        self.assertIn("NeonCat", text)
        self.assertIn("NEON", text)
        self.assertIn("$550.", text)  # mock demo P&L (live DB may add real cents)
        self.assertIn("[DEMO]", text)
        self.assertIn("DEMO DATA", text)
        self.assertIn("not real paper trades", text)

    def test_status_entry_and_peak(self):
        text = desk.format_status()
        self.assertIn("$0.001200", text)  # entry, not rounded to $0.00
        self.assertIn("$0.003840", text)  # peak
        self.assertIn("3.20x", text)  # peak 0.00384 / entry 0.0012

    def test_status_missing_db_is_graceful(self):
        desk.DB_PATH = Path(self.tmp) / "nope.db"
        text = desk.format_status()
        self.assertIn("Open positions (0)", text)
        self.assertIn("$0.00", text)

    def test_recent_decisions_include_rug_kill(self):
        text = desk.format_decisions(limit=10)
        self.assertIn("RugPull Inu", text)
        self.assertIn("DEAD", text)

    def test_watchlist_from_real_summary(self):
        logs_copy = Path(self.tmp) / "logs"
        logs_copy.mkdir()
        shutil.copy(REAL_LOGS / "2026-11-30-summary.json", logs_copy)
        text = desk.format_watchlist(logs_dir=logs_copy)
        self.assertIn("SlowMoon", text)

    def test_watchlist_no_summary(self):
        text = desk.format_watchlist(logs_dir=Path(self.tmp))
        self.assertIn("No Analyst report yet", text)


class TextGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)

    async def test_pasted_token_refused_and_not_echoed(self):
        update = make_update(ALLOWED_CHAT, f"my token is {FAKE_TOKEN} please use it")
        await bot.on_text(update, make_context())
        update.message.reply_text.assert_awaited_once()
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("secure flow", text)
        self.assertNotIn(FAKE_TOKEN, text)
        self.assertNotIn("A" * 35, text)

    async def test_real_trade_request_refused(self):
        update = make_update(ALLOWED_CHAT, "buy this for real with real money now")
        await bot.on_text(update, make_context())
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("paper trading only", text)

    async def test_private_key_request_refused(self):
        update = make_update(ALLOWED_CHAT, "here is my private key, trade with it")
        await bot.on_text(update, make_context())
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("paper trading only", text)

    async def test_plain_text_points_to_help(self):
        update = make_update(ALLOWED_CHAT, "hello there")
        await bot.on_text(update, make_context())
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("/help", text)

    async def test_text_from_other_chat_ignored(self):
        update = make_update(OTHER_CHAT, f"token {FAKE_TOKEN}")
        await bot.on_text(update, make_context())
        update.message.reply_text.assert_not_called()


class RunGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._orig_state = bot.RUN_STATE_FILE
        bot.RUN_STATE_FILE = Path(tempfile.mkdtemp()) / ".last_run"
        self.addCleanup(shutil.rmtree, str(bot.RUN_STATE_FILE.parent), True)
        self.addCleanup(setattr, bot, "RUN_STATE_FILE", self._orig_state)

    def test_run_allowed_when_never_run(self):
        allowed, wait = bot.check_run_allowed()
        self.assertTrue(allowed)
        self.assertEqual(wait, 0)

    def test_run_blocked_within_cooldown(self):
        bot.mark_run_started()
        allowed, wait = bot.check_run_allowed()
        self.assertFalse(allowed)
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, 30 * 60)

    def test_run_allowed_after_cooldown(self):
        old = datetime.now(timezone.utc) - timedelta(minutes=40)
        bot.mark_run_started(old)
        allowed, wait = bot.check_run_allowed()
        self.assertTrue(allowed)
        self.assertEqual(wait, 0)

    async def test_run_refused_while_one_is_running(self):
        await bot._RUN_LOCK.acquire()
        try:
            update = make_update(ALLOWED_CHAT, "/run")
            await bot.cmd_run(update, make_context())
            text = update.message.reply_text.call_args[0][0]
            self.assertIn("already in progress", text)
        finally:
            bot._RUN_LOCK.release()

    async def test_run_refused_within_cooldown(self):
        bot.mark_run_started()
        update = make_update(ALLOWED_CHAT, "/run")
        await bot.cmd_run(update, make_context())
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("30 min", text)


class SummariseRunTests(unittest.TestCase):
    def test_summarise_run_covers_buy_kill_and_profit(self):
        handoffs = {
            "scout": {"launches": [{"token": "A"}, {"token": "B"}]},
            "rug_checker": {
                "A": {"status": "CLEAN", "risk_score": 10},
                "B": {"status": "DEAD", "risk_score": 95, "reasons": ["mint not renounced"]},
            },
            "sniper": {
                "A": {"action": "BUY", "size_usd": 500, "price": 0.001,
                      "tx": "PAPER-abc", "reason": ""},
            },
            "risk_manager": {"positions": [
                {"token": "A", "entry": 0.001, "current": 0.003,
                 "pnl_pct": 200.0, "action": "TAKE_50", "reason": "3.0x; took 50% off"},
            ]},
            "analyst": {"summary": "2026-11-30: 1 paper buys, 1 winning exits."},
        }
        text = desk.summarise_run(handoffs)
        self.assertIn("PAPER-BOUGHT A", text)
        self.assertIn("killed 1: B", text)
        self.assertIn("TAKE_50 A", text)
        self.assertIn("1 paper buys", text)
        self.assertIn("no real money moved", text)

    def test_summarise_run_quiet_day(self):
        text = desk.summarise_run({"scout": {"launches": []}, "rug_checker": {},
                                   "sniper": {}, "risk_manager": {"positions": []},
                                   "analyst": {}})
        self.assertIn("nothing to do today", text)


class AlertsTests(unittest.TestCase):
    def test_send_alert_success(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        with patch.object(alerts.httpx, "post", return_value=resp) as post:
            ok = alerts.send_alert("Sniper PAPER-BOUGHT X", token="TOK", chat_id="123")
        self.assertTrue(ok)
        url = post.call_args[0][0]
        self.assertTrue(url.startswith("https://api.telegram.org/bot"))
        payload = post.call_args[1]["json"]
        self.assertEqual(payload["chat_id"], "123")
        self.assertEqual(payload["text"], "Sniper PAPER-BOUGHT X")
        self.assertNotIn("TOK", str(payload))  # token only in URL, never payload

    def test_send_alert_missing_env_returns_false(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(alerts.send_alert("hello"))

    def test_send_alert_http_failure(self):
        resp = MagicMock()
        resp.status_code = 403
        with patch.object(alerts.httpx, "post", return_value=resp):
            self.assertFalse(alerts.send_alert("hi", token="TOK", chat_id="123"))

    def test_main_no_message_returns_2(self):
        self.assertEqual(alerts.main([]), 2)

    def test_main_missing_env_returns_2(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(alerts.main(["hello"]), 2)


class SurrogateAuthTests(unittest.TestCase):
    def test_sanitize_no_proxy_strips_bracketed_entries(self):
        with patch.dict(os.environ, {
                "no_proxy": "localhost,127.0.0.1,::1,[::1],198.19.0.1",
                "NO_PROXY": "localhost,[fd8b:4f84:7d32:99::1]"}):
            bot._sanitize_no_proxy()
            self.assertEqual(os.environ["no_proxy"],
                             "localhost,127.0.0.1,198.19.0.1")
            self.assertEqual(os.environ["NO_PROXY"], "localhost")
            self.assertNotIn("[", os.environ["no_proxy"])
            self.assertNotIn("[", os.environ["NO_PROXY"])

    def test_allowed_chat_id_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "allowed_chat_id"
            f.write_text("  555666777\n", encoding="utf-8")
            with patch.object(bot, "ALLOWED_CHAT_FILE", f):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("TELEGRAM_ALLOWED_CHAT_ID", None)
                    self.assertEqual(bot.allowed_chat_id(), "555666777")

    def test_build_app_uses_surrogate_as_token(self):
        app = bot._build_app("hsurr:test123")
        self.assertEqual(app.bot.token, "hsurr:test123")
        handlers = app.handlers.get(0, [])
        # 6 commands + callback-query handler + text handler
        self.assertEqual(len(handlers), 9)
        from telegram.ext import CallbackQueryHandler
        self.assertTrue(any(isinstance(h, CallbackQueryHandler)
                            for h in handlers))

    def test_fetch_surrogate_returns_none_when_authd_fails(self):
        class FakeCredError(RuntimeError):
            pass

        fake = SimpleNamespace(
            DynamicCredentialError=FakeCredError,
            dynamic_credential_entry=MagicMock(
                side_effect=OSError("no authd socket")),
        )
        with patch.dict(sys.modules, {"dynamic_credentials": fake}):
            self.assertIsNone(bot._fetch_surrogate())

    def test_pasted_surrogate_refused(self):
        with patch.dict(os.environ,
                        {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)}):
            update = make_update(ALLOWED_CHAT, "use hsurr:abcdef123456")
            import asyncio
            asyncio.run(bot.on_text(update, make_context()))
            text = update.message.reply_text.call_args[0][0]
            self.assertIn("secure flow", text)
            self.assertNotIn("hsurr:", text)


class AlertsSurrogateTests(unittest.TestCase):
    def test_send_alert_uses_surrogate_from_authd(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        with patch.object(alerts, "_fetch_surrogate",
                          return_value="hsurr:abc"), \
             patch.object(alerts.httpx, "post", return_value=resp) as post:
            self.assertTrue(alerts.send_alert("hi", chat_id="123"))
        url = post.call_args[0][0]
        self.assertIn("bothsurr:abc/sendMessage", url)

    def test_send_alert_retries_once_with_fresh_surrogate(self):
        bad = MagicMock()
        bad.status_code = 500
        good = MagicMock()
        good.status_code = 200
        good.json.return_value = {"ok": True}
        with patch.object(alerts, "_fetch_surrogate",
                          side_effect=["hsurr:old", "hsurr:new"]), \
             patch.object(alerts.httpx, "post",
                          side_effect=[bad, good]) as post:
            self.assertTrue(alerts.send_alert("hi", chat_id="123"))
        self.assertEqual(post.call_count, 2)
        self.assertIn("bothsurr:new/sendMessage", post.call_args[0][0])

    def test_send_alert_surrogate_unavailable_returns_false(self):
        with patch.object(alerts, "_fetch_surrogate", return_value=None), \
             patch.object(alerts.httpx, "post") as post:
            self.assertFalse(alerts.send_alert("hi", chat_id="123"))
            post.assert_not_called()


class PollingErrorHandlerTests(unittest.IsolatedAsyncioTestCase):
    """Regression test for the ~2h disconnects: a dropped long-poll
    (NetworkError) must be logged as one warning line and must never
    raise — PTB's retry loop then keeps polling. A non-network error
    must still surface as an ERROR with its traceback."""

    def _error_context(self, error):
        return SimpleNamespace(error=error)

    async def test_network_error_logged_as_warning_no_raise(self):
        ctx = self._error_context(NetworkError(
            "httpx.RemoteProtocolError: Server disconnected without "
            "sending a response."))
        with self.assertLogs("memecoin-desk-bot", level="WARNING") as logs:
            await bot._on_polling_error(None, ctx)
        self.assertTrue(any("long-poll dropped" in line for line in logs.output))
        self.assertTrue(any("retrying" in line for line in logs.output))
        self.assertFalse(any("Traceback" in line for line in logs.output))

    async def test_other_error_logged_as_error_no_raise(self):
        ctx = self._error_context(ValueError("boom"))
        with self.assertLogs("memecoin-desk-bot", level="ERROR") as logs:
            await bot._on_polling_error(None, ctx)
        self.assertTrue(any("boom" in line for line in logs.output))

    def test_build_app_registers_error_handler(self):
        app = bot._build_app("hsurr:test123")
        self.assertIn(bot._on_polling_error, app.error_handlers)


class DemoDetectionTests(unittest.TestCase):
    def test_demo_addresses(self):
        self.assertTrue(desk.is_demo_token(
            "NeonCat", "NEON1111111111111111111111111111111111111111"))
        self.assertTrue(desk.is_demo_token(
            "RugPull Inu", "RUG11111111111111111111111111111111111111111"))
        self.assertFalse(desk.is_demo_token("NeonCat", "SomeRealMintAddress123"))
        self.assertFalse(desk.is_demo_token("RealToken", "NEON1111111111111111111111111111111111111111"))


class MenuCallbackTests(unittest.IsolatedAsyncioTestCase):
    """Inline menu buttons: every tap does its service, other chats
    are ignored, unknown buttons fail gracefully."""

    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._orig_state = bot.RUN_STATE_FILE
        bot.RUN_STATE_FILE = Path(tempfile.mkdtemp()) / ".last_run"
        self.addCleanup(shutil.rmtree, str(bot.RUN_STATE_FILE.parent), True)
        self.addCleanup(setattr, bot, "RUN_STATE_FILE", self._orig_state)

    async def test_menu_status_edits_message(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:status")
        with patch.object(desk, "format_status",
                          return_value="📊 STATUS HERE"):
            await bot.on_menu_callback(update, make_context())
        query = update.callback_query
        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once()
        args, kwargs = query.edit_message_text.call_args
        self.assertEqual(args[0], "📊 STATUS HERE")
        self.assertIn("menu:menu", [b.callback_data for row in
                                    kwargs["reply_markup"].inline_keyboard
                                    for b in row])

    async def test_menu_decisions_and_help(self):
        for data, patch_target, canned, needle in [
                ("menu:decisions", "format_decisions", "📝 recent decisions",
                 "decisions"),
                ("menu:help", None, None, "Check a token")]:
            update = make_callback_update(ALLOWED_CHAT, data)
            if patch_target:
                with patch.object(desk, patch_target, return_value=canned):
                    await bot.on_menu_callback(update, make_context())
            else:
                await bot.on_menu_callback(update, make_context())
            text = update.callback_query.edit_message_text.call_args[0][0]
            self.assertIn(needle, text)

    async def test_menu_watchlist_shows_smart_wallets(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:watchlist")
        with patch.object(desk, "format_smart_wallet_watchlist",
                          return_value="SMART"), \
             patch.object(desk, "format_watchlist", return_value="ANALYST"):
            await bot.on_menu_callback(update, make_context())
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("SMART", text)
        self.assertIn("ANALYST", text)

    async def test_menu_wallet_edits_message(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:wallet")
        with patch.object(desk, "format_wallet",
                          return_value="👛 WALLET HERE"):
            await bot.on_menu_callback(update, make_context())
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertEqual("👛 WALLET HERE", text)

    async def test_menu_check_prompts_for_mint(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:check")
        ctx = make_context()
        await bot.on_menu_callback(update, ctx)
        self.assertTrue(ctx.user_data.get("awaiting_mint"))
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("mint address", text)
        self.assertIn("cancel", text)

    async def test_menu_back_to_main_menu(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:menu")
        ctx = make_context({"awaiting_mint": True})
        await bot.on_menu_callback(update, ctx)
        self.assertNotIn("awaiting_mint", ctx.user_data)
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Tap a button", text)

    async def test_menu_unknown_button(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:nope")
        await bot.on_menu_callback(update, make_context())
        update.callback_query.answer.assert_awaited_once()
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Unknown button", text)

    async def test_menu_other_chat_ignored(self):
        update = make_callback_update(OTHER_CHAT, "menu:status")
        await bot.on_menu_callback(update, make_context())
        update.callback_query.answer.assert_not_called()
        update.callback_query.edit_message_text.assert_not_called()

    async def test_menu_run_refused_within_cooldown(self):
        bot.mark_run_started()
        update = make_callback_update(ALLOWED_CHAT, "menu:run")
        await bot.on_menu_callback(update, make_context())
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("30 min", text)

    async def test_menu_run_refused_while_running(self):
        await bot._RUN_LOCK.acquire()
        try:
            update = make_callback_update(ALLOWED_CHAT, "menu:run")
            await bot.on_menu_callback(update, make_context())
            text = update.callback_query.edit_message_text.call_args[0][0]
            self.assertIn("already in progress", text)
        finally:
            bot._RUN_LOCK.release()


class TokenCheckFlowTests(unittest.IsolatedAsyncioTestCase):
    """Tap Check a token → paste a mint → verdict. Bad input is
    rejected without being echoed; nothing is ever bought."""

    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)

    async def test_valid_mint_runs_check_and_clears_state(self):
        mint = "A" * 44
        ctx = make_context({"awaiting_mint": True})
        update = make_update(ALLOWED_CHAT, mint)
        with patch.object(desk, "check_token",
                          return_value="✅ CLEAN — risk score 5/100") as chk:
            await bot.on_text(update, ctx)
        chk.assert_called_once_with(mint)
        self.assertNotIn("awaiting_mint", ctx.user_data)
        last = update.message.reply_text.call_args[0][0]
        self.assertIn("CLEAN", last)

    async def test_invalid_mint_rejected_without_echo(self):
        bad = "hello world!!! not an address"
        ctx = make_context({"awaiting_mint": True})
        update = make_update(ALLOWED_CHAT, bad)
        with patch.object(desk, "check_token") as chk:
            await bot.on_text(update, ctx)
        chk.assert_not_called()
        self.assertTrue(ctx.user_data.get("awaiting_mint"))
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("doesn't look like a Solana mint address", text)
        self.assertNotIn("hello world", text)

    async def test_cancel_clears_state_and_shows_menu(self):
        ctx = make_context({"awaiting_mint": True})
        update = make_update(ALLOWED_CHAT, "cancel")
        await bot.on_text(update, ctx)
        self.assertNotIn("awaiting_mint", ctx.user_data)
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("Tap a button", text)

    async def test_check_from_other_chat_ignored(self):
        ctx = make_context({"awaiting_mint": True})
        update = make_update(OTHER_CHAT, "A" * 44)
        with patch.object(desk, "check_token") as chk:
            await bot.on_text(update, ctx)
        chk.assert_not_called()
        update.message.reply_text.assert_not_called()


class CheckTokenTests(unittest.TestCase):
    """desk.check_token formatting, with a stubbed RugChecker (no
    network)."""

    CANNED_CONFIG = {
        "trading": {"max_top_holder_pct": 0.20, "min_liquidity_usd": 20000},
        "chains": {"solana_rpc_url": "https://example.invalid",
                   "dexscreener_api_base": "https://example.invalid"},
    }
    CLEAN_REPORT = {
        "token": "TestCoin", "address": "A" * 44, "status": "CLEAN",
        "risk_score": 5, "reasons": [],
        "details": {"mint_renounced": True, "freeze_renounced": True,
                    "lp_locked": True, "lp_locked_pct": 100.0,
                    "top_holder_pct": 0.02, "deployer_pct": 0.0,
                    "liquidity_usd": 45000.0, "rugcheck_score": 3.0,
                    "top_holder_pct_raw": 0.02},
    }
    DEAD_REPORT = {
        "token": "Ruggy", "address": "B" * 44, "status": "DEAD",
        "risk_score": 85, "reasons": ["mint authority NOT renounced",
                                     "LP is unlocked"],
        "details": {"mint_renounced": False, "freeze_renounced": True,
                    "lp_locked": False, "lp_locked_pct": 20.0,
                    "top_holder_pct": 0.35, "deployer_pct": 0.0,
                    "liquidity_usd": 5000.0, "rugcheck_score": 80.0,
                    "top_holder_pct_raw": 0.35},
    }

    class _StubChecker:
        def __init__(self, report):
            self.report = report
        def check_mint(self, address):
            return self.report

    def test_clean_verdict_text(self):
        text = desk.check_token("A" * 44, checker=self._StubChecker(self.CLEAN_REPORT),
                                config=self.CANNED_CONFIG)
        self.assertIn("CLEAN", text)
        self.assertIn("risk score 5/100", text)
        self.assertIn("LP locked: yes (100% of LP locked)", text)
        self.assertIn("Top holder: 2.0% of supply (limit 20%)", text)
        self.assertIn("Liquidity: $45,000", text)
        self.assertIn("Mint authority: renounced", text)
        self.assertIn("Freeze authority: renounced", text)
        self.assertIn("RugCheck score: 3/100", text)
        self.assertIn("nothing was bought or sold", text)

    def test_dead_verdict_text(self):
        text = desk.check_token("B" * 44, checker=self._StubChecker(self.DEAD_REPORT),
                                config=self.CANNED_CONFIG)
        self.assertIn("DEAD", text)
        self.assertIn("risk score 85/100", text)
        self.assertIn("LP locked: NO — only 20% locked", text)
        self.assertIn("Top holder: 35.0%", text)
        self.assertIn("Mint authority: NOT renounced", text)
        self.assertIn("mint authority NOT renounced", text)

    def test_unverifiable_token_fails_closed(self):
        text = desk.check_token("A" * 44, checker=self._StubChecker(None),
                                config=self.CANNED_CONFIG)
        self.assertIn("COULD NOT VERIFY", text)
        self.assertIn("fail closed", text)
        self.assertNotIn("CLEAN", text)

    def test_invalid_address_rejected(self):
        text = desk.check_token("not an address",
                                checker=self._StubChecker(self.CLEAN_REPORT),
                                config=self.CANNED_CONFIG)
        self.assertIn("doesn't look like a Solana mint address", text)

    def test_validate_mint_address(self):
        self.assertTrue(desk.validate_mint_address("A" * 44))
        self.assertTrue(desk.validate_mint_address("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB959"))
        self.assertFalse(desk.validate_mint_address("short"))
        self.assertFalse(desk.validate_mint_address("A" * 45))
        self.assertFalse(desk.validate_mint_address("0" * 44))  # 0 not base58
        self.assertFalse(desk.validate_mint_address("O" * 44))  # O not base58
        self.assertFalse(desk.validate_mint_address("A" * 22 + " " + "A" * 21))  # inner space
        self.assertFalse(desk.validate_mint_address(""))


class DeskWalletTests(unittest.TestCase):
    """Wallet view + execution-mode label + smart-wallet watchlist."""

    class _StubRPC:
        def __init__(self, ok, lamports):
            self._ok, self._lamports = ok, lamports
        def get_balance(self, pubkey):
            return self._ok, self._lamports

    PAPER_CONFIG = {"execution": {"enabled": False, "dry_run": True},
                    "chains": {"solana_rpc_url": "https://example.invalid"},
                    "smart_wallets": {"watchlist": []}}

    def test_execution_mode_label(self):
        self.assertTrue(desk.execution_mode_label({}).startswith("PAPER"))
        self.assertTrue(desk.execution_mode_label(self.PAPER_CONFIG).startswith("PAPER"))
        self.assertTrue(desk.execution_mode_label(
            {"execution": {"enabled": True, "dry_run": True}}).startswith("DRY-RUN"))
        self.assertTrue(desk.execution_mode_label(
            {"execution": {"enabled": True, "dry_run": False}}).startswith("LIVE"))

    def test_format_wallet_shows_address_balance_mode(self):
        text = desk.format_wallet(config=self.PAPER_CONFIG,
                                  rpc=self._StubRPC(True, 2_500_000_000))
        self.assertIn(desk.HOT_WALLET_ADDRESS, text)
        self.assertIn("2.5000 SOL", text)
        self.assertIn("PAPER", text)
        self.assertIn("plain transfer", text)
        self.assertIn("cannot enable live trading", text)

    def test_format_wallet_rpc_failure_is_plain(self):
        text = desk.format_wallet(config=self.PAPER_CONFIG,
                                  rpc=self._StubRPC(False, None))
        self.assertIn("unknown right now", text)
        self.assertIn(desk.HOT_WALLET_ADDRESS, text)

    def test_smart_wallet_watchlist_empty(self):
        text = desk.format_smart_wallet_watchlist(config=self.PAPER_CONFIG)
        self.assertIn("none yet", text)
        self.assertIn("main chat", text)
        self.assertIn("never a private key", text)

    def test_smart_wallet_watchlist_lists_addresses(self):
        cfg = {"smart_wallets": {"watchlist": [
            "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"]}}
        text = desk.format_smart_wallet_watchlist(config=cfg)
        self.assertIn("7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU", text)
        self.assertNotIn("none yet", text)

    def test_today_scan_summary(self):
        tmp = tempfile.mkdtemp()
        try:
            db_copy = Path(tmp) / "desk.db"
            shutil.copy(REAL_DB, db_copy)
            import sqlite3
            today = datetime.now(timezone.utc).date().isoformat()
            conn = sqlite3.connect(str(db_copy))
            conn.execute("DELETE FROM decisions WHERE substr(ts, 1, 10) = ?",
                         (today,))
            rows = [
                ("scout", "scout", "SCAN", "found 10 launches"),
                ("rug_checker", "AAA", "DEAD", "mint not renounced"),
                ("rug_checker", "BBB", "DEAD", "low liquidity"),
                ("rug_checker", "CCC", "CLEAN", "risk_score=5"),
                ("sniper", "CCC", "BUY", "paper buy"),
            ]
            for agent, token, decision, reasoning in rows:
                conn.execute(
                    "INSERT INTO decisions (ts, agent, token, decision, reasoning) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (f"{today}T10:00:00+00:00", agent, token, decision, reasoning))
            conn.commit()
            conn.close()
            s = desk.today_scan_summary(db_path=db_copy)
            self.assertEqual(s, {"scanned": 10, "checked": 3,
                                 "killed": 2, "bought": 1})
        finally:
            shutil.rmtree(tmp, True)

    def test_today_scan_summary_missing_db(self):
        s = desk.today_scan_summary(db_path=Path(tempfile.mkdtemp()) / "nope.db")
        self.assertEqual(s, {"scanned": 0, "checked": 0, "killed": 0, "bought": 0})


class WalletKeyExportTests(unittest.TestCase):
    """Key export: base58 encoding, fail-closed reads. Uses a THROWAWAY
    generated keypair in a temp file — never the real key file."""

    def _write_key_file(self, keypair):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "solana-key.json"
        import json as _json
        path.write_text(_json.dumps(list(bytes(keypair.to_bytes()))),
                        encoding="utf-8")
        return path

    def test_base58_encode_known_vectors(self):
        self.assertEqual(desk.base58_encode(b""), "")
        self.assertEqual(desk.base58_encode(b"\x00\x00\x01"), "112")
        self.assertEqual(desk.base58_encode(b"hello world"), "StV1DL6CwTryKyV")

    def test_read_key_roundtrip_and_pubkey_check(self):
        from solders.keypair import Keypair
        kp = Keypair()
        path = self._write_key_file(kp)
        with patch.object(desk, "HOT_WALLET_ADDRESS", str(kp.pubkey())):
            key = desk.read_wallet_key_base58(key_file=path)
        # 64-byte secret base58-encodes to 87-88 chars, base58 alphabet.
        self.assertIn(len(key), (87, 88))
        self.assertRegex(key, r"^[1-9A-HJ-NP-Za-km-z]+$")

    def test_read_key_refuses_mismatched_wallet(self):
        from solders.keypair import Keypair
        path = self._write_key_file(Keypair())
        # HOT_WALLET_ADDRESS is the real desk wallet, not this keypair.
        with self.assertRaises(ValueError):
            desk.read_wallet_key_base58(key_file=path)

    def test_read_key_refuses_wrong_length(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "k.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(ValueError):
            desk.read_wallet_key_base58(key_file=path)

    def test_help_has_simple_guide(self):
        for needle in ("Simple guide", "Copy your wallet address",
                       "Send SOL", "Auto-buy", "Stop:", "Withdraw:",
                       "Import Private Key", "My wallet key"):
            self.assertIn(needle, bot.HELP_TEXT)


class WalletKeyFlowTests(unittest.IsolatedAsyncioTestCase):
    """Tap Wallet → My wallet key → warning → Yes → code block +
    auto-delete scheduled. Other chats get nothing."""

    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)

    async def test_key_button_shows_warning_not_key(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:key")
        with patch.object(desk, "read_wallet_key_base58") as read:
            await bot.on_menu_callback(update, make_context())
        read.assert_not_called()  # nothing read before confirmation
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Anyone with this key controls the funds", text)
        data = [b.callback_data for row in
                update.callback_query.edit_message_text.call_args[1]
                ["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(data, ["menu:key_confirm", "menu:wallet"])

    async def test_key_confirm_sends_code_block_and_schedules_delete(self):
        fake_key = "5" + "x" * 86
        update = make_callback_update(ALLOWED_CHAT, "menu:key_confirm")
        ctx = make_context()
        ctx.bot.send_message = AsyncMock(
            return_value=SimpleNamespace(message_id=4242))
        ctx.bot.delete_message = AsyncMock()
        with patch.object(desk, "read_wallet_key_base58",
                          return_value=fake_key), \
             patch.object(bot, "KEY_AUTO_DELETE_SECS", 0):
            await bot.on_menu_callback(update, ctx)
            import asyncio
            await asyncio.sleep(0.05)  # let the auto-delete task run
        ctx.bot.send_message.assert_awaited_once()
        sent_text = ctx.bot.send_message.call_args[1]["text"]
        self.assertIn(f"```\n{fake_key}\n```", sent_text)
        self.assertIn("Never share it", sent_text)
        ctx.bot.delete_message.assert_awaited_once_with(
            chat_id=ALLOWED_CHAT, message_id=4242)

    async def test_key_confirm_read_failure_shows_nothing(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:key_confirm")
        ctx = make_context()
        with patch.object(desk, "read_wallet_key_base58",
                          side_effect=ValueError("mismatch")):
            await bot.on_menu_callback(update, ctx)
        ctx.bot.send_message.assert_not_called()
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Nothing was shown", text)

    async def test_key_flow_other_chat_ignored(self):
        for data in ("menu:key", "menu:key_confirm"):
            update = make_callback_update(OTHER_CHAT, data)
            ctx = make_context()
            with patch.object(desk, "read_wallet_key_base58") as read:
                await bot.on_menu_callback(update, ctx)
            read.assert_not_called()
            ctx.bot.send_message.assert_not_called()
            update.callback_query.edit_message_text.assert_not_called()

    async def test_wallet_view_has_key_button(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:wallet")
        with patch.object(desk, "format_wallet", return_value="👛 W"):
            await bot.on_menu_callback(update, make_context())
        data = [b.callback_data for row in
                update.callback_query.edit_message_text.call_args[1]
                ["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(data, ["menu:key", "menu:inkkey", "menu:menu"])


class InkKeyFlowTests(unittest.IsolatedAsyncioTestCase):
    """Ink key: warning first, confirm sends code block + auto-delete,
    other chats ignored, read fails closed on mismatch."""

    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_read_ink_key_refuses_mismatch(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "ink-key.txt"
        path.write_text("0x" + "11" * 32, encoding="utf-8")
        with self.assertRaises(ValueError):
            desk.read_ink_key_hex(key_file=path)

    def test_read_ink_key_refuses_bad_format(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "ink-key.txt"
        path.write_text("not-a-key", encoding="utf-8")
        with self.assertRaises(ValueError):
            desk.read_ink_key_hex(key_file=path)

    async def test_inkkey_button_shows_warning_not_key(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:inkkey")
        with patch.object(desk, "read_ink_key_hex") as read:
            await bot.on_menu_callback(update, make_context())
        read.assert_not_called()
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Anyone with this key controls the funds", text)

    async def test_inkkey_confirm_sends_and_deletes(self):
        fake_key = "0x" + "ab" * 32
        update = make_callback_update(ALLOWED_CHAT, "menu:inkkey_confirm")
        ctx = make_context()
        ctx.bot.send_message = AsyncMock(
            return_value=SimpleNamespace(message_id=777))
        ctx.bot.delete_message = AsyncMock()
        with patch.object(desk, "read_ink_key_hex", return_value=fake_key), \
             patch.object(bot, "KEY_AUTO_DELETE_SECS", 0):
            await bot.on_menu_callback(update, ctx)
            import asyncio
            await asyncio.sleep(0.05)
        sent_text = ctx.bot.send_message.call_args[1]["text"]
        self.assertIn(f"```\n{fake_key}\n```", sent_text)
        ctx.bot.delete_message.assert_awaited_once_with(
            chat_id=ALLOWED_CHAT, message_id=777)

    async def test_inkkey_other_chat_ignored(self):
        for data in ("menu:inkkey", "menu:inkkey_confirm"):
            update = make_callback_update(OTHER_CHAT, data)
            ctx = make_context()
            with patch.object(desk, "read_ink_key_hex") as read:
                await bot.on_menu_callback(update, ctx)
            read.assert_not_called()
            ctx.bot.send_message.assert_not_called()


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    """2026-12-31 silence fix: immediate ack, off-loop desk calls with
    timeout, Message-not-modified swallowed, BadRequest distinguished
    from NetworkError, polling self-heal restart."""

    def setUp(self):
        self._env = patch.dict(os.environ, {"TELEGRAM_ALLOWED_CHAT_ID": str(ALLOWED_CHAT)})
        self._env.start()
        self.addCleanup(self._env.stop)
        bot._STOP_REQUESTED = False
        self.addCleanup(setattr, bot, "_STOP_REQUESTED", False)

    async def test_status_acks_immediately_then_edits_result(self):
        update = make_update(ALLOWED_CHAT, "/status")
        with patch.object(desk, "format_status", return_value="📊 STATUS"):
            await bot.cmd_status(update, make_context())
        # First (and only) reply is the instant ack…
        ack_text = update.message.reply_text.call_args[0][0]
        self.assertIn("Checking", ack_text)
        # …then that ack message is edited into the real result.
        sent = update.message.reply_text.return_value
        sent.edit_text.assert_awaited_once()
        self.assertEqual(sent.edit_text.call_args[0][0], "📊 STATUS")

    async def test_start_replies_with_menu(self):
        update = make_update(ALLOWED_CHAT, "/start")
        await bot.cmd_start(update, make_context())
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("Memecoin Desk", text)

    async def test_menu_status_acks_with_toast(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:status")
        with patch.object(desk, "format_status", return_value="📊 S"):
            await bot.on_menu_callback(update, make_context())
        self.assertIn("Working",
                      update.callback_query.answer.call_args[1]["text"])

    async def test_slow_desk_call_times_out_to_fallback(self):
        import time as _time
        update = make_callback_update(ALLOWED_CHAT, "menu:status")
        with patch.object(bot, "DESK_TIMEOUT_SECS", 0.05), \
             patch.object(desk, "format_status",
                          side_effect=lambda: _time.sleep(1) or "late"):
            await bot.on_menu_callback(update, make_context())
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Couldn't read desk state", text)

    async def test_message_not_modified_tap_does_not_raise(self):
        update = make_callback_update(ALLOWED_CHAT, "menu:help")
        update.callback_query.edit_message_text = AsyncMock(side_effect=BadRequest(
            "Message is not modified: specified new message content "
            "and reply markup are exactly the same as a current "
            "content and reply markup of the message"))
        await bot.on_menu_callback(update, make_context())  # no raise

    async def test_safe_edit_swallows_not_modified(self):
        query = SimpleNamespace(edit_message_text=AsyncMock(
            side_effect=BadRequest("Message is not modified: x")))
        self.assertFalse(await bot._safe_edit(query, "same"))

    async def test_error_handler_distinguishes_bad_request(self):
        # BadRequest subclasses NetworkError in PTB — it must NOT be
        # logged as a dropped long-poll.
        ctx = SimpleNamespace(error=BadRequest(
            "Message is not modified: specified new message content"))
        with self.assertLogs("memecoin-desk-bot", level="INFO") as logs:
            await bot._on_polling_error(None, ctx)
        joined = "\n".join(logs.output)
        self.assertIn("Message-not-modified", joined)
        self.assertNotIn("long-poll dropped", joined)

    async def test_error_handler_other_bad_request(self):
        ctx = SimpleNamespace(error=BadRequest("chat not found"))
        with self.assertLogs("memecoin-desk-bot", level="WARNING") as logs:
            await bot._on_polling_error(None, ctx)
        joined = "\n".join(logs.output)
        self.assertIn("BadRequest", joined)
        self.assertNotIn("long-poll dropped", joined)

    def test_build_app_separate_pools_and_concurrent(self):
        app = bot._build_app("hsurr:test123")
        req, updates_req = app.bot._request
        self.assertIsNot(req, updates_req)
        self.assertEqual(app.concurrent_updates, 8)

    def test_polling_restart_on_crash_and_return(self):
        calls = {"build": 0, "poll": 0}

        class FakeApp:
            def run_polling(self, **kwargs):
                calls["poll"] += 1
                assert kwargs["timeout"] == bot.POLL_TIMEOUT_SECS
                assert kwargs["bootstrap_retries"] == bot.BOOTSTRAP_RETRIES
                if calls["poll"] == 1:
                    raise NetworkError("httpx.RemoteProtocolError: dropped")
                # second cycle: returns unexpectedly -> must restart too

        def fake_build(surrogate):
            calls["build"] += 1
            return FakeApp()

        sleeps = []
        rc = bot.main(_fetch=lambda: "hsurr:test", _build=fake_build,
                      _sleep=sleeps.append, _max_cycles=3)
        self.assertEqual(rc, 0)
        self.assertEqual(calls["poll"], 3)  # crash + return both restarted
        self.assertEqual(len(sleeps), 3)
        self.assertTrue(all(0 < d <= 60 for d in sleeps))

    def test_polling_restart_refetches_on_invalid_token(self):
        fetches = []
        polls = {"n": 0}

        class FakeApp:
            def run_polling(self, **kwargs):
                polls["n"] += 1
                if polls["n"] == 1:
                    raise InvalidToken()

        def fake_fetch():
            fetches.append(1)
            return "hsurr:test"

        rc = bot.main(_fetch=fake_fetch, _build=lambda s: FakeApp(),
                      _sleep=lambda d: None, _max_cycles=2)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fetches), 2)  # fresh surrogate per cycle
        self.assertEqual(polls["n"], 2)

    def test_backoff_caps_at_60(self):
        self.assertEqual(bot._restart_backoff(1), 2)
        self.assertEqual(bot._restart_backoff(3), 8)
        self.assertEqual(bot._restart_backoff(99), 60)


if __name__ == "__main__":
    unittest.main()
