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
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

DESK_DIR = Path(__file__).resolve().parent.parent
DB_PATH = DESK_DIR / "state" / "desk.db"
LOGS_DIR = DESK_DIR / "state" / "logs"
CONFIG_PATH = DESK_DIR / "config.yaml"

# Hot wallet funding address (PUBLIC — the address SOL is sent to, not a
# secret). It is also what RealTrader derives from the key file; the bot
# never reads the key file itself.
HOT_WALLET_ADDRESS = "7FK2fLQDhm9yMEDxAhLB7f1SnxQD8FHvWfYjceWA5XJN"
# Ink hot wallet (PUBLIC address only). Key file stays outside repo.
INK_WALLET_ADDRESS = "0xEAEb6EF4702A74bB70109337F5BCe7609784dEA8"
LAMPORTS_PER_SOL = 1_000_000_000

# A Solana mint address: 32-44 base58 characters (no 0, O, I or l).
MINT_ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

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


def load_config(config_path: Path | None = None) -> dict:
    """Desk config.yaml as a dict; {} when unreadable (callers default
    to paper mode and empty watchlists). Never contains secrets."""
    path = config_path or CONFIG_PATH
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("could not read desk config %s: %s", path, exc)
        return {}


def execution_mode_label(config: dict | None = None) -> str:
    """PAPER / DRY-RUN / LIVE, from config.yaml's execution section.
    The bot only ever READS this — it never flips a flag."""
    cfg = config if config is not None else load_config()
    ex = cfg.get("execution") or {}
    if not ex.get("enabled"):
        return "PAPER (paper trading only)"
    if ex.get("dry_run", True):
        return "DRY-RUN (quotes only — nothing is sent to chain)"
    return "LIVE (real trades armed)"


def validate_mint_address(address: str) -> bool:
    """True for a plausible Solana mint address (base58, 32-44 chars)."""
    return bool(address) and bool(MINT_ADDRESS_RE.match(address.strip()))


def today_scan_summary(db_path: Path | None = None) -> dict:
    """Today's (UTC) scan counts from the decisions table: tokens the
    Scout found, tokens the Rug Checker killed, tokens the Sniper
    bought. All zeros when nothing ran yet today."""
    date = utc_today()
    try:
        with _connect_ro(db_path) as conn:
            rows = conn.execute(
                "SELECT agent, token, decision, reasoning FROM decisions "
                "WHERE substr(ts, 1, 10) = ?",
                (date,),
            ).fetchall()
    except sqlite3.Error:
        return {"scanned": 0, "checked": 0, "killed": 0, "bought": 0}
    scanned = 0
    checked_tokens: set[str] = set()
    killed_tokens: set[str] = set()
    bought_tokens: set[str] = set()
    for r in rows:
        agent, decision, reasoning = r["agent"], r["decision"], r["reasoning"] or ""
        if agent == "scout" and decision == "SCAN":
            m = re.search(r"found (\d+) launches", reasoning)
            if m:
                scanned = max(scanned, int(m.group(1)))
        if agent == "rug_checker":
            checked_tokens.add(r["token"])
            if decision == "DEAD":
                killed_tokens.add(r["token"])
        if agent == "sniper" and decision == "BUY":
            bought_tokens.add(r["token"])
    if scanned == 0:
        scanned = len(checked_tokens)  # Scout didn't log a count; fall back
    return {"scanned": scanned, "checked": len(checked_tokens),
            "killed": len(killed_tokens), "bought": len(bought_tokens)}


def format_smart_wallet_watchlist(config: dict | None = None) -> str:
    """The smart-money wallets the Whale Watcher tracks (config.yaml).
    Empty right now — say so plainly and how to add one."""
    cfg = config if config is not None else load_config()
    wallets = (cfg.get("smart_wallets") or {}).get("watchlist") or []
    lines = ["👀 Smart-money wallets tracked:", ""]
    if not wallets:
        lines.append("(none yet — the watchlist is empty, so the Whale "
                     "Watcher scores 0)")
        lines.append("")
        lines.append("To add one, send the public wallet address in the "
                     "main chat and I'll add it to the desk config. "
                     "(Public addresses only — never a private key.)")
    else:
        for w in wallets:
            lines.append(f"• {w}")
    return "\n".join(lines)


