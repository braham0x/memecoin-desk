"""Shared memory / state store: SQLite + daily JSON logs.

Tables
------
positions   — open paper positions (one row per token).
trades      — every paper trade (BUY / SELL / TAKE_50), with paper tx id.
decisions   — every agent decision, with timestamp + reasoning (audit trail).
rug_reports — latest Rug Checker verdict per token per day.

Nothing in here is a secret. The DB holds paper trades and public
on-chain addresses only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    token TEXT PRIMARY KEY,
    symbol TEXT,
    address TEXT,
    entry_price REAL NOT NULL,
    size_usd REAL NOT NULL,
    remaining_usd REAL NOT NULL,
    quantity REAL NOT NULL DEFAULT 0,
    remaining_qty REAL NOT NULL DEFAULT 0,
    opened_at TEXT NOT NULL,
    peak_price REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN'
);
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    token TEXT NOT NULL,
    side TEXT NOT NULL,          -- BUY | SELL | TAKE_50
    size_usd REAL NOT NULL,
    price REAL NOT NULL,
    tx TEXT NOT NULL,            -- PAPER-<uuid> in paper mode
    reason TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    token TEXT NOT NULL,
    decision TEXT NOT NULL,
    reasoning TEXT NOT NULL,
    extra_json TEXT
);
CREATE TABLE IF NOT EXISTS rug_reports (
    token TEXT NOT NULL,
    date TEXT NOT NULL,
    status TEXT NOT NULL,        -- CLEAN | DEAD
    risk_score INTEGER NOT NULL,
    report_json TEXT NOT NULL,
    PRIMARY KEY (token, date)
);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, db_path: str, logs_dir: str):
        self.db_path = db_path
        self.logs_dir = logs_dir
        os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
        os.makedirs(logs_dir, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # Lightweight migration for DBs created before quantity columns existed.
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(positions)")]
        for col in ("quantity", "remaining_qty"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE positions ADD COLUMN {col} REAL NOT NULL DEFAULT 0")
        self.conn.commit()

    # ------------------------------------------------------------- decisions
    def log_decision(self, agent: str, token: str, decision: str,
                     reasoning: str, extra: dict | None = None) -> None:
        ts = _utcnow()
        self.conn.execute(
            "INSERT INTO decisions (ts, agent, token, decision, reasoning, extra_json)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (ts, agent, token, decision, reasoning, json.dumps(extra or {})),
        )
        self.conn.commit()
        # Mirror to the daily JSON log (one file per UTC date).
        day = ts[:10]
        path = os.path.join(self.logs_dir, f"{day}.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": ts, "agent": agent, "token": token,
                "decision": decision, "reasoning": reasoning,
                "extra": extra or {},
            }) + "\n")

    def decisions_for_day(self, date: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM decisions WHERE substr(ts, 1, 10) = ? ORDER BY id", (date,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------- rug reports
    def save_rug_report(self, token: str, date: str, report: dict) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO rug_reports (token, date, status, risk_score, report_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (token, date, report["status"], report["risk_score"], json.dumps(report)),
        )
        self.conn.commit()

    def get_rug_report(self, token: str, date: str) -> dict | None:
        row = self.conn.execute(
            "SELECT report_json FROM rug_reports WHERE token = ? AND date = ?",
            (token, date),
        ).fetchone()
        return json.loads(row["report_json"]) if row else None

    # ------------------------------------------------------------- positions
    def open_position(self, token: str, symbol: str, address: str,
                      entry_price: float, size_usd: float, tx: str) -> None:
        """Open a paper position. Tracks token QUANTITY so sells realise
        quantity x price (not a flat USD fraction of the entry cost)."""
        ts = _utcnow()
        qty = size_usd / entry_price if entry_price > 0 else 0.0
        self.conn.execute(
            "INSERT INTO positions (token, symbol, address, entry_price, size_usd,"
            " remaining_usd, quantity, remaining_qty, opened_at, peak_price)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (token, symbol, address, entry_price, size_usd, size_usd,
             qty, qty, ts, entry_price),
        )
        self.conn.execute(
            "INSERT INTO trades (id, ts, token, side, size_usd, price, tx, reason)"
            " VALUES (?, ?, ?, 'BUY', ?, ?, ?, 'paper buy')",
            (str(uuid.uuid4()), ts, token, size_usd, entry_price, tx),
        )
        self.conn.commit()

    def get_open_positions(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_position(self, token: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM positions WHERE token = ? AND status = 'OPEN'", (token,)
        ).fetchone()
        return dict(row) if row else None

    def update_position_price(self, token: str, price: float) -> None:
        self.conn.execute(
            "UPDATE positions SET peak_price = MAX(peak_price, ?) WHERE token = ?",
            (price, token),
        )
        self.conn.commit()

    def take_partial(self, token: str, fraction: float, price: float) -> float:
        """Sell `fraction` of the remaining QUANTITY. Returns USD proceeds
        (quantity sold x price). The trade row records proceeds, so P&L
        math uses real sale value, not entry-cost fractions."""
        pos = self.get_position(token)
        if not pos:
            return 0.0
        qty_sold = float(pos["remaining_qty"]) * fraction
        proceeds = qty_sold * price
        cost_sold = qty_sold * float(pos["entry_price"])
        ts = _utcnow()
        self.conn.execute(
            "UPDATE positions SET remaining_usd = remaining_usd - ?,"
            " remaining_qty = remaining_qty - ? WHERE token = ?",
            (cost_sold, qty_sold, token),
        )
        self.conn.execute(
            "INSERT INTO trades (id, ts, token, side, size_usd, price, tx, reason)"
            " VALUES (?, ?, ?, 'TAKE_50', ?, ?, ?, 'risk manager 3x partial')",
            (str(uuid.uuid4()), ts, token, proceeds, price, f"PAPER-{uuid.uuid4().hex[:12]}"),
        )
        self.conn.commit()
        return proceeds

    def close_position(self, token: str, price: float, reason: str) -> None:
        ts = _utcnow()
        pos = self.get_position(token)
        if not pos:
            return
        proceeds = float(pos["remaining_qty"]) * price
        self.conn.execute(
            "UPDATE positions SET status = 'CLOSED', remaining_usd = 0,"
            " remaining_qty = 0 WHERE token = ?",
            (token,),
        )
        self.conn.execute(
            "INSERT INTO trades (id, ts, token, side, size_usd, price, tx, reason)"
            " VALUES (?, ?, ?, 'SELL', ?, ?, ?, ?)",
            (str(uuid.uuid4()), ts, token, proceeds, price,
             f"PAPER-{uuid.uuid4().hex[:12]}", reason),
        )
        self.conn.commit()

    def trades_for_day(self, date: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM trades WHERE substr(ts, 1, 10) = ? ORDER BY ts", (date,)
        ).fetchall()
        return [dict(r) for r in rows]

    def realised_pnl_usd(self, date: str | None = None) -> float:
        """Realised P&L = sum over sells of (proceeds - cost basis sold).

        Cost basis is recovered from the token's BUY price, so a TAKE_50
        at 3.2x correctly shows a profit, not the naive (sells - buys)
        cash-flow figure that would count the unsold half as a loss."""
        all_trades = self.conn.execute(
            "SELECT side, size_usd, price, token FROM trades"
        ).fetchall()
        buy_price: dict[str, float] = {}
        for t in all_trades:
            if t["side"] == "BUY":
                buy_price[t["token"]] = float(t["price"])
        if date:
            rows = [t for t in self.conn.execute(
                "SELECT side, size_usd, price, token, ts FROM trades"
                " WHERE substr(ts, 1, 10) = ?", (date,)).fetchall()]
        else:
            rows = all_trades
        pnl = 0.0
        for t in rows:
            if t["side"] in ("SELL", "TAKE_50"):
                entry = buy_price.get(t["token"])
                if entry is None or not t["price"]:
                    continue
                qty_sold = float(t["size_usd"]) / float(t["price"])
                pnl += float(t["size_usd"]) - qty_sold * entry
        return pnl

    def close(self) -> None:
        self.conn.close()
