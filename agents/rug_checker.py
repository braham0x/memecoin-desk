"""Rug Checker (07:00) — MOST IMPORTANT. Absolute veto.

Paranoid safety check. Checks, all from tools / code (never guessed):
  - mint authority renounced (RugCheck report: mintAuthority null)
  - freeze authority present (a freeze authority is a trap door)
  - LP lock status (RugCheck report markets[].lp.lpLockedPct >= 50
    or lpBurned counts as locked; pump.fun bonding-curve markets count
    by their lpLockedPct. NO market data at all still fails closed.)
  - top holder concentration + deployer concentration (RugCheck
    topHolders, excluding known AMM / LOCKER accounts and market pool
    addresses — a bonding curve holding ~97% is not a whale)
  - liquidity depth (DexScreener pair data)
  - honeypot indicators (freeze authority, mint authority, extreme
    concentration, near-zero liquidity, RugCheck risks[] / score)

Risk score is computed in code (see _score). Status DEAD if any hard
rule trips or score > config max_risk_score. If DEAD, the orchestrator
stops the pipeline for that token — no override is possible.

Demo mode: pass {"mock_rug": {...}} with the fields below and the
checker uses them verbatim (labelled mock). This is how the veto path
is tested without touching mainnet.
"""
from __future__ import annotations

import logging

from agents.base import AgentBase, utc_now
from agents.schemas import validate_rug_checker
from tools.dexscreener import DexScreener
from tools.rugcheck import RugCheck
from tools.solana import SolanaRPC

logger = logging.getLogger(__name__)

ROLE = (
    "You are a paranoid safety auditor. Your job is to kill bad tokens, "
    "not to find good ones. If anything is unverifiable, mark it DEAD. "
    "You have absolute veto power: a DEAD verdict stops the pipeline."
)