def _make_rug_checker(config: dict | None = None):
    """Build a RugChecker for one-off checks. Lazy import: the heavy
    desk import chain (agents/tools) is only loaded when a token check
    actually runs. The checker is constructed with store=None and
    llm=None — check_mint() never touches the brain or the DB."""
    sys.path.insert(0, str(DESK_DIR))
    from agents.rug_checker import RugChecker
    from tools.dexscreener import DexScreener
    from tools.rugcheck import RugCheck
    from tools.solana import SolanaRPC

    cfg = config if config is not None else load_config()
    chains = cfg.get("chains") or {}
    rpc = SolanaRPC(chains.get("solana_rpc_url",
                              "https://api.mainnet-beta.solana.com"))
    dex = DexScreener(chains.get("dexscreener_api_base",
                                "https://api.dexscreener.com/latest/dex"))
    return RugChecker(config=cfg, store=None, llm=None, rpc=rpc, dex=dex,
                      rugcheck=RugCheck(),
                      rules_path=str(DESK_DIR / "rules" / "AGENTS.md"))


def check_token(address: str, checker=None, config: dict | None = None) -> str:
    """Live Rug Checker verdict for one mint, in plain text. Fail
    closed: an unverifiable token is reported as unverifiable, never
    given a made-up verdict. Nothing is bought or sold, nothing is
    written to the desk DB."""
    address = (address or "").strip()
    if not validate_mint_address(address):
        return ("That doesn't look like a Solana mint address — 32–44 "
                "base58 characters, no spaces. Paste the token's mint "
                "address (from DexScreener or RugCheck), or send "
                "\"cancel\" to go back.")
    cfg = config if config is not None else load_config()
    trading = cfg.get("trading") or {}
    try:
        rc = checker if checker is not None else _make_rug_checker(cfg)
        report = rc.check_mint(address)
    except Exception as exc:
        logger.warning("token check failed for %s: %s", address, exc)
        return ("Couldn't check that token right now — the safety lookup "
                "failed. Nothing was bought or sold; try again later.")
    if report is None:
        return (
            f"🔍 {address[:8]}…{address[-4:]} — COULD NOT VERIFY\n\n"
            "The safety tools returned no report for this mint, so I fail "
            "closed: treat it as unsafe. It may be too new to be indexed, "
            "or the lookup failed.\n\n"
            "No verdict given — nothing was bought or sold."
        )
    d = report.get("details") or {}
    symbol = report.get("token") or address
    status = report.get("status", "DEAD")
    icon = "✅" if status == "CLEAN" else "🛑"
    lines = [f"🔍 Token check — {symbol}", address, "",
             f"{icon} {status} — risk score {report.get('risk_score', '?')}/100",
             ""]
    lp_pct = d.get("lp_locked_pct")
    if d.get("lp_locked"):
        lines.append(f"• LP locked: yes"
                     + (f" ({lp_pct:.0f}% of LP locked)" if lp_pct is not None else ""))
    elif lp_pct is not None:
        lines.append(f"• LP locked: NO — only {lp_pct:.0f}% locked")
    else:
        lines.append("• LP locked: couldn't verify")
    top = d.get("top_holder_pct")
    limit = trading.get("max_top_holder_pct", 0.20)
    if top is not None:
        lines.append(f"• Top holder: {top:.1%} of supply (limit {limit:.0%})")
    else:
        lines.append("• Top holder: no holder data")
    liq = d.get("liquidity_usd")
    min_liq = trading.get("min_liquidity_usd", 20000)
    if liq is not None:
        lines.append(f"• Liquidity: ${liq:,.0f} (minimum ${min_liq:,.0f})")
    else:
        lines.append("• Liquidity: no data")
    lines.append("• Mint authority: "
                 + ("renounced" if d.get("mint_renounced") else "NOT renounced"))
    lines.append("• Freeze authority: "
                 + ("renounced" if d.get("freeze_renounced") else "PRESENT — holders can be frozen"))
    rc_score = d.get("rugcheck_score")
    if rc_score is not None:
        lines.append(f"• RugCheck score: {rc_score:.0f}/100")
    reasons = report.get("reasons") or []
    if reasons:
        lines.append("")
        lines.append("Why: " + "; ".join(reasons))
    lines.append("")
    lines.append("Safety check only — nothing was bought or sold.")
    return "\n".join(lines)


