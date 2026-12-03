"""Risk Manager (13:00 + ongoing) — monitor open positions.

Rules (all in code, from config):
  - Take 50% off at 3x (once per position — tracked by remaining_usd).
  - Remainder rides with a trailing stop: exit if price falls 20% from
    the position's peak AFTER a partial has been taken.
  - Hard cut: exit fully if price falls 50% from entry.
  - HOLD otherwise.

Executes sells through the configured trader (PaperTrader by default,
RealTrader when execution.enabled). If a price feed fails for
a position, the action is HOLD with a reason — never an exit on missing
data (an exit on a stale price could be wrong in either direction, and
the next run re-checks).

Demo mode: pass {"mock_prices": {token: price}} and the manager uses
those instead of the live feed.
"""
from __future__ import annotations

import logging

from agents.base import AgentBase, utc_now
from agents.schemas import validate_risk_manager
from tools.jupiter import JupiterPrice
from tools.paper_trade import PaperTrader

logger = logging.getLogger(__name__)

ROLE = (
    "Monitor open paper positions. Take 50% off at 3x, trail the rest, "
    "cut losers at -50%. If a price is unavailable, HOLD and say so — "
    "never act on missing data."
)


class RiskManager(AgentBase):
    name = "risk_manager"
    validator = staticmethod(validate_risk_manager)

    def __init__(self, config, store, llm, trader: PaperTrader,
                 prices: JupiterPrice, rules_path=None):
        super().__init__(config, store, llm, rules_path)
        self.trader = trader
        self.prices = prices

    def run(self, payload: dict) -> dict:
        cfg = self.config["trading"]
        mock_prices: dict = payload.get("mock_prices") or {}
        positions = self.store.get_open_positions()
        decisions: list[dict] = []

        for pos in positions:
            token = pos["token"]
            entry = float(pos["entry_price"])
            peak = float(pos["peak_price"])
            partial_taken = (
                float(pos.get("remaining_qty") or 0) < float(pos.get("quantity") or 0)
                if pos.get("quantity") else
                float(pos["remaining_usd"]) < float(pos["size_usd"])
            )

            if token in mock_prices:
                price = float(mock_prices[token])
                price_ok = True
            else:
                ok, p = self.prices.get_price(pos["address"])
                price, price_ok = (float(p), True) if ok and p else (0.0, False)

            if not price_ok:
                decisions.append({"token": token, "entry": entry, "current": 0.0,
                                  "pnl_pct": 0.0, "action": "HOLD",
                                  "reason": "price feed unavailable; holding"})
                self.log_decision(token, "HOLD", "price feed unavailable")
                continue

            self.store.update_position_price(token, price)
            peak = max(peak, price)
            pnl_pct = (price - entry) / entry * 100.0
            multiple = price / entry

            if multiple >= cfg["take_profit_multiple"] and not partial_taken:
                self.trader.execute_sell(token, price, cfg["take_profit_fraction"],
                                         f"took {cfg['take_profit_fraction']:.0%} at {multiple:.1f}x")
                decisions.append({"token": token, "entry": entry, "current": price,
                                  "pnl_pct": pnl_pct, "action": "TAKE_50",
                                  "reason": f"reached {multiple:.1f}x; took "
                                            f"{cfg['take_profit_fraction']:.0%} off"})
                self.log_decision(token, "TAKE_50", f"{multiple:.1f}x; took 50% off")
            elif price <= entry * (1 - cfg["stop_loss_pct"]):
                self.trader.execute_sell(token, price, 1.0,
                                         f"hard stop: -{cfg['stop_loss_pct']:.0%} from entry")
                decisions.append({"token": token, "entry": entry, "current": price,
                                  "pnl_pct": pnl_pct, "action": "EXIT",
                                  "reason": f"hard stop at -{cfg['stop_loss_pct']:.0%}"})
                self.log_decision(token, "EXIT", f"hard stop at {pnl_pct:.1f}%")
            elif partial_taken and price <= peak * (1 - cfg["trailing_stop_pct"]):
                self.trader.execute_sell(token, price, 1.0,
                                         f"trailing stop: -{cfg['trailing_stop_pct']:.0%} from peak ${peak}")
                decisions.append({"token": token, "entry": entry, "current": price,
                                  "pnl_pct": pnl_pct, "action": "EXIT",
                                  "reason": f"trailing stop from peak ${peak}"})
                self.log_decision(token, "EXIT", f"trailing stop from peak ${peak}")
            else:
                decisions.append({"token": token, "entry": entry, "current": price,
                                  "pnl_pct": pnl_pct, "action": "HOLD",
                                  "reason": f"{multiple:.2f}x; within rules"})
                self.log_decision(token, "HOLD", f"{multiple:.2f}x; within rules")

        candidate = {"positions": decisions}
        brain = self.ask_brain(ROLE, candidate)
        out = self.merge_with_candidate(candidate, brain)
        ok_v, errors = self.validate(out)
        if not ok_v:
            # The sells above already executed from the deterministic
            # candidate; on validation failure return the candidate itself.
            logger.warning("[risk_manager] brain output invalid (%s); using candidate", errors)
            return candidate
        return out
