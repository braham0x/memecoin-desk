"""Analyst (midnight) — review the day, write tomorrow's watchlist.

Reads the day's decision log + trades from the shared store and produces:
  - a structured daily report (trades, wins, losses, realised P&L)
  - next day's watchlist (CLEAN-but-unbought tokens, top by volume)
  - rule-tweak suggestions (text only — suggestions are NEVER auto-applied;
    a human edits config.yaml / rules/AGENTS.md)

Wins/losses are computed from closed trades: for each token with a SELL
or TAKE_50 trade today, compare the sell price to the token's BUY price.
If the data needed for that comparison is missing, the token is counted
in neither column and the report says so.
"""
from __future__ import annotations

import json
import logging
import os

from agents.base import AgentBase, utc_now
from agents.schemas import validate_analyst

logger = logging.getLogger(__name__)

ROLE = (
    "Review the full day from the decision log and trade log. Write a "
    "factual summary, count wins and losses only where the data supports "
    "it, build tomorrow's watchlist from tokens that passed Rug Checker "
    "but were not bought, and suggest rule tweaks. Suggestions are text "
    "only — you never change the rules yourself."
)


class Analyst(AgentBase):
    name = "analyst"
    validator = staticmethod(validate_analyst)

    def run(self, payload: dict) -> dict:
        date = payload.get("date") or utc_now()[:10]
        decisions = self.store.decisions_for_day(date)
        trades = self.store.trades_for_day(date)
        pnl = self.store.realised_pnl_usd(date)

        # Wins / losses from closed trades (sell price vs buy price).
        buys: dict[str, float] = {}
        for t in trades:
            if t["side"] == "BUY":
                buys[t["token"]] = float(t["price"])
        wins = losses = 0
        unclassified = 0
        for t in trades:
            if t["side"] in ("SELL", "TAKE_50"):
                buy_price = buys.get(t["token"])
                if buy_price is None:
                    unclassified += 1
                elif float(t["price"]) > buy_price:
                    wins += 1
                elif float(t["price"]) < buy_price:
                    losses += 1
        n_trades = len([t for t in trades if t["side"] == "BUY"])

        # Watchlist: CLEAN tokens that were scouted but never bought.
        # Deduped by mint ADDRESS, not symbol: two mints can share a symbol.
        bought = {t["token"] for t in trades if t["side"] == "BUY"}
        watchlist: list[dict] = []
        seen: set[str] = set()
        for d in decisions:
            extra = json.loads(d.get("extra_json") or "{}")
            if d["agent"] == "rug_checker" and d["decision"] == "CLEAN":
                tok = d["token"]
                addr = extra.get("address", "") or tok
                if tok not in bought and addr not in seen:
                    seen.add(addr)
                    watchlist.append({"token": tok, "address": extra.get("address", ""),
                                      "reason": "passed Rug Checker; not bought today"})
        watchlist = watchlist[:10]

        tweaks: list[str] = []
        if n_trades == 0:
            tweaks.append("No buys today: review whether min_whale_score or "
                          "strict_lp_lock is filtering everything out.")
        if losses > wins and (wins + losses) > 0:
            tweaks.append("More losers than winners: consider a tighter stop-loss "
                          "or a higher liquidity minimum.")
        if unclassified:
            tweaks.append(f"{unclassified} sell(s) could not be matched to a buy; "
                          "check trade-log completeness.")

        summary = (
            f"{date}: {n_trades} paper buys, {wins} winning exits, {losses} losing exits, "
            f"realised P&L ${pnl:,.2f} (paper). {len(decisions)} decisions logged. "
            f"{len(watchlist)} tokens on tomorrow's watchlist."
        )
        candidate = {
            "date": date,
            "summary": summary,
            "trades": n_trades,
            "wins": wins,
            "losses": losses,
            "total_pnl_usd": round(pnl, 2),
            "watchlist": watchlist,
            "rule_tweaks": tweaks,
        }
        brain = self.ask_brain(ROLE, candidate)
        out = self.merge_with_candidate(candidate, brain)
        ok_v, errors = self.validate(out)
        if not ok_v:
            logger.warning("[analyst] brain output invalid (%s); using candidate", errors)
            out = candidate
        self.log_decision("analyst", "REPORT", summary)
        # Persist the daily summary as a standalone file, too.
        path = os.path.join(self.store.logs_dir, f"{date}-summary.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
        return out
