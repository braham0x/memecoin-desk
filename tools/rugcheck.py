"""RugCheck.xyz tool — free public API, no key required.

Endpoint (public, no auth):
  GET https://api.rugcheck.xyz/v1/tokens/{mint}/report

The report carries, among other things:
  mintAuthority / freezeAuthority (null when renounced)
  topHolders[]  — {address, owner, pct} per holder (pct in percent units)
  knownAccounts — {address: {name, type}} (AMM, LOCKER, CREATOR, ...)
  markets[]     — {pubkey, marketType, mintLP, liquidityA, liquidityB,
                   lp: {lpLocked, lpUnlocked, lpLockedPct, lpBurned, ...}}
  risks[]       — {name, level (warn/danger), score, ...}
  score / score_normalised (0-100, higher = riskier)

Every function returns a report dict, or None on any failure — the
caller must fail closed. Numbers are never invented. No API key exists.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://api.rugcheck.xyz/v1"
TIMEOUT_SECS = 10


def _f(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class RugCheck:
    """Thin client for the RugCheck.xyz public report endpoint."""

    # A market counts as LP-locked when >= 50% of its LP is locked
    # (or the LP is burned). Pump.fun bonding-curve markets report
    # lpLockedPct 100 while the curve is live, so they count too.
    LP_LOCKED_PCT_MIN = 50.0

    # Holder accounts that are protocol infrastructure, not whales: the
    # AMM / bonding-curve pool and locker contracts hold most of the
    # supply by design. They must not count toward concentration.
    EXCLUDED_ACCOUNT_TYPES = frozenset({"AMM", "LOCKER"})

    def __init__(self, base_url: str | None = None, retry_backoff_secs: float = 1.0):
        self.base = (base_url or BASE_URL).rstrip("/")
        self.retry_backoff_secs = retry_backoff_secs

    def get_report(self, mint: str) -> dict | None:
        """Fetch the RugCheck report for a mint, or None on any failure.

        Retries once on 429 / 5xx with a short backoff. A 404 (token not
        indexed yet) or any other non-200 returns None immediately.
        """
        url = f"{self.base}/tokens/{mint}/report"
        for attempt in (1, 2):
            try:
                r = requests.get(url, timeout=TIMEOUT_SECS)
            except requests.RequestException as exc:
                logger.warning("RugCheck request failed (%s)", exc)
                return None
            if r.status_code == 429 or 500 <= r.status_code < 600:
                if attempt == 1:
                    logger.warning("RugCheck HTTP %s; retrying once", r.status_code)
                    time.sleep(self.retry_backoff_secs)
                    continue
                return None
            if r.status_code != 200:
                return None
            try:
                data = r.json()
            except ValueError:
                logger.warning("RugCheck returned non-JSON for %s", mint)
                return None
            return data if isinstance(data, dict) else None
        return None

    # ------------------------------------------------------------ normalised
    @staticmethod
    def summarise(report: dict) -> dict:
        """Normalised, never-invented view of a RugCheck report.

        - mint_authority / freeze_authority: address string or None
          (None = renounced).
        - lp_locked / lp_verifiable: lp_locked is True when any market
          with LP data has lpLockedPct >= 50 or a burned LP.
          lp_verifiable is True only when at least one market actually
          carries LP data — no markets at all means unverifiable.
        - lp_locked_pct: highest lpLockedPct across markets (percent
          units), or None when no market carries LP data.
        - top_holder_pct: largest NON-excluded holder, as a fraction
          of supply (0.20 = 20%). AMM / LOCKER accounts (from
          knownAccounts) and market pool addresses are excluded, so a
          pump.fun bonding curve holding ~97% does not count as a whale.
          None when no holder data survives the exclusion.
        - top_holder_pct_raw: largest holder before exclusion (fraction).
        - risks: names of the risks RugCheck flagged.
        - total_market_liquidity_usd: RugCheck's total market liquidity
          (USD), used ONLY as a fallback when DexScreener has no pair
          for the token — a bonding-curve token DexScreener hasn't
          listed yet still has a real, usually tiny, liquidity figure.
        """
        token = report.get("token") or {}
        mint_authority = report.get("mintAuthority", token.get("mintAuthority"))
        freeze_authority = report.get("freezeAuthority", token.get("freezeAuthority"))

        known = report.get("knownAccounts") or {}
        excluded: set[str] = {
            addr for addr, info in known.items()
            if isinstance(info, dict)
            and info.get("type") in RugCheck.EXCLUDED_ACCOUNT_TYPES
        }
        markets = report.get("markets") or []
        for m in markets:
            if not isinstance(m, dict):
                continue
            for key in ("pubkey", "mintLP", "liquidityA", "liquidityB"):
                if m.get(key):
                    excluded.add(m[key])

        holders = report.get("topHolders") or []
        raw_top: float | None = None
        adjusted_top: float | None = None
        for h in holders:
            if not isinstance(h, dict):
                continue
            pct = _f(h.get("pct"))
            if pct is None:
                continue
            frac = pct / 100.0
            if raw_top is None or frac > raw_top:
                raw_top = frac
            if h.get("address") in excluded or h.get("owner") in excluded:
                continue
            if adjusted_top is None or frac > adjusted_top:
                adjusted_top = frac

        lp_locked = False
        lp_verifiable = False
        lp_locked_pct: float | None = None
        for m in markets:
            if not isinstance(m, dict):
                continue
            lp = m.get("lp")
            if not isinstance(lp, dict):
                continue
            pct = _f(lp.get("lpLockedPct"))
            if pct is None:
                continue
            lp_verifiable = True
            if lp_locked_pct is None or pct > lp_locked_pct:
                lp_locked_pct = pct
            if pct >= RugCheck.LP_LOCKED_PCT_MIN or lp.get("lpBurned"):
                lp_locked = True

        risks = report.get("risks") or []
        danger = sum(1 for r in risks
                     if isinstance(r, dict) and r.get("level") == "danger")
        warn = sum(1 for r in risks
                   if isinstance(r, dict) and r.get("level") == "warn")
        risk_names = [r.get("name") for r in risks
                      if isinstance(r, dict) and r.get("name")]
        risk_points = min(20, 10 * danger + 5 * warn)
        score_norm = _f(report.get("score_normalised"))
        if score_norm is not None and score_norm >= 70:
            risk_points += 10
        elif score_norm is not None and score_norm >= 40:
            risk_points += 5
        risk_points = min(risk_points, 30)

        return {
            "mint_authority": mint_authority,
            "freeze_authority": freeze_authority,
            "lp_locked": lp_locked,
            "lp_verifiable": lp_verifiable,
            "lp_locked_pct": lp_locked_pct,
            "top_holder_pct": adjusted_top,
            "top_holder_pct_raw": raw_top,
            "risks": risk_names,
            "risk_points": risk_points,
            "score": _f(report.get("score")),
            "score_normalised": score_norm,
            "total_market_liquidity_usd": _f(report.get("totalMarketLiquidity")),
        }
