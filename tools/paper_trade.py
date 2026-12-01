"""Paper-trade execution + position tracking (SIMULATION ONLY).

There is NO real-execution code in this module. `execute_buy` records a
paper trade in SQLite at the current market price and returns a
`PAPER-<uuid>` transaction id. It never signs anything, never touches a
wallet, and never sends a transaction anywhere.

If `config["mode"]["real_execution_enabled"]` is ever True, this module
raises immediately — real execution must live in a separate, audited
signer service and is deliberately absent from this project.
"""
from __future__ import annotations

import logging
import uuid

from state.store import Store

logger = logging.getLogger(__name__)


class PaperTrader:
    def __init__(self, store: Store, config: dict):
        self.store = store
        self.config = config
        if not config["mode"].get("paper", True):
            raise RuntimeError("PaperTrader: paper mode is required; refusing to start")
        if config["mode"].get("real_execution_enabled"):
            raise RuntimeError(
                "PaperTrader: real_execution_enabled is True, but no real-execution "
                "path exists in this project. Aborting."
            )

    def execute_buy(self, token: str, symbol: str, address: str,
                    price: float, size_usd: float, reason: str) -> dict:
        """Simulated buy. Returns {"ok", "tx", "price", "size_usd"}.

        Enforces the hard cap from config before doing anything.
        """
        cap = float(self.config["trading"]["max_position_size_usd"])
        if size_usd > cap:
            return {"ok": False, "error": f"size ${size_usd} exceeds cap ${cap}"}
        if self.store.get_position(token):
            return {"ok": False, "error": f"already holding {token}"}
        if len(self.store.get_open_positions()) >= int(self.config["trading"]["max_open_positions"]):
            return {"ok": False, "error": "max open positions reached"}
        if price is None or price <= 0:
            return {"ok": False, "error": "no valid price; refusing paper buy"}
        tx = f"PAPER-{uuid.uuid4().hex[:16]}"
        self.store.open_position(token, symbol, address, price, size_usd, tx)
        logger.info("PAPER BUY %s %s @ $%s tx=%s (%s)", symbol, token, price, tx, reason)
        return {"ok": True, "tx": tx, "price": price, "size_usd": size_usd}

    def execute_sell(self, token: str, price: float, fraction: float,
                     reason: str) -> dict:
        """Simulated partial or full sell. fraction 1.0 closes the position."""
        pos = self.store.get_position(token)
        if not pos:
            return {"ok": False, "error": f"no open position for {token}"}
        if price is None or price <= 0:
            return {"ok": False, "error": "no valid price; refusing paper sell"}
        if fraction >= 1.0:
            self.store.close_position(token, price, reason)
            logger.info("PAPER SELL (close) %s @ $%s (%s)", token, price, reason)
            return {"ok": True, "action": "EXIT", "price": price}
        realised = self.store.take_partial(token, fraction, price)
        logger.info("PAPER SELL (partial %.0f%%) %s @ $%s realised $%.2f (%s)",
                    fraction * 100, token, price, realised, reason)
        return {"ok": True, "action": "TAKE_50", "price": price, "realised_usd": realised}
