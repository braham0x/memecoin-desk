#!/usr/bin/env python3
"""Memecoin Desk — orchestrator.

Runs the fixed daily schedule, routes JSON between agents, and enforces
the Rug Checker veto (a DEAD verdict stops the pipeline for that token —
no override exists in code).

Usage:
  python main_orchestrator.py status
      Show open positions, P&L, and today's decisions.

  python main_orchestrator.py run --demo-day [--date YYYY-MM-DD]
      Full pipeline on mock data (paper mode). Verifies every handoff
      validates and that the veto path works. Safe to run anywhere.

  python main_orchestrator.py run [--date YYYY-MM-DD]
      Full pipeline on LIVE free APIs (DexScreener / Solana RPC / Jupiter).
      Still paper mode: buys are simulated, no real money moves.

  python main_orchestrator.py run --agent rug_checker --token NAME --address MINT
      Run a single agent (live tools unless --demo-day).

Safety gates at startup:
  - mode.paper must be true and mode.real_execution_enabled must be false
    (legacy flag with no execution path), otherwise the process aborts.
  - Real execution is armed ONLY via config execution.enabled. When it is
    on, Sniper/RiskManager trade through tools.RealTrader (Jupiter swaps
    on Solana); when off, they trade through PaperTrader as before.
    With execution.enabled + dry_run (default), RealTrader quotes and
    logs the would-be trade and never signs or sends anything. Live
    mode (dry_run: false) requires a wallet key file and a funded
    wallet; RealTrader refuses to start without the key file.
  - rules/AGENTS.md must load (each agent loads it again itself).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys

import yaml

# Allow running from the project root without installation.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agents import Analyst, RiskManager, RugChecker, Scout, Sniper, WhaleWatcher  # noqa: E402
from llm.client import BrainClient  # noqa: E402
from state.store import Store  # noqa: E402
from tools import DexScreener, JupiterPrice, PaperTrader, RealTrader, RugCheck, SmartWalletTracker, SolanaRPC  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("orchestrator")

# ---------------------------------------------------------------- demo data
# Mock tokens for --demo-day. One CLEAN winner, one DEAD rug, one CLEAN
# token with no smart money (tests the whale-score gate).
DEMO_LAUNCHES = [
    {"token": "NeonCat", "symbol": "NEON",
     "address": "NEON1111111111111111111111111111111111111111",
     "volume_24h": 850000.0, "price_change_24h": 210.5, "source": "demo-mock"},
    {"token": "RugPull Inu", "symbol": "RUG",
     "address": "RUG11111111111111111111111111111111111111111",
     "volume_24h": 12000.0, "price_change_24h": 940.0, "source": "demo-mock"},
    {"token": "SlowMoon", "symbol": "MOON",
     "address": "MOON1111111111111111111111111111111111111111",
     "volume_24h": 45000.0, "price_change_24h": 35.0, "source": "demo-mock"},
]
DEMO_RUG = {
    "NEON1111111111111111111111111111111111111111": {
        "mint_renounced": True, "freeze_renounced": True,
        "top_holder_pct": 0.08, "deployer_pct": 0.02,
        "liquidity_usd": 120000.0, "lp_locked": True, "lp_verifiable": True},
    "RUG11111111111111111111111111111111111111111": {
        "mint_renounced": False, "freeze_renounced": False,
        "top_holder_pct": 0.45, "deployer_pct": 0.35,
        "liquidity_usd": 8000.0, "lp_locked": False, "lp_verifiable": True},
    "MOON1111111111111111111111111111111111111111": {
        "mint_renounced": True, "freeze_renounced": True,
        "top_holder_pct": 0.12, "deployer_pct": 0.05,
        "liquidity_usd": 30000.0, "lp_locked": True, "lp_verifiable": True},
}
DEMO_WHALES = {
    "NEON1111111111111111111111111111111111111111": [
        {"wallet": "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU",
         "size_usd": 15000.0, "entry_time": "2026-11-30T05:12:00+00:00"},
        {"wallet": "9xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsV",
         "size_usd": 8000.0, "entry_time": "2026-11-30T05:40:00+00:00"},
    ],
    "MOON1111111111111111111111111111111111111111": [],
}
DEMO_PRICES = {
    "NEON1111111111111111111111111111111111111111": 0.0012,
}
DEMO_RISK_PRICES = {
    # NeonCat entry 0.0012 -> 0.00384 is 3.2x: must trigger TAKE_50.
    "NeonCat": 0.00384,
}


class Desk:
    """Wires config, state, tools, brain, and agents together."""

    def __init__(self, config_path: str = "config.yaml"):
        with open(config_path, encoding="utf-8") as f:
            self.config = yaml.safe_load(f)
        self._safety_gate()
        logging.getLogger().setLevel(self.config.get("logging", {}).get("level", "INFO"))
        base = os.path.dirname(os.path.abspath(config_path))
        paths = self.config["paths"]
        db = os.path.join(base, paths["state_db"])
        logs = os.path.join(base, paths["daily_logs_dir"])
        rules = os.path.join(base, paths["rules_file"])
        self.store = Store(db, logs)
        self.llm = BrainClient(self.config)
        rpc = SolanaRPC(self.config["chains"]["solana_rpc_url"])
        dex = DexScreener(self.config["chains"]["dexscreener_api_base"])
        rugcheck = RugCheck()
        prices = JupiterPrice(self.config["chains"]["jupiter_price_api"])
        tracker = SmartWalletTracker(rpc, prices, self.config["smart_wallets"]["watchlist"])
        ex = self.config.get("execution", {}) or {}
        if ex.get("enabled"):
            # Real execution armed. RealTrader raises at construction if
            # live mode is requested without a wallet key file.
            trader = RealTrader(self.store, self.config, rpc, prices)
            self.execution_mode = "dry_run" if trader.dry_run else "LIVE"
            self.real_trader = trader
            logger.warning("EXECUTION %s: %s", self.execution_mode,
                           "dry-run — quotes only, nothing sent to chain"
                           if trader.dry_run else
                           "LIVE TRADING ARMED — real SOL will move")
        else:
            trader = PaperTrader(self.store, self.config)
            self.execution_mode = "paper"
            self.real_trader = None
            logger.info("Safety gate passed: PAPER MODE ONLY, no real execution.")
        kw = {"config": self.config, "store": self.store, "llm": self.llm,
              "rules_path": rules}
        self.scout = Scout(dex=dex, **kw)
        self.rug = RugChecker(rpc=rpc, dex=dex, rugcheck=rugcheck, **kw)
        self.whale = WhaleWatcher(tracker=tracker, **kw)
        self.sniper = Sniper(trader=trader, prices=prices, **kw)
        self.risk = RiskManager(trader=trader, prices=prices, **kw)
        self.analyst = Analyst(**kw)

    def _safety_gate(self) -> None:
        mode = self.config.get("mode", {})
        if not mode.get("paper", True):
            raise SystemExit("ABORT: mode.paper must be true. Real trading is not supported.")
        if mode.get("real_execution_enabled"):
            raise SystemExit("ABORT: mode.real_execution_enabled is a legacy flag with no "
                             "execution path. Use execution.enabled in config.yaml instead.")
        logger.info("Safety gate passed: mode.paper=true, legacy flag off.")

    # ------------------------------------------------------------ full day
    def run_day(self, date: str, demo: bool = False) -> dict:
        """Run the six agents in schedule order, routing JSON between them.

        Returns a dict of every handoff (for logging / verification).
        The Rug Checker veto is enforced here: a DEAD token never reaches
        Whale Watcher or Sniper.
        """
        handoffs: dict = {"date": date, "demo": demo}
        scout_out = self.scout.run({"date": date,
                                    **({"mock_launches": DEMO_LAUNCHES} if demo else {})})
        handoffs["scout"] = scout_out

        rug_reports, clean, whale_scores = {}, [], {}
        for launch in scout_out["launches"]:
            payload = {"token": launch["token"], "address": launch["address"], "date": date}
            if demo:
                payload["mock_rug"] = DEMO_RUG[launch["address"]]
            report = self.rug.run(payload)
            # Handoff dicts are keyed by mint ADDRESS, not symbol: two
            # different mints can share a symbol (e.g. two "Retail"s in
            # one day's scan) and a symbol key would silently merge them.
            rug_reports[launch["address"]] = report
            if report["status"] == "CLEAN":
                clean.append(launch)
            else:
                logger.info("VETO: %s is DEAD (%s) — pipeline stopped for this token",
                            launch["token"], "; ".join(report["reasons"]))
        handoffs["rug_checker"] = rug_reports

        for launch in clean:
            payload = {"token": launch["token"], "address": launch["address"]}
            if demo:
                payload["mock_whales"] = DEMO_WHALES.get(launch["address"], [])
            ww = self.whale.run(payload)
            whale_scores[launch["address"]] = ww
        handoffs["whale_watcher"] = whale_scores

        sniper_outs = {}
        for launch in clean:
            payload = {"token": launch["token"], "symbol": launch["symbol"],
                       "address": launch["address"], "date": date,
                       "whale_score": whale_scores[launch["address"]]["score"]}
            if demo:
                payload["mock_price"] = DEMO_PRICES.get(launch["address"])
            sniper_outs[launch["address"]] = self.sniper.run(payload)
        handoffs["sniper"] = sniper_outs

        risk_payload = {"mock_prices": DEMO_RISK_PRICES} if demo else {}
        handoffs["risk_manager"] = self.risk.run(risk_payload)
        handoffs["analyst"] = self.analyst.run({"date": date})
        return handoffs

    def veto_test(self, date: str) -> bool:
        """Explicit veto-path test: try to buy the DEAD demo token with a
        perfect whale score. Sniper MUST return SKIP. Returns True on pass."""
        dead = DEMO_LAUNCHES[1]
        report = self.rug.run({"token": dead["token"], "address": dead["address"],
                               "date": date, "mock_rug": DEMO_RUG[dead["address"]]})
        assert report["status"] == "DEAD", "demo rug data did not produce DEAD"
        out = self.sniper.run({"token": dead["token"], "symbol": dead["symbol"],
                               "address": dead["address"], "date": date,
                               "whale_score": 10, "mock_price": 0.001})
        passed = out["action"] == "SKIP"
        logger.info("VETO TEST: Sniper on DEAD token %s -> %s (%s)",
                    dead["token"], out["action"], "PASS" if passed else "FAIL")
        return passed


def cmd_status(desk: Desk, date: str) -> None:
    positions = desk.store.get_open_positions()
    pnl = desk.store.realised_pnl_usd()
    decisions = desk.store.decisions_for_day(date)
    mode = getattr(desk, "execution_mode", "paper")
    print(f"\n=== Memecoin Desk — {date} (mode: {mode}) ===")
    if getattr(desk, "real_trader", None) is not None:
        addr = desk.real_trader.get_wallet_address()
        bal = desk.real_trader.wallet_balance_sol()
        print(f"Wallet: {addr or '(no key file)'}"
              + (f" — balance {bal:.4f} SOL" if bal is not None else " — balance unknown"))
    print(f"Realised P&L (all time): ${pnl:,.2f}")
    print(f"\nOpen positions ({len(positions)}):")
    if not positions:
        print("  (none)")
    for p in positions:
        print(f"  {p['symbol']} {p['token']}: entry ${p['entry_price']} "
              f"size ${p['size_usd']:.0f} remaining ${p['remaining_usd']:.0f} "
              f"peak ${p['peak_price']} opened {p['opened_at'][:10]}")
    print(f"\nDecisions today ({len(decisions)}):")
    for d in decisions[-20:]:
        print(f"  [{d['ts'][11:19]}] {d['agent']:12s} {d['token']:15s} "
              f"{d['decision']:8s} {d['reasoning']}")
    print()


def main() -> int:
    ap = argparse.ArgumentParser(description="Memecoin Desk orchestrator (paper mode only)")
    ap.add_argument("command", choices=["run", "status"], help="what to do")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--date", default=None, help="UTC date YYYY-MM-DD (default: today)")
    ap.add_argument("--demo-day", action="store_true",
                    help="run the full pipeline on mock data")
    ap.add_argument("--agent", default=None,
                    help="run a single agent (with --demo-day for mock data)")
    ap.add_argument("--token", default=None)
    ap.add_argument("--address", default=None)
    args = ap.parse_args()

    from datetime import datetime, timezone
    date = args.date or datetime.now(timezone.utc).date().isoformat()

    desk = Desk(args.config)
    if args.command == "status":
        cmd_status(desk, date)
        return 0

    if args.agent:
        # Single-agent run (demo payloads when --demo-day).
        payload = {"date": date, "token": args.token or "NeonCat",
                   "address": args.address or DEMO_LAUNCHES[0]["address"]}
        agent = {
            "scout": desk.scout, "rug_checker": desk.rug, "whale_watcher": desk.whale,
            "sniper": desk.sniper, "risk_manager": desk.risk, "analyst": desk.analyst,
        }[args.agent]
        if args.demo_day:
            payload.update({"mock_launches": DEMO_LAUNCHES,
                            "mock_rug": DEMO_RUG.get(payload["address"], {}),
                            "mock_whales": DEMO_WHALES.get(payload["address"], []),
                            "mock_price": DEMO_PRICES.get(payload["address"])})
        print(json.dumps(agent.run(payload), indent=2))
        return 0

    handoffs = desk.run_day(date, demo=args.demo_day)
    print(json.dumps(handoffs, indent=2))
    if args.demo_day:
        veto_ok = desk.veto_test(date)
        # Veto verdict goes to stderr so stdout stays pure JSON.
        print(f"\nVETO TEST: {'PASS — Sniper refused the DEAD token' if veto_ok else 'FAIL'}",
              file=sys.stderr)
        return 0 if veto_ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
