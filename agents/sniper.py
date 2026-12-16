"""Sniper (11:00) — buy ONLY on vetted tokens.

Gates, in order (any failure -> SKIP, never BUY):
  1. Rug Checker report for this token, TODAY, must exist and be CLEAN.
     The Sniper re-reads the stored report immediately before buying —
     it never trusts a stale or passed-along verdict.
  2. Whale Watcher score >= config min_whale_score.
  3. A live price must be available (Jupiter or DexScreener).
  4. Size is capped at config max_position_size_usd (hard cap, enforced
     again inside the trader).
  5. No duplicate position; max open positions respected.

A BUY executes through the configured trader: PaperTrader by default,
or RealTrader (Jupiter swaps on Solana) when execution.enabled is set
in config.yaml. RealTrader re-checks the veto itself before any live
buy. With execution off, nothing ever touches the chain.
"""
from __future__ import annotations

import logging

from agents.base import AgentBase, utc_now
from agents.schemas import validate_sniper
from tools.jupiter import JupiterPrice
from tools.paper_trade import PaperTrader

logger = logging.getLogger(__name__)

ROLE = (
    "Execute a paper buy ONLY if every gate passes: Rug Checker CLEAN today, "
    "Whale Watcher score at or above the threshold, and a live price. "
    "If anything is missing or fails, SKIP. Never chase, never exceed the cap."
)


class Sniper(AgentBase):
    name = "sniper"
    validator = staticmethod(validate_sniper)

    def __init__(self, config, store, llm, trader: PaperTrader,
                 prices: JupiterPrice, rules_path=None):
        super().__init__(config, store, llm, rules_path)
        self.trader = trader
        self.prices = prices

    def run(self, payload: dict) -> dict:
        token = payload.get("token", "")
        address = payload.get("address", "")
        symbol = payload.get("symbol", token)
        whale_score = payload.get("whale_score", 0)
        date = payload.get("date") or utc_now()[:10]
        cfg = self.config["trading"]

        def skip(reason: str) -> dict:
            out = {"token": token, "action": "SKIP", "size_usd": 0.0,
                   "tx": "", "price": 0.0, "reason": reason}
            self.log_decision(token, "SKIP", reason)
            return out

        # Gate 1 — re-check the Rug Checker verdict stored TODAY, looked
        # up by mint ADDRESS, not symbol: two different mints can share
        # a symbol, and a symbol lookup could return the wrong verdict.
        report = self.store.get_rug_report(address or token, date)
        if report is None:
            return skip("no Rug Checker report for today; refusing to buy")
        if report.get("status") != "CLEAN":
            return skip(f"Rug Checker veto: status={report.get('status')} "
                        f"(risk_score={report.get('risk_score')}) — pipeline stopped")

        # Gate 2 — smart-money interest.
        if whale_score < cfg["min_whale_score"]:
            return skip(f"whale score {whale_score} below minimum {cfg['min_whale_score']}")

        # Gate 3 — live price (mock price allowed only in demo mode).
        price = payload.get("mock_price")
        if price is None:
            ok, price = self.prices.get_price(address)
            if not ok or not price:
                return skip("no live price available; refusing to buy")

        size = float(cfg["max_position_size_usd"])
        candidate = {"token": token, "action": "BUY", "size_usd": size,
                     "tx": "", "price": float(price),
                     "reason": f"rug CLEAN, whale score {whale_score}, price ${price}"}
        brain = self.ask_brain(ROLE, {"token": token, "rug": report,
                                       "whale_score": whale_score,
                                       "candidate": candidate})
        out = self.merge_with_candidate(candidate, brain)
        ok_v, errors = self.validate(out)
        if not ok_v or out.get("action") != "BUY":
            return skip(f"output invalid or not a BUY ({errors}); fail closed")

        # Execute. The trader re-enforces the cap (paper) or the full live
        # gate set (real execution, including a veto re-check).
        result = self.trader.execute_buy(token, symbol, address,
                                         float(price), size, out["reason"])
        if not result.get("ok"):
            return skip(f"trade rejected: {result.get('error')}")
        out["tx"] = result["tx"]
        mode = result.get("mode", "paper")
        self.log_decision(token, "BUY",
                          f"{mode} buy ${size} @ ${price} tx={result['tx']}")
        return out