class RugChecker(AgentBase):
    name = "rug_checker"
    validator = staticmethod(validate_rug_checker)

    def __init__(self, config, store, llm, rpc: SolanaRPC, dex: DexScreener,
                 rules_path=None, rugcheck: RugCheck | None = None):
        super().__init__(config, store, llm, rules_path)
        self.rpc = rpc
        self.dex = dex
        # RugCheck is the single source for mint/freeze authority, LP lock
        # and holder concentration. A client may be injected (tests);
        # otherwise a default client is built (no network at construction).
        self.rugcheck = rugcheck if rugcheck is not None else RugCheck()

    # ------------------------------------------------------------- scoring
    def _score(self, checks: dict) -> tuple[int, list[str]]:
        """Deterministic risk score 0-100 + reasons. Pure function of the
        tool results — the LLM never touches these numbers."""
        cfg = self.config["trading"]
        score = 0
        reasons: list[str] = []
        if not checks["mint_renounced"]:
            score += 40
            reasons.append("mint authority NOT renounced")
        if not checks["freeze_renounced"]:
            score += 25
            reasons.append("freeze authority present (holders can be frozen)")
        if checks["top_holder_pct"] is None:
            score += 20
            reasons.append("holder data unavailable")
        elif checks["top_holder_pct"] > cfg["max_top_holder_pct"]:
            score += 20
            reasons.append(f"top holder owns {checks['top_holder_pct']:.1%} "
                           f"(limit {cfg['max_top_holder_pct']:.0%})")
        if checks["deployer_pct"] is not None and checks["deployer_pct"] > cfg["max_deployer_pct"]:
            score += 15
            reasons.append(f"deployer still holds {checks['deployer_pct']:.1%} "
                           f"(limit {cfg['max_deployer_pct']:.0%})")
        if checks["liquidity_usd"] is None:
            score += 15
            reasons.append("liquidity data unavailable")
        elif checks["liquidity_usd"] < cfg["min_liquidity_usd"]:
            score += 20
            reasons.append(f"liquidity ${checks['liquidity_usd']:,.0f} "
                           f"below minimum ${cfg['min_liquidity_usd']:,.0f}")
        if not checks["lp_locked"]:
            if checks["lp_verifiable"]:
                score += 25
                reasons.append("LP is unlocked")
            else:
                reasons.append("LP lock status unverifiable via free APIs")
                if cfg["strict_lp_lock"]:
                    score += 25
        rc_points = checks.get("rugcheck_risk_points") or 0
        if rc_points:
            score += rc_points
            names = checks.get("rugcheck_risk_names") or []
            reasons.append("RugCheck flags: "
                           + (", ".join(names) if names else "risk score elevated")
                           + f" (+{rc_points})")
        return min(score, 100), reasons

    def _verdict(self, checks: dict, score: int) -> str:
        cfg = self.config["trading"]
        hard_dead = (
            not checks["mint_renounced"]
            or (checks["top_holder_pct"] is not None
                and checks["top_holder_pct"] > cfg["max_top_holder_pct"])
            or (checks["liquidity_usd"] is not None
                and checks["liquidity_usd"] < cfg["min_liquidity_usd"])
            or (not checks["lp_locked"] and cfg["strict_lp_lock"])
        )
        if hard_dead or score > cfg["max_risk_score"]:
            return "DEAD"
        return "CLEAN"

    # ------------------------------------------------------------------ run
    def run(self, payload: dict) -> dict:
        token = payload.get("token", "")
        address = payload.get("address", "")
        date = payload.get("date") or utc_now()[:10]
        mock = payload.get("mock_rug")

        if mock is not None:
            checks = {
                "mint_renounced": bool(mock.get("mint_renounced", False)),
                "freeze_renounced": bool(mock.get("freeze_renounced", True)),
                "top_holder_pct": mock.get("top_holder_pct"),
                "deployer_pct": mock.get("deployer_pct"),
                "liquidity_usd": mock.get("liquidity_usd"),
                "lp_locked": bool(mock.get("lp_locked", False)),
                "lp_verifiable": bool(mock.get("lp_verifiable", False)),
            }
            source = "mock"
        else:
            checks = self._live_checks(address, payload.get("deployer_address"))
            source = "live"
            if checks is None:
                # Tool failure: fail closed.
                report = self._dead_report(token, date, ["tool failure: could not verify token"])
                report["address"] = address
                self.store.save_rug_report(token, date, report)
                self.log_decision(token, "DEAD", "tool failure; fail closed",
                                  extra={"address": address})
                return report

        score, reasons = self._score(checks)
        status = self._verdict(checks, score)
        report = {
            "token": token,
            "address": address,
            "status": status,
            "reasons": reasons,
            "risk_score": score,
            "details": {
                "mint_renounced": checks["mint_renounced"],
                "lp_locked": checks["lp_locked"],
                "top_holder_pct": checks["top_holder_pct"] if checks["top_holder_pct"] is not None else 0.0,
                "deployer_pct": checks["deployer_pct"] if checks["deployer_pct"] is not None else 0.0,
                "rugcheck_score": checks.get("rugcheck_score"),
                "lp_locked_pct": checks.get("lp_locked_pct"),
                "top_holder_pct_raw": checks.get("top_holder_pct_raw"),
            },
        }
        brain = self.ask_brain(ROLE, {"token": token, "checks": checks,
                                       "candidate": report, "source": source})
        out = self.merge_with_candidate(report, brain)
        out["address"] = address
        ok_v, errors = self.validate(out)
        if not ok_v:
            self.log_decision(token, "DEAD", f"output failed validation ({errors}); fail closed",
                              extra={"address": address})
            out = self._dead_report(token, date, ["invalid agent output; fail closed"])
            out["address"] = address
        self.store.save_rug_report(token, date, out)
        self.log_decision(token, out["status"],
                          f"risk_score={out['risk_score']} source={source}; "
                          f"{'; '.join(out['reasons']) or 'no issues'}",
                          extra={"address": address})
        return out

    def check_mint(self, address: str) -> dict | None:
        """One-off live check of a mint, without the LLM brain and
        without writing anything to the store. Returns the same report
        shape as run(), or None when the tools could not verify the
        token at all (fail closed). Used by the Telegram bot's
        Check-a-token flow — the bot is read-only, so an ad-hoc check
        must not log decisions or move state."""
        checks = self._live_checks(address, None)
        if checks is None:
            return None
        score, reasons = self._score(checks)
        status = self._verdict(checks, score)
        return {
            "token": checks.get("symbol") or address,
            "address": address,
            "status": status,
            "reasons": reasons,
            "risk_score": score,
            "details": {
                "mint_renounced": checks["mint_renounced"],
                "freeze_renounced": checks["freeze_renounced"],
                "lp_locked": checks["lp_locked"],
                "lp_locked_pct": checks.get("lp_locked_pct"),
                "top_holder_pct": checks["top_holder_pct"] if checks["top_holder_pct"] is not None else 0.0,
                "deployer_pct": checks["deployer_pct"] if checks["deployer_pct"] is not None else 0.0,
                "liquidity_usd": checks["liquidity_usd"],
                "rugcheck_score": checks.get("rugcheck_score"),
                "top_holder_pct_raw": checks.get("top_holder_pct_raw"),
            },
        }

    def _dead_report(self, token: str, date: str, reasons: list[str]) -> dict:
        return {
            "token": token, "status": "DEAD", "reasons": reasons, "risk_score": 100,
            "details": {"mint_renounced": False, "lp_locked": False,
                        "top_holder_pct": 0.0, "deployer_pct": 0.0},
        }

    def _live_checks(self, address: str, deployer: str | None) -> dict | None:
        # RugCheck is the single source for mint/freeze authority, LP lock
        # and holder concentration. If it has no report for this mint (or
        # the request fails), fail closed — never fall back to guessing.
        # Liquidity comes from DexScreener, with RugCheck's
        # totalMarketLiquidity as fallback when DexScreener has no pair
        # (bonding-curve tokens it hasn't listed yet); deployer holding
        # still comes from the RPC, only when a deployer address is supplied.
        report = self.rugcheck.get_report(address) if self.rugcheck else None
        if report is None:
            return None
        rc = RugCheck.summarise(report)
        ok_pairs, pairs = self.dex.token_pairs(address) if self.dex else (False, [])
        snap = self.dex.pair_snapshot(self.dex.best_solana_pair(pairs)) if ok_pairs and pairs else None
        liquidity_usd = snap["liquidity_usd"] if snap else None
        if liquidity_usd is None:
            liquidity_usd = rc["total_market_liquidity_usd"]
        # Display symbol: DexScreener pair first, else RugCheck metadata.
        symbol = snap["symbol"] if snap else None
        if not symbol:
            meta = (report.get("token_extensions") or {}).get("tokenMetadata") or {}
            if isinstance(meta, dict):
                symbol = meta.get("symbol") or None
        deployer_pct = None
        if deployer and self.rpc:
            ok_dep, dep = self.rpc.deployer_holding_pct(address, deployer)
            deployer_pct = dep if ok_dep else None
        return {
            "mint_renounced": rc["mint_authority"] is None,
            "freeze_renounced": rc["freeze_authority"] is None,
            "top_holder_pct": rc["top_holder_pct"],
            "deployer_pct": deployer_pct,
            "liquidity_usd": liquidity_usd,
            "symbol": symbol,
            "lp_locked": rc["lp_locked"],
            "lp_verifiable": rc["lp_verifiable"],
            "lp_locked_pct": rc["lp_locked_pct"],
            "rugcheck_score": rc["score_normalised"],
            "rugcheck_risk_points": rc["risk_points"],
            "rugcheck_risk_names": rc["risks"],
            "top_holder_pct_raw": rc["top_holder_pct_raw"],
        }
