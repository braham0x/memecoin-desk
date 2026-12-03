"""Solana RPC tool — public JSON-RPC, no key required.

Implements, with real on-chain parsing:
  - Mint authority / freeze authority by decoding the SPL Token Mint
    account layout (base64 account data, 82 bytes):
        0..3   mint authority option (u32 LE; 0 = none / renounced)
        4..35  mint authority pubkey
        36..43 supply (u64 LE)
        44     decimals (u8)
        45     isInitialized (u8)
        46..49 freeze authority option (u32 LE; 0 = none)
        50..81 freeze authority pubkey
  - Top holders via getTokenLargestAccounts + total supply, so
    percentages are computed in code, never guessed.
  - Token balances of a wallet (smart-wallet tracking).

LP lock: the free DexScreener API does not expose LP-lock status, and
deriving the Raydium AMM LP mint from public RPC alone is unreliable.
`check_lp_lock()` therefore returns verifiable=False with an explicit
reason unless a locker integration is configured (see TODO inside).
Rug Checker treats unverifiable LP lock as DEAD in strict mode.
"""
from __future__ import annotations

import base64
import json
import logging
import struct
from typing import Any

import requests

logger = logging.getLogger(__name__)
TIMEOUT = 20

# Known LP-locker / burn addresses on Solana. LP tokens sent here are
# effectively locked forever. Extend as new lockers are verified.
KNOWN_LOCKERS = {
    # Raydium LP burn address (LP tokens burned = locked forever).
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4CF": "raydium_lp_burn",
}


