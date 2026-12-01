"""Jupiter price feed — free price API, no key required.

GET /price?ids=<mint1,mint2,...>  -> {"data": {mint: {"price": ...}}}
"""
from __future__ import annotations

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)
TIMEOUT = 15


class JupiterPrice:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def get_price(self, mint: str) -> tuple[bool, float | None]:
        """Current USD price for a mint, or (False, None) on failure."""
        try:
            r = requests.get(f"{self.base}?ids={mint}", timeout=TIMEOUT)
            r.raise_for_status()
            data = r.json().get("data", {})
            entry = data.get(mint)
            if not entry or entry.get("price") is None:
                return False, None
            return True, float(entry["price"])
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
            data = r.json().get("data", {})
            for m in mints:
                entry = data.get(m)
                if entry and entry.get("price") is not None:
                    try:
                        out[m] = float(entry["price"])
                    except (TypeError, ValueError):
                        out[m] = None
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Jupiter batch price fetch failed (%s)", exc)
        return out
