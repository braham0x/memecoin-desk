#!/usr/bin/env python3
"""Live paper re-check of the Dec 7, 2026 rug-check kills, using the
new RugCheck.xyz wiring. No trades, no writes to the real desk.db —
the Rug Checker runs against a throwaway store with a mock brain
(verdicts are deterministic in code anyway).

Usage:
  .venv/bin/python scripts/recheck_rugcheck.py

The four Dec 7 tokens whose mint addresses survived in the logs are
re-checked directly. The other six were logged under their DexScreener
description text (the pre-fix Scout bug), so their mints are recovered
from the current DexScreener latest-profiles feed by matching the
description; any that cannot be recovered are reported as such.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml

from agents.rug_checker import RugChecker
from llm.client import BrainClient
from state.store import Store
from tools.dexscreener import DexScreener
from tools.rugcheck import RugCheck

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATE = "2026-12-07"

# Mint addresses that survived in the Dec 7 logs (token field == mint).
KNOWN_MINTS = [
    "uozPcWrmizeSxfid9MFy2c397uP7x2QzPz8p29apump",
    "Bcy8NLu22i2HKtfSqD3f8Bez2zLCEKVBMkzB4t9qpump",
    "9e3mYNHGRyAkY32n5zN4DEHGHnKMGeRnYWkodo9opump",
    "6sqbUWRHPWTDcNoyd21iL3YQLUt8o2dNprhRx1Sdpump",
]

# Description-named Dec 7 tokens (Scout bug logged the description as the
# token name, so the mint was not stored). Recovered via the DexScreener
# latest-profiles feed, matched on the description text.
DESCRIPTION_TOKENS = [
    "ECHO is a fully onchain order book on Elysium (Hyperliquid's layer 2) that mirrors Hyperliquid's HIP-4 outcome markets. Every outcome Hyperliquid lists is a market on ECHO under the same id: BTC price levels, football, NBA, NFL, rate decisions. Bids, asks, fills and cancels are transactions; one Yes share plus one No share is always backed by 1 USDC held by the contract. Results cross from Hyperliquid through a bonded oracle with a two-hour challenge window. Two contracts, no owner, no pause, no upgrade. Taker fee: 1% of the cheaper side; makers pay nothing. $ECHO is the token of the book.",
    "Super intelligence is the new term for Al",
    "Satoshi never left. He put on the hoodie.",
    "Wallah habibi, I came for one falafel and now I own the whole BSC.",
    "The first quantum crypto casino.",
    "The goodest dog in the Bitcoin neighborhood just found a home on Solana. Big paws, orange coin, and absolutely no idea what a sell button is.",
]


def recover_mints(dex: DexScreener) -> dict[str, str]:
    """Match the description-named tokens against the latest-profiles feed.

    Returns {description: mint} for every token still in the feed.
    """
    ok, profiles = dex.latest_profiles()
    found: dict[str, str] = {}
    if not ok:
        print("latest-profiles feed unavailable; cannot recover description tokens")
        return found
    by_desc = {p.get("description"): p.get("tokenAddress")
               for p in profiles if p.get("description") and p.get("tokenAddress")}
    for desc in DESCRIPTION_TOKENS:
        mint = by_desc.get(desc)
        if mint:
            found[desc] = mint
            continue
        # Fallback: match on the first 60 characters.
        for d, m in by_desc.items():
            if d[:60] == desc[:60]:
                found[desc] = m
                break
    return found


def main() -> int:
    with open(os.path.join(PROJECT, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["brain"]["mock_mode"] = True  # verdicts are code-determined; no LLM calls
    tmp = tempfile.mkdtemp()
    cfg["paths"]["state_db"] = os.path.join(tmp, "recheck.db")
    cfg["paths"]["daily_logs_dir"] = os.path.join(tmp, "logs")

    store = Store(cfg["paths"]["state_db"], cfg["paths"]["daily_logs_dir"])
    llm = BrainClient(cfg)
    dex = DexScreener(cfg["chains"]["dexscreener_api_base"])
    rug = RugChecker(config=cfg, store=store, llm=llm, rpc=None, dex=dex,
                     rugcheck=RugCheck(), rules_path=os.path.join(PROJECT, "rules", "AGENTS.md"))

    recovered = recover_mints(dex)
    targets = [(m, m) for m in KNOWN_MINTS]
    for desc, mint in recovered.items():
        targets.append((desc[:40] + "...", mint))
    for desc in DESCRIPTION_TOKENS:
        if desc not in recovered:
            print(f"NOT RECOVERED (no longer in latest-profiles feed): {desc[:60]}...")

    results = []
    for name, mint in targets:
        out = rug.run({"token": name, "address": mint, "date": DATE})
        d = out["details"]
        row = {
            "token": name,
            "mint": mint,
            "status": out["status"],
            "risk_score": out["risk_score"],
            "reasons": out["reasons"],
            "mint_renounced": d["mint_renounced"],
            "lp_locked": d["lp_locked"],
            "lp_locked_pct": d.get("lp_locked_pct"),
            "top_holder_pct": d["top_holder_pct"],
            "top_holder_pct_raw": d.get("top_holder_pct_raw"),
            "rugcheck_score": d.get("rugcheck_score"),
        }
        results.append(row)
        print(f"{out['status']:5s} score={out['risk_score']:3d} "
              f"lp_locked={d['lp_locked']} lp_pct={d.get('lp_locked_pct')} "
              f"top={d['top_holder_pct']:.3f} raw_top={d.get('top_holder_pct_raw')} "
              f"rc_score={d.get('rugcheck_score')} | {name} | {'; '.join(out['reasons'])}")

    out_path = os.path.join(PROJECT, "state", "logs", f"rugcheck-recheck-{DATE}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"date": DATE, "results": results}, f, indent=2)
    print(f"\nWrote {out_path}")
    print(f"CLEAN: {sum(1 for r in results if r['status'] == 'CLEAN')} / "
          f"{len(results)} re-checked")
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
