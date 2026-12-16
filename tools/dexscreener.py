"""DexScreener tool — free API, no key required.

Endpoints used (all public, no auth):
  GET /latest/dex/search?q=<query>          pairs matching a query
  GET /latest/dex/tokens/<address>          all pairs for a token mint
  GET /token-profiles/latest/v1             latest token profiles (new launches)

Every function returns (ok, payload) — on any failure ok=False and the
caller must fail closed. Numbers are never invented.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)
TIMEOUT = 15


class DexScreener:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _get(self, path: str) -> tuple[bool, Any]:
        return self._get_absolute(f"{self.base}{path}")

    def _get_absolute(self, url: str) -> tuple[bool, Any]:
        try:
            r = requests.get(url, timeout=TIMEOUT)
            if r.status_code == 429:
                logger.warning("DexScreener rate-limited; backing off")
                time.sleep(2)
                return False, {"error": "rate_limited"}
            r.raise_for_status()
            return True, r.json()
        except requests.RequestException as exc:
            logger.warning("DexScreener request failed (%s)", exc)
            return False, {"error": str(exc)}

    def search_pairs(self, query: str) -> tuple[bool, list[dict]]:
        """Pairs matching a query (e.g. 'SOL' or a token symbol)."""
        ok, data = self._get(f"/search?q={query}")
        if not ok:
            return False, []
        return True, data.get("pairs", []) or []

    def token_pairs(self, mint: str) -> tuple[bool, list[dict]]:
        """All DexScreener pairs for a token mint (Solana)."""
        ok, data = self._get(f"/tokens/{mint}")
        if not ok:
            return False, []
        return True, data.get("pairs", []) or []

    def latest_profiles(self) -> tuple[bool, list[dict]]:
        """Latest token profiles — the closest free feed to 'new launches'.

        NOTE: this endpoint lives at the API root, not under /latest/dex,
        so it must not go through _get (which prefixes self.base).
        The old code built .../latest/dex/token-profiles/latest/v1 and
        404'd on every live run, so the Scout always saw an empty feed.
        """
        root = self.base.removesuffix("/latest/dex")
        ok, data = self._get_absolute(f"{root}/token-profiles/latest/v1")
        if not ok:
            return False, []
        return True, data if isinstance(data, list) else []

    # ------------------------------------------------------------ normalised
    @staticmethod
    def best_solana_pair(pairs: list[dict]) -> dict | None:
        """Highest-liquidity Solana pair, or None if there is none."""
        sol = [p for p in pairs if p.get("chainId") == "solana"]
        if not sol:
            return None
        return max(sol, key=lambda p: (p.get("liquidity") or {}).get("usd", 0))

    @staticmethod
    def pair_snapshot(pair: dict) -> dict:
        """Normalised snapshot. Missing fields become None, never 0-guesses."""
        liq = pair.get("liquidity") or {}
        vol = pair.get("volume") or {}
        chg = pair.get("priceChange") or {}
        return {
            "pair_address": pair.get("pairAddress"),
            "dex": pair.get("dexId"),
            "symbol": (pair.get("baseToken") or {}).get("symbol"),
            "price_usd": _f(pair.get("priceUsd")),
            "liquidity_usd": _f(liq.get("usd")),
            "volume_24h": _f(vol.get("h24")),
            "price_change_24h": _f(chg.get("h24")),
            "fdv": _f(pair.get("fdv")),
            "pair_created_at": pair.get("pairCreatedAt"),
        }


def _f(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None