class SolanaRPC:
    def __init__(self, rpc_url: str):
        self.rpc_url = rpc_url
        self._id = 0

    def _call(self, method: str, params: list) -> tuple[bool, Any]:
        self._id += 1
        try:
            r = requests.post(
                self.rpc_url,
                json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
        except requests.RequestException as exc:
            logger.warning("Solana RPC %s failed (%s)", method, exc)
            return False, {"error": str(exc)}
        if "error" in data:
            logger.warning("Solana RPC %s error: %s", method, data["error"])
            return False, {"error": str(data["error"])}
        return True, data.get("result")

    # ------------------------------------------------------------ mint info
    def get_mint_info(self, mint: str) -> tuple[bool, dict]:
        """Decode mint + freeze authorities and supply from the mint account.

        Returns dict with keys:
          mint_authority (str|None), freeze_authority (str|None),
          mint_renounced (bool), supply (int|None), decimals (int|None)
        On failure returns (False, {error}) — caller must fail closed.
        """
        ok, res = self._call("getAccountInfo", [mint, {"encoding": "base64"}])
        if not ok:
            return False, res
        value = (res or {}).get("value")
        if not value:
            return False, {"error": "mint account not found"}
        data_b64 = (value.get("data") or [None])[0]
        if not data_b64:
            return False, {"error": "mint account has no data"}
        try:
            raw = base64.b64decode(data_b64)
        except Exception as exc:
            return False, {"error": f"base64 decode failed: {exc}"}
        if len(raw) < 82:
            return False, {"error": f"mint account too short ({len(raw)} bytes)"}
        mint_opt = struct.unpack_from("<I", raw, 0)[0]
        freeze_opt = struct.unpack_from("<I", raw, 46)[0]
        supply = struct.unpack_from("<Q", raw, 36)[0]
        decimals = raw[44]
        mint_auth = raw[4:36].hex() if mint_opt else None
        freeze_auth = raw[50:82].hex() if freeze_opt else None
        # NOTE: hex here is the raw 32 bytes; converting to base58 needs a
        # library. We keep hex for comparison purposes (deployer matching
        # is done against the same hex encoding elsewhere).
        return True, {
            "mint_authority": mint_auth,
            "freeze_authority": freeze_auth,
            "mint_renounced": mint_opt == 0,
            "freeze_renounced": freeze_opt == 0,
            "supply": supply,
            "decimals": decimals,
        }

    def get_token_supply(self, mint: str) -> tuple[bool, int | None]:
        ok, res = self._call("getTokenSupply", [mint])
        if not ok:
            return False, None
        try:
            return True, int((res.get("value") or {}).get("amount"))
        except (TypeError, ValueError):
            return False, None

    # ------------------------------------------------------------- holders
    def get_largest_holders(self, mint: str, limit: int = 20) -> tuple[bool, list[dict]]:
        """Top holders with raw amounts and decimals. Percentages are
        computed by the caller from total supply."""
        ok, res = self._call("getTokenLargestAccounts", [mint])
        if not ok:
            return False, []
        holders = []
        for h in (res or {}).get("value", [])[:limit]:
            try:
                holders.append({
                    "address": h.get("address"),
                    "amount": int(h.get("amount", 0)),
                    "decimals": h.get("decimals"),
                    "ui_amount": h.get("uiAmount"),
                })
            except (TypeError, ValueError):
                continue
        return True, holders

    def holder_analysis(self, mint: str) -> tuple[bool, dict]:
        """Top-holder concentration, computed in code from on-chain data.

        Returns (ok, {top_holder_pct, deployer_pct, holders, total_supply}).
        deployer_pct is None unless a deployer address is supplied by the
        caller — it cannot be inferred from the mint alone, and we do not
        guess it. Pass deployer via `deployer_address` param.
        """
        ok_supply, supply = self.get_token_supply(mint)
        ok_holders, holders = self.get_largest_holders(mint)
        if not ok_supply or not ok_holders or not supply:
            return False, {"error": "could not fetch supply or holders"}
        enriched = []
        for h in holders:
            pct = h["amount"] / supply if supply else 0.0
            enriched.append({**h, "pct": pct})
        top = max((h["pct"] for h in enriched), default=0.0)
        return True, {
            "total_supply": supply,
            "top_holder_pct": top,
            "deployer_pct": None,  # needs deployer address; see below
            "holders": enriched,
        }

    def deployer_holding_pct(self, mint: str, deployer_address: str) -> tuple[bool, float | None]:
        """Share of supply held by a known deployer wallet (base58 address).
        Compares token accounts owned by the deployer for this mint."""
        ok, res = self._call("getTokenAccountsByOwner", [
            deployer_address,
            {"mint": mint},
            {"encoding": "jsonParsed"},
        ])
        if not ok:
            return False, None
        ok_supply, supply = self.get_token_supply(mint)
        if not ok_supply or not supply:
            return False, None
        total = 0
        for acc in (res or {}).get("value", []):
            try:
                amt = int(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                total += amt
            except (KeyError, TypeError, ValueError):
                continue
        return True, total / supply

    # ------------------------------------------------------------- LP lock
    def check_lp_lock(self, lp_mint: str | None) -> dict:
        """LP-lock verification.

        TODO: integrate a real locker API (e.g. a Solana locker service)
        with an API key to verify locks properly. Until then this returns
        verifiable=False and the Rug Checker fails closed in strict mode.
        If lp_mint is supplied we do check whether the largest LP holder
        is a known burn/locker address — that is a real, verifiable signal.
        """
        if not lp_mint:
            return {"lp_locked": False, "verifiable": False,
                    "reason": "no LP mint supplied; lock status not verifiable via free APIs"}
        ok, holders = self.get_largest_holders(lp_mint, limit=5)
        if not ok:
            return {"lp_locked": False, "verifiable": False,
                    "reason": "could not fetch LP holders"}
        for h in holders:
            if h["address"] in KNOWN_LOCKERS:
                return {"lp_locked": True, "verifiable": True,
                        "reason": f"LP held by known locker {KNOWN_LOCKERS[h['address']]}"}
        return {"lp_locked": False, "verifiable": False,
                "reason": "LP top holder is not a known locker; lock status unverified"}

    # --------------------------------------------------------- wallet checks
    def get_balance(self, pubkey: str) -> tuple[bool, int | None]:
        """SOL balance in lamports, or (False, None) on failure."""
        ok, res = self._call("getBalance", [pubkey])
        if not ok:
            return False, None
        try:
            return True, int((res or {}).get("value"))
        except (TypeError, ValueError):
            return False, None

    def send_transaction(self, signed_b64: str) -> tuple[bool, str | None]:
        """Send a base64-encoded signed transaction. Returns
        (True, signature) or (False, error message)."""
        ok, res = self._call("sendTransaction", [signed_b64, {
            "encoding": "base64", "skipPreflight": False,
            "preflightCommitment": "confirmed", "maxRetries": 3}])
        if not ok:
            err = res.get("error") if isinstance(res, dict) else str(res)
            return False, str(err)
        if not isinstance(res, str):
            return False, f"unexpected sendTransaction result: {res!r}"
        return True, res

    def get_signature_statuses(self, signatures: list[str]) -> tuple[bool, list | None]:
        """Confirmation status per signature (None entry = not found yet)."""
        ok, res = self._call("getSignatureStatuses",
                             [signatures, {"searchTransactionHistory": False}])
        if not ok:
            return False, None
        return True, (res or {}).get("value")

    def wallet_holds_token(self, wallet: str, mint: str) -> tuple[bool, float]:
        """UI amount of `mint` held by `wallet` (0.0 if none)."""
        ok, res = self._call("getTokenAccountsByOwner", [
            wallet, {"mint": mint}, {"encoding": "jsonParsed"},
        ])
        if not ok:
            return False, 0.0
        total = 0.0
        for acc in (res or {}).get("value", []):
            try:
                total += float(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"])
            except (KeyError, TypeError, ValueError):
                continue
        return True, total

    def recent_signatures(self, address: str, limit: int = 10) -> tuple[bool, list[dict]]:
        ok, res = self._call("getSignaturesForAddress", [address, {"limit": limit}])
        if not ok:
            return False, []
        return True, res or []