def format_wallet(config: dict | None = None, rpc=None) -> str:
    """Hot wallet address, live SOL balance, execution mode, and how to
    fund it. Read-only: the bot cannot enable live trading, arm the
    desk, or move funds — that step stays in the main chat."""
    cfg = config if config is not None else load_config()
    mode = execution_mode_label(cfg)
    if rpc is None:
        sys.path.insert(0, str(DESK_DIR))
        from tools.solana import SolanaRPC
        chains = cfg.get("chains") or {}
        rpc = SolanaRPC(chains.get("solana_rpc_url",
                                  "https://api.mainnet-beta.solana.com"))
    try:
        ok, lamports = rpc.get_balance(HOT_WALLET_ADDRESS)
    except Exception as exc:
        logger.warning("wallet balance lookup failed: %s", exc)
        ok, lamports = False, None
    if ok and lamports is not None:
        balance = f"{lamports / LAMPORTS_PER_SOL:.4f} SOL"
    else:
        balance = "unknown right now (RPC lookup failed)"
    lines = [
        "👛 Wallet & funding",
        "",
        "Tap the address to copy it:",
        f"`{HOT_WALLET_ADDRESS}`",
        f"Balance: {balance}",
        f"Execution mode: {mode}",
        "",
        "To fund it, send SOL to that address on Solana mainnet — a "
        "plain transfer, no swap routing.",
        "",
        "🔑 My wallet key (button below) shows your private key so you "
        "can import this wallet into Phantom and withdraw. Only you "
        "can see it here. Step-by-step guide is in ❓ Help.",
        "",
        "This bot cannot enable live trading, arm the desk, or move "
        "funds — that step stays in the main chat.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------- wallet key export
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def base58_encode(data: bytes) -> str:
    """Base58-encode bytes (Bitcoin alphabet, as Solana/Phantom use).
    Hand-rolled: the venv has no base58 package and this is 10 lines."""
    if not data:
        return ""
    zeros = len(data) - len(data.lstrip(b"\x00"))
    n = int.from_bytes(data, "big")
    chars = []
    while n > 0:
        n, r = divmod(n, 58)
        chars.append(_B58_ALPHABET[r])
    return "1" * zeros + "".join(reversed(chars))


def wallet_key_file_path(config: dict | None = None) -> Path:
    """Where the hot-wallet key file lives: env override first, then
    config.yaml execution.wallet_key_file, then the default. Same
    resolution as tools/real_trade.py."""
    env = os.environ.get("MEMECOIN_SOLANA_KEY_FILE", "").strip()
    if env:
        return Path(env).expanduser()
    cfg = config if config is not None else load_config()
    ex = cfg.get("execution") or {}
    return Path(ex.get("wallet_key_file",
                       "~/.config/memecoin-desk/solana-key.json")).expanduser()


def read_wallet_key_base58(config: dict | None = None,
                           key_file: Path | None = None) -> str:
    """The hot wallet's private key as a base58 string (the format
    Phantom's 'Import Private Key' accepts), read from the key file
    AT REVEAL TIME ONLY.

    Fail closed: raises ValueError unless the file holds exactly the
    64-byte Solana CLI keypair AND its public key matches
    HOT_WALLET_ADDRESS — the bot must never show a wrong key.
    The caller must never log or store the return value."""
    path = key_file or wallet_key_file_path(config)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    secret = bytes(raw)
    if len(secret) != 64:
        raise ValueError(f"key file holds {len(secret)} bytes, expected 64")
    from solders.keypair import Keypair
    pubkey = str(Keypair.from_bytes(secret).pubkey())
    if pubkey != HOT_WALLET_ADDRESS:
        raise ValueError("key file does not match the hot wallet address")
    return base58_encode(secret)


def read_ink_key_hex(key_file: Path | None = None) -> str:
    """Ink hot wallet private key (0x + 64 hex), read AT REVEAL TIME ONLY.

    Fail closed: raises ValueError unless the file holds a valid
    secp256k1 key whose derived address matches INK_WALLET_ADDRESS.
    Caller must never log or store the return value."""
    path = key_file or Path("~/.config/memecoin-desk/ink-key.txt").expanduser()
    raw = path.read_text(encoding="utf-8").strip()
    body = raw[2:] if raw.lower().startswith("0x") else raw
    if not re.fullmatch(r"[0-9a-fA-F]{64}", body):
        raise ValueError("ink key file does not hold a 32-byte hex key")
    if str(DESK_DIR) not in sys.path:
        sys.path.insert(0, str(DESK_DIR))
    from ink_trader.eth import privkey_to_address
    if privkey_to_address(body).lower() != INK_WALLET_ADDRESS.lower():
        raise ValueError("ink key file does not match the Ink wallet address")
    return "0x" + body.lower()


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
    lines.append(f"Mode: {execution_mode_label()}")
    today = today_scan_summary()
    lines.append(f"Today (UTC): scanned {today['scanned']}, "
                 f"Rug Checker killed {today['killed']}, "
                 f"Sniper bought {today['bought']}.")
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
