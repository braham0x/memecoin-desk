"""Rug Checker (07:00) — MOST IMPORTANT. Absolute veto.

Paranoid safety check. Checks, all from tools / code (never guessed):
  - mint authority renounced (SPL mint account decode)
  - freeze authority present (a freeze authority is a trap door)
  - LP lock status (verifiable only via a locker check; unverifiable
    fails closed in strict mode)
  - top holder concentration + deployer concentration (on-chain, computed)
  - liquidity depth (DexScreener pair data)
  - honeypot indicators (freeze authority, mint authority, extreme
    concentration, near-zero liquidity)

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
                 rules_path=None):
        super().__init__(config, store, llm, rules_path)
        self.rpc = rpc
        self.dex = dex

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
                self.store.save_rug_report(token, date, report)
                self.log_decision(token, "DEAD", "tool failure; fail closed")
                return report

        score, reasons = self._score(checks)
        status = self._verdict(checks, score)
        report = {
            "token": token,
            "status": status,
            "reasons": reasons,
            "risk_score": score,
            "details": {
                "mint_renounced": checks["mint_renounced"],
                "lp_locked": checks["lp_locked"],
                "top_holder_pct": checks["top_holder_pct"] if checks["top_holder_pct"] is not None else 0.0,
                "deployer_pct": checks["deployer_pct"] if checks["deployer_pct"] is not None else 0.0,
            },
        }
        brain = self.ask_brain(ROLE, {"token": token, "checks": checks,
                                       "candidate": report, "source": source})
        out = self.merge_with_candidate(report, brain)
        ok_v, errors = self.validate(out)
        if not ok_v:
            self.log_decision(token, "DEAD", f"output failed validation ({errors}); fail closed")
            out = self._dead_report(token, date, ["invalid agent output; fail closed"])
        self.store.save_rug_report(token, date, out)
        self.log_decision(token, out["status"],
                          f"risk_score={out['risk_score']} source={source}; "
                          f"{'; '.join(out['reasons']) or 'no issues'}")
        return out

    def _dead_report(self, token: str, date: str, reasons: list[str]) -> dict:
        return {
            "token": token, "status": "DEAD", "reasons": reasons, "risk_score": 100,
            "details": {"mint_renounced": False, "lp_locked": False,
                        "top_holder_pct": 0.0, "deployer_pct": 0.0},
        }

    def _live_checks(self, address: str, deployer: str | None) -> dict | None:
        ok_mint, mint = self.rpc.get_mint_info(address)
        if not ok_mint:
            return None
        ok_hold, hold = self.rpc.holder_analysis(address)
        ok_pairs, pairs = self.dex.token_pairs(address)
        snap = self.dex.pair_snapshot(self.dex.best_solana_pair(pairs)) if ok_pairs and pairs else None
        lp = self.rpc.check_lp_lock(None)  # no LP mint derivable from free APIs
        deployer_pct = None
        if deployer:
            ok_dep, dep = self.rpc.deployer_holding_pct(address, deployer)
            deployer_pct = dep if ok_dep else None
        return {
            "mint_renounced": bool(mint.get("mint_renounced")),
            "freeze_renounced": bool(mint.get("freeze_renounced")),
            "top_holder_pct": hold.get("top_holder_pct") if ok_hold else None,
            "deployer_pct": deployer_pct,
            "liquidity_usd": snap["liquidity_usd"] if snap else None,
            "lp_locked": bool(lp.get("lp_locked")),
            "lp_verifiable": bool(lp.get("verifiable")),
        }
