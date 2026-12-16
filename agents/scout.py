"""Scout (06:00) — find new/overnight climbing memecoins.

Does NOT judge quality. It only collects candidates and hands them on.
Quality judgement belongs to Rug Checker.

Data source (live): DexScreener latest token profiles, enriched with
pair data (volume, price change) for each profile. If the feed fails,
the output is an empty launch list — never fabricated.

Demo mode: pass {"mock_launches": [...]} in the payload and the Scout
returns them verbatim (labelled mock in the log).
"""
from __future__ import annotations

import logging

from agents.base import AgentBase, utc_now
from agents.schemas import validate_scout
from tools.dexscreener import DexScreener

logger = logging.getLogger(__name__)

ROLE = (
    "Find new and overnight-climbing memecoins on Solana. "
    "Do NOT judge quality — that is Rug Checker's job. "
    "Collect token, symbol, address, 24h volume, 24h price change, and source."
)
MAX_LAUNCHES = 10


class Scout(AgentBase):
    name = "scout"
    validator = staticmethod(validate_scout)

    def __init__(self, config, store, llm, dex: DexScreener, rules_path=None):
        super().__init__(config, store, llm, rules_path)
        self.dex = dex

    def run(self, payload: dict) -> dict:
        date = payload.get("date") or utc_now()[:10]
        if payload.get("mock_launches") is not None:
            launches = payload["mock_launches"][:MAX_LAUNCHES]
            self.log_decision("scout", "SCAN",
                              f"demo/mock scan returned {len(launches)} launches")
            return {"date": date, "launches": launches}

        launches: list[dict] = []
        ok, profiles = self.dex.latest_profiles()
        if not ok:
            self.log_decision("scout", "SCAN",
                              "DexScreener latest-profiles feed failed; returning empty list (fail closed)")
            return {"date": date, "launches": []}
        # The profiles feed is multi-chain. Only Solana profiles are
        # usable: EVM addresses (0x...) have no RugCheck report and fail
        # closed in Rug Checker, wasting scan slots. Collect up to
        # MAX_LAUNCHES Solana profiles, skipping the rest.
        skipped = 0
        sol_profiles = []
        for prof in profiles:
            if prof.get("chainId") != "solana":
                skipped += 1
                continue
            sol_profiles.append(prof)
            if len(sol_profiles) >= MAX_LAUNCHES:
                break
        for prof in sol_profiles:
            mint = prof.get("tokenAddress")
            if not mint:
                continue
            ok_pairs, pairs = self.dex.token_pairs(mint)
            snap = None
            if ok_pairs:
                best = self.dex.best_solana_pair(pairs)
                if best:
                    snap = self.dex.pair_snapshot(best)
            launches.append({
                "token": (snap["symbol"] if snap else None) or prof.get("symbol") or prof.get("name") or mint,
                "symbol": snap["symbol"] if snap else (prof.get("symbol") or ""),
                "address": mint,
                "volume_24h": snap["volume_24h"] if snap and snap["volume_24h"] is not None else 0.0,
                "price_change_24h": snap["price_change_24h"] if snap and snap["price_change_24h"] is not None else 0.0,
                "source": "dexscreener:latest-profiles",
            })
        candidate = {"date": date, "launches": launches}
        brain = self.ask_brain(ROLE, candidate)
        out = self.merge_with_candidate(candidate, brain)
        ok_v, errors = self.validate(out)
        if not ok_v:
            self.log_decision("scout", "SCAN", f"output failed validation ({errors}); empty list")
            return {"date": date, "launches": []}
        self.log_decision("scout", "SCAN",
                          f"found {len(launches)} launches"
                          + (f" ({skipped} non-Solana profiles skipped)" if skipped else ""))
        return out
