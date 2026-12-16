"""Real execution for the memecoin desk — Jupiter swaps on Solana.

This module is the ONLY place in the project that can move real money.
It is OFF by default and can only be armed by an explicit config flag:

    execution:
      enabled: false      # master switch — default OFF, paper mode rules
      dry_run: true       # even when enabled, dry-run logs the trade and
                          # never touches the chain until dry_run is false

LIVE trading requires ALL of:
  - execution.enabled: true AND execution.dry_run: false
  - a wallet key file (config execution.wallet_key_file, or env
    MEMECOIN_SOLANA_KEY_FILE) that exists and loads
  - a FUNDED wallet (SOL balance covers the trade + fees + reserve)

Flow per trade (Jupiter Swap API v1 — free, no key):
  1. Hard gates (same as paper, plus a live veto re-check):
     Rug Checker CLEAN today (re-read from the store, never trusted
     from a payload), size <= $500 cap, no duplicate position,
     max 5 open positions, valid price.
  2. Balance gate: wallet SOL must cover the trade + fees + reserve.
     Never trade more SOL than the wallet actually holds.
  3. Jupiter quote (read-only). Reject if price impact exceeds
     max_price_impact_pct — slippage protection on top of the
     slippageBps sent to Jupiter.
  4. Jupiter swap -> sign locally with the hot wallet -> verify the
     signature locally -> send via Solana RPC -> poll until the
     transaction is confirmed. Any failure aborts (FAIL CLOSED) and
     the position is NOT recorded.
  5. Record the position in the store at the EXECUTED price, with the
     real transaction signature as the tx id.

Every attempt — dry-run or live, success or refusal — is logged to the
decisions table + daily JSON log with timestamp, token, decision,
amount, and tx signature when live.

The secret key is loaded ONLY from the key file path, held in memory
only for signing, and is NEVER printed, logged, or included in any
prompt, config, or model context. The public key (wallet address) is
the only wallet identifier that ever appears in logs.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger(__name__)

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000
QUOTE_TIMEOUT = 20
SWAP_TIMEOUT = 30


class RealTrader:
    """Live (or dry-run) Jupiter execution, behind the enable flag."""

    def __init__(self, store, config: dict, rpc, prices):
        self.store = store
        self.config = config
        self.rpc = rpc
        self.prices = prices
        ex = config.get("execution", {}) or {}
        self.enabled = bool(ex.get("enabled", False))
        self.dry_run = bool(ex.get("dry_run", True))
        self.slippage_bps = int(ex.get("slippage_bps", 100))
        self.max_price_impact_pct = float(ex.get("max_price_impact_pct", 5.0))
        self.priority_fee_lamports = int(ex.get("priority_fee_lamports", 5000))
        self.confirm_timeout_secs = int(ex.get("confirm_timeout_secs", 60))
        self.min_reserve_lamports = int(
            float(ex.get("min_sol_reserve_sol", 0.005)) * LAMPORTS_PER_SOL)
        self.jupiter_base = str(ex.get(
            "jupiter_quote_api", "https://api.jup.ag/swap/v1")).rstrip("/")
        self.wallet_path = os.path.expanduser(
            os.environ.get("MEMECOIN_SOLANA_KEY_FILE")
            or ex.get("wallet_key_file", "~/.config/memecoin-desk/solana-key.json"))
        self._keypair = None
        self._pubkey_str: str | None = None

        if self.enabled and not self.dry_run:
            # Live mode: the wallet must exist NOW, at startup. Fail closed.
            if not os.path.exists(self.wallet_path):
                raise RuntimeError(
                    f"RealTrader: LIVE mode requested but wallet key file not found: "
                    f"{self.wallet_path}. Create it with scripts/generate_wallet.py "
                    f"and fund it before enabling live trading.")
            self._load_keypair()  # validates the file parses as a keypair

    # ------------------------------------------------------------ wallet
    def _load_keypair(self):
        """Load the hot wallet keypair from the key file. In memory only.

        The secret is NEVER logged. Raises on any problem (fail closed).
        """
        if self._keypair is not None:
            return self._keypair
        from solders.keypair import Keypair
        try:
            with open(self.wallet_path, encoding="utf-8") as f:
                raw = json.load(f)
            keypair = Keypair.from_bytes(bytes(raw))
        except Exception as exc:
            raise RuntimeError(
                f"RealTrader: cannot load wallet key from {self.wallet_path}: {exc}")
        self._keypair = keypair
        self._pubkey_str = str(keypair.pubkey())
        return keypair

    def get_wallet_address(self) -> str | None:
        """Public key only. Returns None if no wallet file exists."""
        if self._pubkey_str:
            return self._pubkey_str
        if not os.path.exists(self.wallet_path):
            return None
        try:
            self._load_keypair()
        except RuntimeError:
            return None
        return self._pubkey_str

    def wallet_balance_sol(self) -> float | None:
        """Current SOL balance of the hot wallet, or None if unknown."""
        addr = self.get_wallet_address()
        if not addr:
            return None
        ok, lamports = self.rpc.get_balance(addr)
        if not ok or lamports is None:
            return None
        return lamports / LAMPORTS_PER_SOL

    # ------------------------------------------------------------ jupiter
    def _jup_quote(self, input_mint: str, output_mint: str,
                   amount: int) -> dict | None:
        """Read-only Jupiter quote. Returns the quote dict, or None."""
        try:
            r = requests.get(
                f"{self.jupiter_base}/quote",
                params={"inputMint": input_mint, "outputMint": output_mint,
                        "amount": str(amount), "slippageBps": str(self.slippage_bps)},
                timeout=QUOTE_TIMEOUT)
            r.raise_for_status()
            quote = r.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("RealTrader: Jupiter quote failed (%s)", exc)
            return None
        if not quote or "outAmount" not in quote:
            logger.warning("RealTrader: Jupiter quote missing outAmount")
            return None
        return quote

    def _jup_swap(self, quote: dict) -> str | None:
        """Ask Jupiter to build the swap transaction. Returns the base64
        VersionedTransaction, or None. No signing happens here."""
        keypair = self._load_keypair()
        try:
            r = requests.post(
                f"{self.jupiter_base}/swap",
                json={"quoteResponse": quote,
                      "userPublicKey": str(keypair.pubkey()),
                      "wrapAndUnwrapSol": True,
                      "dynamicComputeUnitLimit": True,
                      "prioritizationFeeLamports": self.priority_fee_lamports},
                timeout=SWAP_TIMEOUT)
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("RealTrader: Jupiter swap build failed (%s)", exc)
            return None
        tx_b64 = data.get("swapTransaction")
        if not tx_b64:
            logger.warning("RealTrader: Jupiter swap response has no swapTransaction")
            return None
        return tx_b64

    def _sign_and_send(self, tx_b64: str) -> str | None:
        """Sign the Jupiter transaction locally, verify the signature,
        send it, and wait for confirmation. Returns the tx signature
        on success, None on any failure (nothing is recorded then)."""
        from solders.transaction import VersionedTransaction
        keypair = self._load_keypair()
        try:
            tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
            # Sign the version-prefixed message bytes (0x80 + MessageV0).
            sig = keypair.sign_message(b"\x80" + bytes(tx.message))
            sigs = list(tx.signatures)
            keys = list(tx.message.account_keys)
            sigs[keys.index(keypair.pubkey())] = sig
            signed = VersionedTransaction.populate(tx.message, sigs)
            if not all(signed.verify_with_results()):
                logger.error("RealTrader: local signature verification FAILED; not sending")
                return None
            signed_b64 = base64.b64encode(bytes(signed)).decode()
        except Exception as exc:
            logger.error("RealTrader: signing failed (%s)", exc)
            return None
        ok, signature = self.rpc.send_transaction(signed_b64)
        if not ok or not signature:
            logger.error("RealTrader: sendTransaction failed (%s)", signature)
            return None
        if not self._confirm(signature):
            logger.error("RealTrader: tx %s not confirmed within %ss",
                         signature, self.confirm_timeout_secs)
            return None
        return signature

    def _confirm(self, signature: str) -> bool:
        """Poll getSignatureStatuses until confirmed/finalized or timeout."""
        deadline = time.time() + self.confirm_timeout_secs
        while time.time() < deadline:
            ok, values = self.rpc.get_signature_statuses([signature])
            if ok and values:
                st = values[0]
                if st and st.get("err") is None and st.get("confirmationStatus") in (
                        "confirmed", "finalized"):
                    return True
                if st and st.get("err") is not None:
                    return False
            time.sleep(2)
        return False

    # ------------------------------------------------------------ logging
    def _log(self, token: str, decision: str, reasoning: str,
             extra: dict | None = None) -> None:
        """Every attempt hits the decisions table + daily JSON log."""
        self.store.log_decision(
            agent="real_trader", token=token, decision=decision,
            reasoning=reasoning, extra=extra or {})
        logger.info("REAL_TRADER %s %s: %s", token, decision, reasoning)

    def _mode(self) -> str:
        if not self.enabled:
            return "disabled"
        return "dry_run" if self.dry_run else "live"

    # ------------------------------------------------------------ helpers
    def _today(self) -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def _veto_check(self, address: str) -> tuple[bool, str]:
        """Re-read today's Rug Checker verdict from the store, by mint
        address (symbols collide across mints). The veto is absolute:
        anything but CLEAN refuses the buy. Returns (allowed, reason)."""
        report = self.store.get_rug_report(address, self._today())
        if report is None:
            return False, "no Rug Checker report for today; refusing to buy"
        if report.get("status") != "CLEAN":
            return False, (f"Rug Checker veto: status={report.get('status')} "
                           f"(risk_score={report.get('risk_score')}) — pipeline stopped")
        return True, ""

    def _sol_price_usd(self) -> float | None:
        ok, price = self.prices.get_price(SOL_MINT)
        if not ok or not price:
            return None
        return float(price)

    def _token_decimals(self, mint: str) -> int | None:
        ok, info = self.rpc.get_mint_info(mint)
        if not ok:
            return None
        dec = info.get("decimals")
        return int(dec) if dec is not None else None

    def _check_impact(self, quote: dict) -> tuple[bool, str]:
        try:
            impact = float(quote.get("priceImpactPct") or 0.0)
        except (TypeError, ValueError):
            return False, "quote price impact unreadable; refusing"
        if abs(impact) > self.max_price_impact_pct:
            return False, (f"price impact {impact:.2f}% exceeds max "
                           f"{self.max_price_impact_pct:.2f}%; refusing")
        return True, ""

    # ------------------------------------------------------------ buy
    def execute_buy(self, token: str, symbol: str, address: str,
                    price: float, size_usd: float, reason: str) -> dict:
        """Buy `size_usd` of `address` with SOL. Same return shape as
        PaperTrader: {"ok", "tx", "price", "size_usd", ...}.

        With execution disabled this refuses outright (the orchestrator
        wires PaperTrader instead). With dry_run on, it quotes and logs
        the would-be trade, records a paper position with a DRYRUN tx id,
        and never touches the chain.
        """
        mode = self._mode()
        cfg = self.config["trading"]
        cap = float(cfg["max_position_size_usd"])

        def refuse(why: str) -> dict:
            self._log(token, "BUY_REFUSED", why,
                      {"mode": mode, "size_usd": size_usd, "symbol": symbol})
            return {"ok": False, "error": why, "mode": mode}

        if not self.enabled:
            return refuse("real execution is disabled (paper mode)")
        # Gate 1 — veto re-check, absolute, by mint address.
        allowed, why = self._veto_check(address)
        if not allowed:
            return refuse(why)
        # Gate 2 — hard cap / duplicates / max positions / valid price.
        if size_usd > cap:
            return refuse(f"size ${size_usd} exceeds cap ${cap}")
        if self.store.get_position(token):
            return refuse(f"already holding {token}")
        if len(self.store.get_open_positions()) >= int(cfg["max_open_positions"]):
            return refuse("max open positions reached")
        if price is None or price <= 0:
            return refuse("no valid price; refusing buy")

        sol_price = self._sol_price_usd()
        if sol_price is None:
            return refuse("no SOL price available; refusing buy")
        lamports_in = int(size_usd / sol_price * LAMPORTS_PER_SOL)
        if lamports_in <= 0:
            return refuse("computed SOL amount is zero; refusing buy")

        # Gate 3 — never trade more SOL than the wallet actually holds.
        addr = self.get_wallet_address()
        ok, balance = self.rpc.get_balance(addr) if addr else (False, None)
        if not ok or balance is None:
            return refuse("wallet SOL balance unknown; refusing buy")
        needed = lamports_in + self.min_reserve_lamports + self.priority_fee_lamports
        if balance < needed:
            return refuse(
                f"insufficient SOL: balance {balance / LAMPORTS_PER_SOL:.4f} SOL, "
                f"need {needed / LAMPORTS_PER_SOL:.4f} SOL "
                f"({lamports_in / LAMPORTS_PER_SOL:.4f} trade + reserve/fees)")

        quote = self._jup_quote(SOL_MINT, address, lamports_in)
        if quote is None:
            return refuse("Jupiter quote failed; refusing buy")
        ok_impact, why = self._check_impact(quote)
        if not ok_impact:
            return refuse(why)

        decimals = self._token_decimals(address)
        if decimals is None:
            return refuse("token decimals unknown; refusing buy")
        try:
            tokens_out = int(quote["outAmount"]) / (10 ** decimals)
        except (KeyError, TypeError, ValueError):
            return refuse("quote outAmount unreadable; refusing buy")
        if tokens_out <= 0:
            return refuse("quote returns zero tokens; refusing buy")
        executed_price = size_usd / tokens_out

        if self.dry_run:
            tx = f"DRYRUN-{uuid.uuid4().hex[:16]}"
            self.store.open_position(token, symbol, address,
                                     executed_price, size_usd, tx)
            self._log(token, "DRY_RUN_BUY",
                      f"would buy ${size_usd} @ ${executed_price:.6g} "
                      f"({tokens_out:.4g} {symbol}, {lamports_in / LAMPORTS_PER_SOL:.4f} SOL) "
                      f"tx={tx} — dry run, nothing sent to chain",
                      {"mode": mode, "tx": tx, "size_usd": size_usd,
                       "price": executed_price, "sol_in": lamports_in / LAMPORTS_PER_SOL})
            return {"ok": True, "tx": tx, "price": executed_price,
                    "size_usd": size_usd, "mode": mode, "dry_run": True}

        # LIVE: build, sign, send, confirm.
        tx_b64 = self._jup_swap(quote)
        if tx_b64 is None:
            return refuse("Jupiter swap build failed; refusing buy")
        signature = self._sign_and_send(tx_b64)
        if signature is None:
            return refuse("swap sign/send/confirm failed; no position opened")
        self.store.open_position(token, symbol, address,
                                 executed_price, size_usd, signature)
        self._log(token, "BUY",
                  f"LIVE buy ${size_usd} @ ${executed_price:.6g} "
                  f"({tokens_out:.4g} {symbol}) tx={signature}",
                  {"mode": mode, "tx": signature, "size_usd": size_usd,
                   "price": executed_price, "sol_in": lamports_in / LAMPORTS_PER_SOL})
        return {"ok": True, "tx": signature, "price": executed_price,
                "size_usd": size_usd, "mode": mode, "dry_run": False}

    # ------------------------------------------------------------ sell
    def execute_sell(self, token: str, price: float, fraction: float,
                     reason: str) -> dict:
        """Sell `fraction` of the open position (1.0 = full exit).

        Dry-run logs the would-be sell and records it as a paper sell.
        Live swaps token -> SOL, records the sell at the EXECUTED price.
        """
        mode = self._mode()
        cfg = self.config["trading"]

        def refuse(why: str) -> dict:
            self._log(token, "SELL_REFUSED", why,
                      {"mode": mode, "fraction": fraction})
            return {"ok": False, "error": why, "mode": mode}

        if not self.enabled:
            return refuse("real execution is disabled (paper mode)")
        pos = self.store.get_position(token)
        if not pos:
            return refuse(f"no open position for {token}")
        if price is None or price <= 0:
            return refuse("no valid price; refusing sell")
        address = pos["address"]
        qty = float(pos["remaining_qty"]) * fraction
        if qty <= 0:
            return refuse("nothing left to sell")

        decimals = self._token_decimals(address)
        if decimals is None:
            return refuse("token decimals unknown; refusing sell")
        base_units = int(qty * (10 ** decimals))
        if base_units <= 0:
            return refuse("computed token amount is zero; refusing sell")

        # Balance gate: the wallet must actually hold the tokens.
        addr = self.get_wallet_address()
        ok, held = self.rpc.wallet_holds_token(addr, address) if addr else (False, 0.0)
        if not ok:
            return refuse("wallet token balance unknown; refusing sell")
        if held + 1e-9 < qty:
            return refuse(f"wallet holds {held:.4g} {token}, need {qty:.4g}; refusing sell")

        quote = self._jup_quote(address, SOL_MINT, base_units)
        if quote is None:
            return refuse("Jupiter quote failed; refusing sell")
        ok_impact, why = self._check_impact(quote)
        if not ok_impact:
            return refuse(why)

        if self.dry_run:
            tx = f"DRYRUN-{uuid.uuid4().hex[:16]}"
            if fraction >= 1.0:
                self.store.close_position(token, price, reason)
                action = "EXIT"
            else:
                self.store.take_partial(token, fraction, price)
                action = "TAKE_50"
            self._log(token, "DRY_RUN_SELL",
                      f"would sell {fraction:.0%} ({qty:.4g} {token}) @ ${price:.6g} "
                      f"tx={tx} — dry run, nothing sent to chain",
                      {"mode": mode, "tx": tx, "fraction": fraction, "price": price})
            return {"ok": True, "action": action, "price": price,
                    "mode": mode, "dry_run": True}

        # LIVE: build, sign, send, confirm.
        tx_b64 = self._jup_swap(quote)
        if tx_b64 is None:
            return refuse("Jupiter swap build failed; refusing sell")
        signature = self._sign_and_send(tx_b64)
        if signature is None:
            return refuse("swap sign/send/confirm failed; position untouched")
        sol_price = self._sol_price_usd()
        try:
            sol_out = int(quote["outAmount"]) / LAMPORTS_PER_SOL
        except (KeyError, TypeError, ValueError):
            sol_out = 0.0
        if sol_price and sol_out > 0:
            executed_price = (sol_out * sol_price) / qty
        else:
            executed_price = price  # fallback; trade already happened
            logger.warning("RealTrader: executed sell price estimated from "
                           "Sniper price (quote/SOL price unavailable post-send)")
        if fraction >= 1.0:
            self.store.close_position(token, executed_price, reason)
            action = "EXIT"
        else:
            self.store.take_partial(token, fraction, executed_price)
            action = "TAKE_50"
        self._log(token, action,
                  f"LIVE sell {fraction:.0%} ({qty:.4g} {token}) @ "
                  f"${executed_price:.6g} tx={signature}",
                  {"mode": mode, "tx": signature, "fraction": fraction,
                   "price": executed_price})
        return {"ok": True, "action": action, "price": executed_price,
                "mode": mode, "dry_run": False}
