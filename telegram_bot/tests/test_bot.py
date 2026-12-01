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

from telegram.error import NetworkError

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
    message = SimpleNamespace(
        text=text,
        reply_text=AsyncMock(),
    )
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
    )


def make_context():
    return SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))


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
        self.assertIn("paper", text.lower())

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
        self._orig_db = desk.DB_PATH
        desk.DB_PATH = self.db_copy
        self.addCleanup(setattr, desk, "DB_PATH", self._orig_db)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_status_shows_demo_position_labelled(self):
        text = desk.format_status()
        self.assertIn("NeonCat", text)
        self.assertIn("NEON", text)
        self.assertIn("$550.00", text)  # mock realised P&L from the demo run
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
        self.assertEqual(len(handlers), 7)  # 6 commands + text handler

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


if __name__ == "__main__":
    unittest.main()
