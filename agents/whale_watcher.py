"""Whale Watcher (09:00) — are known smart wallets already in?

Reads the shared smart-wallet watchlist (public addresses from
config.yaml) and checks, via Solana RPC, whether each holds the token.
Score is computed by the tracker (see tools/smart_wallets.py).

Demo mode: pass {"mock_whales": [...]} and the watcher uses them.
"""
from __future__ import annotations

import logging

from agents.base import AgentBase, utc_now
from agents.schemas import validate_whale_watcher
from tools.smart_wallets import SmartWalletTracker

logger = logging.getLogger(__name__)

ROLE = (
    "Check whether known smart-money wallets are already holding this token. "
    "Report only what the tools show. If the watchlist is empty, say so — "
    "do not pretend smart money was checked."
)


class WhaleWatcher(AgentBase):
    name = "whale_watcher"
    validator = staticmethod(validate_whale_watcher)

    def __init__(self, config, store, llm, tracker: SmartWalletTracker, rules_path=None):
        super().__init__(config, store, llm, rules_path)
        self.tracker = tracker

    def run(self, payload: dict) -> dict:
        token = payload.get("token", "")
        address = payload.get("address", "")
        mock = payload.get("mock_whales")
        if mock is not None:
            total = sum(w.get("size_usd", 0) for w in mock)
            score = min(8, 2 * len(mock)) + (2 if total > 10_000 else 0)
            candidate = {
                "token": token,
                "smart_wallets_in": mock,
                "score": score,
            }
            source = "mock"
        else:
            result = self.tracker.check_token(address, token)
            candidate = {
                "token": token,
                "smart_wallets_in": [
                    {"wallet": w["wallet"], "size_usd": w["size_usd"],
                     "entry_time": w["entry_time"]}
                    for w in result["smart_wallets_in"]
                ],
                "score": int(result["score"]),
            }
            source = "live"
        brain = self.ask_brain(ROLE, {"token": token, "candidate": candidate,
                                       "source": source})
        out = self.merge_with_candidate(candidate, brain)
        ok_v, errors = self.validate(out)
        if not ok_v:
            self.log_decision(token, "SKIP", f"output failed validation ({errors}); fail closed")
            return {"token": token, "smart_wallets_in": [], "score": 0}
        self.log_decision(token, f"score={out['score']}",
                          f"{len(out['smart_wallets_in'])} smart wallets in (source={source})")
        return out
