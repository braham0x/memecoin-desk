"""Smart-wallet tracking.

The watchlist is a list of PUBLIC wallet addresses from config.yaml
(`smart_wallets.watchlist`). These are never private keys.

For each watchlist wallet we check, via Solana RPC, whether it currently
holds the token and (from its recent signatures) when it first touched
the token. A wallet that holds the token counts as "in".
"""
from __future__ import annotations

import logging
from typing import Any

from tools.jupiter import JupiterPrice
from tools.solana import SolanaRPC

logger = logging.getLogger(__name__)


class SmartWalletTracker:
    def __init__(self, rpc: SolanaRPC, prices: JupiterPrice, watchlist: list[str]):
        self.rpc = rpc
        self.prices = prices
        self.watchlist = watchlist

    def check_token(self, mint: str, symbol: str = "") -> dict:
        """Return {"token", "smart_wallets_in": [...], "score": 0-10}.

        Score rule (transparent, in code):
          +2 per smart wallet holding the token (cap 8)
          +2 if total smart-money size > $10,000
        An empty watchlist yields score 0 with an explicit note — the
        agent must not pretend smart money was checked when it was not.
        """
        if not self.watchlist:
            return {
                "token": symbol or mint,
                "smart_wallets_in": [],
                "score": 0,
                "note": "smart-wallet watchlist is empty; no smart-money check performed",
            }
        ok_price, price = self.prices.get_price(mint)
        price = price if ok_price else None
        found: list[dict] = []
        for wallet in self.watchlist:
            ok, amount = self.rpc.wallet_holds_token(wallet, mint)
            if not ok:
                logger.warning("could not read holdings for wallet %s", wallet)
                continue
            if amount and amount > 0:
                size_usd = (amount * price) if price is not None else None
                entry_time = self._first_touch_time(wallet)
                found.append({
                    "wallet": wallet,
                    "size_usd": size_usd if size_usd is not None else 0.0,
                    "entry_time": entry_time or "",
                    "size_known": size_usd is not None,
                })
        total = sum(w["size_usd"] for w in found if w.get("size_known"))
        score = min(8, 2 * len(found)) + (2 if total > 10_000 else 0)
        return {
            "token": symbol or mint,
            "smart_wallets_in": found,
            "score": score,
            "total_smart_usd": total,
            "price_known": price is not None,
        }

    def _first_touch_time(self, wallet: str) -> str | None:
        """Block time of the wallet's oldest recent signature (best-effort).
        Returns None when the RPC gives nothing — never guessed."""
        ok, sigs = self.rpc.recent_signatures(wallet, limit=100)
        if not ok or not sigs:
            return None
        times = [s.get("blockTime") for s in sigs if s.get("blockTime")]
        if not times:
            return None
        import datetime
        return datetime.datetime.fromtimestamp(min(times), tz=datetime.timezone.utc).isoformat()
