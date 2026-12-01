"""Read-only access to the Memecoin Desk state, for the Telegram bot.

Everything here READS the desk's SQLite DB and daily summary files.
Nothing writes to them, and nothing here can start a trade — the desk
itself is paper-only and this module only formats what it finds.

Demo-data labelling: the desk's --demo-day test run leaves a mock
NeonCat position and $550 of mock P&L in the same DB as real paper
trades. Those rows are labelled DEMO wherever they are shown, so they
are never presented as real results. Demo tokens are the three mock
tokens from main_orchestrator.DEMO_LAUNCHES (NeonCat / RugPull Inu /
SlowMoon) with their mock mint addresses (NEON/RUG/MOON followed by 1s).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DESK_DIR = Path(__file__).resolve().parent.parent
DB_PATH = DESK_DIR / "state" / "desk.db"
LOGS_DIR = DESK_DIR / "state" / "logs"

DEMO_TOKENS = {"NeonCat", "RugPull Inu", "SlowMoon"}
DEMO_ADDRESS_RE = re.compile(r"^(NEON|RUG|MOON)1+$")

# A --demo-day run is mock data. Real paper runs use real mint addresses.
# Anything matching the demo pattern is labelled, never shown as real.


def is_demo_token(token: str, address: str | None) -> bool:
    """True if this row comes from the --demo-day mock tokens."""
    if token in DEMO_TOKENS and address and DEMO_ADDRESS_RE.match(address):
        return True
    return False


def utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _connect_ro(db_path: Path | None = None) -> sqlite3.Connection:
    """Open the desk DB strictly read-only (mode=ro never creates/writes)."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def get_open_positions(db_path: Path | None = None) -> list[dict]:
    try:
        with _connect_ro(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at"
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def realised_pnl(db_path: Path | None = None) -> float:
    """Realised P&L, same math as Store.realised_pnl_usd: proceeds minus
    cost basis sold. Returns 0.0 when the DB is missing/empty."""
    try:
        with _connect_ro(db_path) as conn:
            trades = conn.execute(
                "SELECT side, size_usd, price, token FROM trades"
            ).fetchall()
    except sqlite3.Error:
        return 0.0
    buy_price: dict[str, float] = {}
    for t in trades:
        if t["side"] == "BUY":
            buy_price[t["token"]] = float(t["price"])
    pnl = 0.0
    for t in trades:
        if t["side"] in ("SELL", "TAKE_50"):
            entry = buy_price.get(t["token"])
            if entry is None or not t["price"]:
                continue
            qty_sold = float(t["size_usd"]) / float(t["price"])
            pnl += float(t["size_usd"]) - qty_sold * entry
    return pnl


def recent_decisions(limit: int = 10, db_path: Path | None = None) -> list[dict]:
    try:
        with _connect_ro(db_path) as conn:
            rows = conn.execute(
                "SELECT ts, agent, token, decision, reasoning FROM decisions "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def latest_summary(logs_dir: Path | None = None) -> dict | None:
    """Newest Analyst daily summary (state/logs/YYYY-MM-DD-summary.json)."""
    d = logs_dir or LOGS_DIR
    try:
        files = sorted(Path(d).glob("*-summary.json"))
    except OSError:
        return None
    if not files:
        return None
    try:
        with open(files[-1], encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _fmt_usd(x: float) -> str:
    return f"${x:,.2f}"


def _fmt_price(x: float) -> str:
    """Token prices are tiny ($0.0012) — 2 decimals would print $0.00."""
    if x == 0:
        return "$0.00"
    if abs(x) < 0.01:
        return f"${x:.6f}"
    if abs(x) < 1:
        return f"${x:.4f}"
    return f"${x:,.2f}"


def format_status() -> str:
    """Text for /status. Demo rows are labelled DEMO in plain language."""
    positions = get_open_positions()
    pnl = realised_pnl()
    lines = ["📊 *Memecoin Desk — PAPER MODE*", ""]
    lines.append(f"Realised P&L (paper, all time): {_fmt_usd(pnl)}")
    lines.append("")
    lines.append(f"Open positions ({len(positions)}):")
    if not positions:
        lines.append("  (none)")
    demo_seen = False
    for p in positions:
        entry = float(p["entry_price"])
        peak = float(p["peak_price"])
        mult = (peak / entry) if entry > 0 else 0.0
        demo = is_demo_token(p["token"], p.get("address"))
        demo_seen = demo_seen or demo
        tag = " [DEMO]" if demo else ""
        lines.append(
            f"• {p['symbol']} {p['token']}{tag} — entry {_fmt_price(entry)}"
            f", size {_fmt_usd(float(p['size_usd']))}"
            f", remaining {_fmt_usd(float(p['remaining_usd']))}"
            f", peak {_fmt_price(peak)} ({mult:.2f}x)"
            f", opened {str(p['opened_at'])[:10]}"
        )
    lines.append("")
    lines.append("Live price refreshes only when a run executes — use /run.")
    if demo_seen:
        lines.append("")
        lines.append(
            "⚠️ DEMO DATA: the position(s) marked [DEMO] are from the "
            "--demo-day test run with mock tokens. They are not real paper "
            "trades and the P&L above includes mock profit. Clear the demo "
            "state before trusting these numbers."
        )
    return "\n".join(lines)


def format_watchlist(logs_dir: Path | None = None) -> str:
    """Text for /watchlist, from the Analyst's latest daily summary."""
    summary = latest_summary(logs_dir)
    if not summary:
        return ("No Analyst report yet — no daily run has finished. "
                "Use /run to start one (paper mode).")
    watchlist = summary.get("watchlist") or []
    lines = [f"👀 Watchlist — {summary.get('date', '')} (from Analyst report)", ""]
    if not watchlist:
        lines.append("(empty — nothing CLEAN and unbought)")
    for w in watchlist:
        demo = is_demo_token(w.get("token", ""), w.get("address"))
        tag = " [DEMO]" if demo else ""
        lines.append(f"• {w.get('token', '?')}{tag} — {w.get('reason', '')}")
    return "\n".join(lines)


def format_decisions(limit: int = 10) -> str:
    """Text for /decisions: the most recent agent decisions."""
    rows = recent_decisions(limit)
    if not rows:
        return "No decisions logged yet."
    lines = [f"📝 Last {len(rows)} decisions:", ""]
    for d in rows:
        ts = str(d["ts"])[:16].replace("T", " ")
        # Decisions carry no address, so match on the known mock token names.
        demo = d["token"] in DEMO_TOKENS
        tag = " [DEMO]" if demo else ""
        lines.append(
            f"[{ts}] {d['agent']} {d['token']}{tag}: "
            f"{d['decision']} — {d['reasoning']}"
        )
    return "\n".join(lines)


def summarise_run(handoffs: dict) -> str:
    """Turn an orchestrator run's JSON handoffs into a short Telegram report.

    handoffs is the dict printed by `main_orchestrator.py run` (scout /
    rug_checker / whale_watcher / sniper / risk_manager / analyst).
    """
    lines = ["✅ *Desk run finished (paper mode)*", ""]
    scout = handoffs.get("scout") or {}
    launches = scout.get("launches") or []
    lines.append(f"Scout found {len(launches)} token(s).")
    rug = handoffs.get("rug_checker") or {}
    dead = [t for t, r in rug.items() if isinstance(r, dict) and r.get("status") == "DEAD"]
    clean = [t for t, r in rug.items() if isinstance(r, dict) and r.get("status") == "CLEAN"]
    if dead:
        lines.append(f"Rug Checker killed {len(dead)}: " + ", ".join(dead))
    if clean:
        lines.append(f"Rug Checker passed {len(clean)}: " + ", ".join(clean))
    sniper = handoffs.get("sniper") or {}
    buys = [(t, o) for t, o in sniper.items()
            if isinstance(o, dict) and o.get("action") == "BUY"]
    skips = [(t, o) for t, o in sniper.items()
             if isinstance(o, dict) and o.get("action") != "BUY"]
    for t, o in buys:
        lines.append(
            f"🟢 Sniper PAPER-BOUGHT {t}: "
            f"${float(o.get('size_usd') or 0):,.0f} @ ${o.get('price')}"
            f" (tx {o.get('tx')})"
        )
    for t, o in skips:
        lines.append(f"⏭️ Sniper skipped {t}: {o.get('reason', '')}")
    risk = handoffs.get("risk_manager") or {}
    for p in risk.get("positions") or []:
        action = p.get("action")
        if action in ("TAKE_50", "EXIT"):
            lines.append(
                f"💰 Risk Manager {action} {p.get('token')}: "
                f"entry ${p.get('entry')} → ${p.get('current')} "
                f"({float(p.get('pnl_pct') or 0):.0f}%) — {p.get('reason', '')}"
            )
    analyst = handoffs.get("analyst") or {}
    if analyst.get("summary"):
        lines.append("")
        lines.append(analyst["summary"])
    if not buys and not dead:
        lines.append("No buys, no kills — nothing to do today.")
    lines.append("")
    lines.append("Paper only — no real money moved. See /status for positions.")
    return "\n".join(lines)
