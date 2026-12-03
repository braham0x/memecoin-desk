"""Jupiter price feed — free price API, no key required.

GET {base}?ids=<mint1,mint2,...>
  - Price API v3 (api.jup.ag/price/v3): {"data": {mint: {"usdPrice": ...}}}
    (older v6 shape {"data": {mint: {"price": ...}}} is accepted as fallback)

NOTE (2026-12-03): the old price.jup.ag host is unreachable from this VM,
so the default base is the api.jup.ag v3 endpoint. The v3 response wraps
prices under "data" with a "usdPrice" field.
"""
from __future__ import annotations

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)
TIMEOUT = 15


def _extract_price(entry: dict | None) -> float | None:
    if not entry:
        return None
    for key in ("usdPrice", "price"):
        if entry.get(key) is not None:
            try:
                return float(entry[key])
            except (TypeError, ValueError):
                return None
    return None


class JupiterPrice:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def get_price(self, mint: str) -> tuple[bool, float | None]:
        """Current USD price for a mint, or (False, None) on failure."""
        try:
            r = requests.get(f"{self.base}?ids={mint}", timeout=TIMEOUT)
            r.raise_for_status()
            body = r.json()
            # v3 returns mints at the top level; v6 nests them under "data".
            data = body.get("data", body) if isinstance(body, dict) else {}
            price = _extract_price(data.get(mint))
            if price is None:
                return False, None
            return True, price
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning("Jupiter price fetch failed for %s (%s)", mint, exc)
            return False, None

    def get_prices(self, mints: list[str]) -> dict[str, float | None]:
        """Batch price fetch. Missing mints map to None — never invented."""
        out: dict[str, float | None] = {m: None for m in mints}
        if not mints:
            return out
        try:
            r = requests.get(f"{self.base}?ids={','.join(mints)}", timeout=TIMEOUT)
            r.raise_for_status()
            body = r.json()
            data = body.get("data", body) if isinstance(body, dict) else {}
            for m in mints:
                out[m] = _extract_price(data.get(m))
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Jupiter batch price fetch failed (%s)", exc)
        return out
