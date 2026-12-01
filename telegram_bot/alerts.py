#!/usr/bin/env python3
"""Send a Telegram alert to the whitelisted chat — standalone, for cron jobs.

The daily cron job calls this to push an alert when something worth
knowing happens: Sniper paper-buy, Rug Checker DEAD kill, Risk Manager
TAKE_50 / EXIT.

Auth: the bot token lives in the Secure Vault (connection
custom.telegram) and never appears in a file, env var, log or chat.
This script fetches an "hsurr:..." surrogate from authd and puts it
RAW in the request URL path, where Sentinel swaps it for the real
token on egress. Never percent-encode it and never log it. On a
401/403/404 the surrogate is re-fetched once and the send retried.

Chat id: TELEGRAM_ALLOWED_CHAT_ID env var, else the file
telegram_bot/allowed_chat_id (one chat id, digits only).

Usage:
  python telegram_bot/alerts.py "Sniper PAPER-BOUGHT NeonCat: $500 @ $0.0012"

  # or import it:
  from telegram_bot.alerts import send_alert
  send_alert("...")

Exit codes: 0 sent, 1 send failed, 2 missing chat id / no message.
The token is never printed or logged — it only goes into the API URL,
which is how Telegram's API works.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx

API_TIMEOUT_SECS = 60  # egress proxy + credential swap are slow
MAX_MESSAGE_CHARS = 4096  # Telegram's per-message limit

ALLOWED_CHAT_FILE = Path(__file__).resolve().parent / "allowed_chat_id"


def _sanitize_no_proxy() -> None:
    """httpx chokes parsing IPv6 entries ([::1], ::1, fd8b:...) in
    no_proxy as URL patterns. Keep plain hostnames and IPv4 only."""
    import re
    for name in ("no_proxy", "NO_PROXY"):
        value = os.environ.get(name, "")
        if not value:
            continue
        kept = [e.strip() for e in value.split(",")
                if e.strip() and re.fullmatch(r"[A-Za-z0-9_.-]+", e.strip())]
        os.environ[name] = ",".join(kept)


def _fetch_surrogate() -> str | None:
    """Fetch the authd surrogate for custom.telegram. None on failure.
    The surrogate is a reference, not the token: it only works on this
    VM's approved egress, and it is never stored or logged."""
    try:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import (
            DynamicCredentialError,
            dynamic_credential_entry,
        )
        entry = dynamic_credential_entry("custom.telegram")
        surrogate = str(entry["surrogate"]).strip()
        return surrogate if surrogate.startswith("hsurr:") else None
    except (DynamicCredentialError, OSError):
        return None


def _chat_id(chat_id: str | None) -> str | None:
    if chat_id:
        return chat_id.strip()
    v = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    if v:
        return v
    try:
        v = ALLOWED_CHAT_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return v or None


def _post(token: str, chat_id: str, text: str) -> bool:
    """One sendMessage attempt. Never logs the token."""
    _sanitize_no_proxy()
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=API_TIMEOUT_SECS,
        )
    except httpx.HTTPError as exc:
        print(f"alert failed: network error ({type(exc).__name__})",
              file=sys.stderr)
        return False
    if resp.status_code != 200:
        print(f"alert failed: Telegram returned HTTP {resp.status_code}",
              file=sys.stderr)
        return False
    try:
        ok = bool(resp.json().get("ok"))
    except ValueError:
        ok = False
    if not ok:
        print("alert failed: Telegram did not confirm delivery",
              file=sys.stderr)
    return ok


def send_alert(text: str, token: str | None = None,
               chat_id: str | None = None) -> bool:
    """Send `text` to the whitelisted chat. Returns True if Telegram
    accepted it. Never logs the token. When no explicit token is given,
    the surrogate is fetched from authd; on a first failure the send
    is retried once with a fresh surrogate."""
    chat_id = _chat_id(chat_id)
    if not chat_id or not text.strip():
        return False
    text = text.strip()[:MAX_MESSAGE_CHARS]
    if token:
        return _post(token.strip(), chat_id, text)
    surrogate = _fetch_surrogate()
    if not surrogate:
        print("alert failed: no Telegram credential from the Secure Vault",
              file=sys.stderr)
        return False
    # Retry once with a fresh surrogate: the first failure may be a
    # stale surrogate or a transient network error. The send is
    # idempotent enough for one retry (worst case a duplicate alert).
    if _post(surrogate, chat_id, text):
        return True
    fresh = _fetch_surrogate()
    if fresh:
        return _post(fresh, chat_id, text)
    return False


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: alerts.py \"message text\"", file=sys.stderr)
        return 2
    if not _chat_id(None):
        print("alert not sent: TELEGRAM_ALLOWED_CHAT_ID must be set or "
              "telegram_bot/allowed_chat_id must hold the chat id",
              file=sys.stderr)
        return 2
    return 0 if send_alert(" ".join(args)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
