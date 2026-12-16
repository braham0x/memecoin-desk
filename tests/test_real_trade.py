"""Tests for the real executor (tools/real_trade.py).

All tests use mocked Jupiter HTTP calls and a stub Solana RPC — no
network, no keys on disk beyond a throwaway temp keypair, no real
money, nothing ever sent to chain.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml
from solders.hash import Hash
from solders.instruction import Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from agents.sniper import Sniper
from llm.client import BrainClient
from main_orchestrator import Desk
from state.store import Store
from tools import JupiterPrice
from tools.paper_trade import PaperTrader
from tools.real_trade import SOL_MINT, RealTrader

from datetime import datetime, timezone

TOKEN = "NeonCat"
SYMBOL = "NEON"
MINT = "NEON1111111111111111111111111111111111111111"
# Must match RealTrader._today() (UTC date); a hardcoded date breaks the
# suite the morning after it was written.
TODAY = datetime.now(timezone.utc).date().isoformat()
FAKE_SIG = "5FakeSignature11111111111111111111111111111111111111111111111111"


def _test_config(tmp: str) -> dict:
    proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(proj, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["brain"]["mock_mode"] = True
    cfg["paths"]["state_db"] = os.path.join(tmp, "test.db")
    cfg["paths"]["daily_logs_dir"] = os.path.join(tmp, "logs")
    return cfg


def _make_key_file(tmp: str) -> tuple[str, Keypair]:
    """Throwaway keypair written to a temp 0600 file. Returns (path, kp)."""
    kp = Keypair()
    path = os.path.join(tmp, "solana-key.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(list(bytes(kp.to_bytes())), f)
    os.chmod(path, 0o600)
    return path, kp


def _make_fake_swap_tx(payer: Pubkey) -> str:
    """A structurally valid, unsigned VersionedTransaction (a 1-lamport
    self-transfer) — good enough for the local sign+verify path. It is
    NEVER sent anywhere (the stub RPC only records it)."""
    from solders.system_program import TransferParams, transfer
    ix = transfer(TransferParams(from_pubkey=payer, to_pubkey=payer, lamports=1))
    msg = MessageV0.try_compile(payer, [ix], [], Hash.default())
    tx = VersionedTransaction.populate(msg, [Signature.default()])
    return base64.b64encode(bytes(tx)).decode()


class FakeRPC:
    """Stub Solana RPC. Records sends; never touches a network."""

    def __init__(self, balance_lamports: int = 10_000_000_000,
                 token_balance: float = 1_000_000.0, decimals: int = 6):
        self.balance_lamports = balance_lamports
        self.token_balance = token_balance
        self.decimals = decimals
        self.sent: list[str] = []

    def get_balance(self, pubkey):
        return True, self.balance_lamports

    def get_mint_info(self, mint):
        return True, {"mint_renounced": True, "freeze_renounced": True,
                      "supply": 1_000_000_000_000, "decimals": self.decimals,
                      "mint_authority": None, "freeze_authority": None}

    def wallet_holds_token(self, wallet, mint):
        return True, self.token_balance

    def send_transaction(self, signed_b64):
        self.sent.append(signed_b64)
        return True, FAKE_SIG

    def get_signature_statuses(self, signatures):
        return True, [{"confirmationStatus": "confirmed", "err": None}
                      for _ in signatures]


class FakePrices:
    def __init__(self, sol_price: float = 100.0):
        self.sol_price = sol_price

    def get_price(self, mint):
        if mint == SOL_MINT:
            return True, self.sol_price
        return True, 0.02


class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise ValueError(f"HTTP {self.status_code}")


class RealTradeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = _test_config(self.tmp)
        self.key_path, self.kp = _make_key_file(self.tmp)
        self.store = Store(self.cfg["paths"]["state_db"],
                           self.cfg["paths"]["daily_logs_dir"])
        self.rpc = FakeRPC()
        self.prices = FakePrices()
        self.swap_tx_b64 = _make_fake_swap_tx(self.kp.pubkey())

    def tearDown(self):
        self.store.close()

    def _trader(self, enabled=True, dry_run=False, **overrides):
        ex = {"enabled": enabled, "dry_run": dry_run,
              "wallet_key_file": self.key_path,
              "jupiter_quote_api": "https://api.jup.ag/swap/v1",
              "slippage_bps": 100, "max_price_impact_pct": 5.0,
              "priority_fee_lamports": 5000,
              "min_sol_reserve_sol": 0.005, "confirm_timeout_secs": 60}
        ex.update(overrides)
        self.cfg["execution"] = ex
        return RealTrader(self.store, self.cfg, self.rpc, self.prices)

    def _clean_report(self):
        self.store.save_rug_report(TOKEN, TODAY, {
            "token": TOKEN, "address": MINT, "status": "CLEAN", "reasons": [],
            "risk_score": 0,
            "details": {"mint_renounced": True, "lp_locked": True,
                        "top_holder_pct": 0.1, "deployer_pct": 0.0}})

    def _quote(self, out_amount="5000000000", impact="0.1"):
        return {"inputMint": SOL_MINT, "outputMint": MINT,
                "inAmount": "1000000000", "outAmount": out_amount,
                "priceImpactPct": impact, "swapMode": "ExactIn",
                "slippageBps": 100}

    def _mock_jupiter(self, mock_get, mock_post, quote=None):
        mock_get.return_value = FakeResponse(quote if quote is not None
                                             else self._quote())
        mock_post.return_value = FakeResponse(
            {"swapTransaction": self.swap_tx_b64})


class TestLiveBuy(RealTradeTestBase):
    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_live_buy_success(self, mock_get, mock_post):
        """Live buy: quote -> swap -> sign -> send -> confirm -> position
        recorded with the real tx signature."""
        self._clean_report()
        trader = self._trader(enabled=True, dry_run=False)
        self._mock_jupiter(mock_get, mock_post)
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test buy")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["tx"], FAKE_SIG)
        self.assertFalse(res["dry_run"])
        self.assertEqual(len(self.rpc.sent), 1)
        pos = self.store.get_position(TOKEN)
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos["entry_price"], 0.02)
        self.assertAlmostEqual(pos["size_usd"], 100.0)
        # The trades table records the live signature as the tx id.
        trades = self.store.trades_for_day(TODAY)
        self.assertTrue(any(t["tx"] == FAKE_SIG and t["side"] == "BUY"
                            for t in trades))
        # The decision log carries the live signature.
        decisions = self.store.decisions_for_day(TODAY)
        buys = [d for d in decisions if d["decision"] == "BUY"]
        self.assertTrue(any(FAKE_SIG in d["reasoning"] for d in buys))

    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_live_sell_partial_and_full(self, mock_get, mock_post):
        self._clean_report()
        trader = self._trader(enabled=True, dry_run=False)
        self.store.open_position(TOKEN, SYMBOL, MINT, 0.02, 100.0, "PAPER-seed")
        # Sell half: quote token -> SOL, 1.5 SOL out at $100 = $150 for 2500 tokens.
        mock_get.return_value = FakeResponse({
            "inputMint": MINT, "outputMint": SOL_MINT,
            "inAmount": "2500000000", "outAmount": "1500000000",
            "priceImpactPct": "0.2", "swapMode": "ExactIn", "slippageBps": 100})
        mock_post.return_value = FakeResponse({"swapTransaction": self.swap_tx_b64})
        res = trader.execute_sell(TOKEN, 0.06, 0.5, "take 50 at 3x")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["action"], "TAKE_50")
        self.assertEqual(len(self.rpc.sent), 1)
        pos = self.store.get_position(TOKEN)
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos["remaining_qty"], 2500.0)
        # Sell the rest.
        mock_get.return_value = FakeResponse({
            "inputMint": MINT, "outputMint": SOL_MINT,
            "inAmount": "2500000000", "outAmount": "1000000000",
            "priceImpactPct": "0.1", "swapMode": "ExactIn", "slippageBps": 100})
        res = trader.execute_sell(TOKEN, 0.04, 1.0, "exit")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["action"], "EXIT")
        self.assertIsNone(self.store.get_position(TOKEN))


class TestGates(RealTradeTestBase):
    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_slippage_rejection(self, mock_get, mock_post):
        """Quote with 12.5% price impact is refused; no swap is built."""
        self._clean_report()
        trader = self._trader(enabled=True, dry_run=False)
        mock_get.return_value = FakeResponse(self._quote(impact="12.5"))
        mock_post.return_value = FakeResponse({"swapTransaction": self.swap_tx_b64})
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test")
        self.assertFalse(res["ok"])
        self.assertIn("impact", res["error"])
        mock_post.assert_not_called()
        self.assertEqual(self.rpc.sent, [])
        self.assertIsNone(self.store.get_position(TOKEN))

    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_veto_blocks_real_buy(self, mock_get, mock_post):
        """A DEAD Rug Checker verdict blocks the buy before any HTTP call."""
        self.store.save_rug_report(TOKEN, TODAY, {
            "token": TOKEN, "address": MINT, "status": "DEAD", "reasons": ["mint not renounced"],
            "risk_score": 90,
            "details": {"mint_renounced": False, "lp_locked": False,
                        "top_holder_pct": 0.45, "deployer_pct": 0.35}})
        trader = self._trader(enabled=True, dry_run=False)
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test")
        self.assertFalse(res["ok"])
        self.assertIn("veto", res["error"])
        mock_get.assert_not_called()
        mock_post.assert_not_called()
        self.assertEqual(self.rpc.sent, [])
        self.assertIsNone(self.store.get_position(TOKEN))

    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_dry_run_never_touches_chain(self, mock_get, mock_post):
        """Dry-run: quotes (read-only) but never builds a swap or sends."""
        self._clean_report()
        trader = self._trader(enabled=True, dry_run=True)
        self._mock_jupiter(mock_get, mock_post)
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["tx"].startswith("DRYRUN-"))
        self.assertTrue(res["dry_run"])
        mock_get.assert_called()          # quote is read-only and allowed
        mock_post.assert_not_called()     # no swap build
        self.assertEqual(self.rpc.sent, [])  # nothing sent
        pos = self.store.get_position(TOKEN)
        self.assertIsNotNone(pos)         # paper position still recorded

    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_insufficient_balance_refusal(self, mock_get, mock_post):
        """Wallet with 0.01 SOL cannot buy $100 of tokens — refused
        before any quote is even fetched."""
        self._clean_report()
        self.rpc.balance_lamports = 10_000_000  # 0.01 SOL
        trader = self._trader(enabled=True, dry_run=False)
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test")
        self.assertFalse(res["ok"])
        self.assertIn("insufficient SOL", res["error"])
        mock_get.assert_not_called()
        mock_post.assert_not_called()
        self.assertEqual(self.rpc.sent, [])

    def test_hard_cap_enforced(self):
        self._clean_report()
        trader = self._trader(enabled=True, dry_run=False)
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 501.0, "over cap")
        self.assertFalse(res["ok"])
        self.assertIn("cap", res["error"])

    def test_disabled_refuses(self):
        self._clean_report()
        trader = self._trader(enabled=False)
        with patch("tools.real_trade.requests.get") as mock_get, \
             patch("tools.real_trade.requests.post") as mock_post:
            res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test")
        self.assertFalse(res["ok"])
        self.assertIn("disabled", res["error"])
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_live_mode_without_wallet_raises(self):
        self.cfg["execution"] = {"enabled": True, "dry_run": False,
                                 "wallet_key_file": os.path.join(self.tmp, "nope.json")}
        with self.assertRaises(RuntimeError):
            RealTrader(self.store, self.cfg, self.rpc, self.prices)

    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_sell_without_tokens_refused(self, mock_get, mock_post):
        trader = self._trader(enabled=True, dry_run=False)
        self.store.open_position(TOKEN, SYMBOL, MINT, 0.02, 100.0, "PAPER-seed")
        self.rpc.token_balance = 0.0  # wallet holds none of the token
        res = trader.execute_sell(TOKEN, 0.06, 0.5, "test")
        self.assertFalse(res["ok"])
        self.assertIn("holds 0", res["error"])
        mock_get.assert_not_called()
        self.assertEqual(self.rpc.sent, [])

    @patch("tools.real_trade.requests.post")
    @patch("tools.real_trade.requests.get")
    def test_quote_failure_refuses(self, mock_get, mock_post):
        self._clean_report()
        trader = self._trader(enabled=True, dry_run=False)
        mock_get.side_effect = ValueError("boom")
        res = trader.execute_buy(TOKEN, SYMBOL, MINT, 0.02, 100.0, "test")
        self.assertFalse(res["ok"])
        self.assertIn("quote", res["error"])
        mock_post.assert_not_called()
        self.assertEqual(self.rpc.sent, [])


class TestWiring(unittest.TestCase):
    def test_orchestrator_wires_real_trader_when_enabled(self):
        """Desk with execution.enabled + dry_run wires RealTrader into
        Sniper/RiskManager; default config wires PaperTrader."""
        import shutil
        proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tmp = tempfile.mkdtemp()
        cfg_path = os.path.join(proj, "config.yaml")
        with open(cfg_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        cfg["brain"]["mock_mode"] = True
        cfg["paths"]["state_db"] = os.path.join(tmp, "demo.db")
        cfg["paths"]["daily_logs_dir"] = os.path.join(tmp, "logs")
        key_path, _ = _make_key_file(tmp)
        cfg["execution"] = {"enabled": True, "dry_run": True,
                            "wallet_key_file": key_path,
                            "jupiter_quote_api": "https://api.jup.ag/swap/v1",
                            "slippage_bps": 100, "max_price_impact_pct": 5.0,
                            "priority_fee_lamports": 5000,
                            "min_sol_reserve_sol": 0.005, "confirm_timeout_secs": 60}
        tmp_cfg = os.path.join(tmp, "config.yaml")
        with open(tmp_cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f)
        shutil.copytree(os.path.join(proj, "rules"), os.path.join(tmp, "rules"))
        desk = Desk(tmp_cfg)
        self.assertEqual(desk.execution_mode, "dry_run")
        self.assertIsInstance(desk.sniper.trader, RealTrader)
        self.assertIsInstance(desk.risk.trader, RealTrader)
        desk.store.close()

        # Default config (execution off) still wires PaperTrader — built
        # from a throwaway copy so the real desk.db is never touched.
        tmp2 = tempfile.mkdtemp()
        with open(cfg_path, encoding="utf-8") as f:
            cfg2 = yaml.safe_load(f)
        cfg2["brain"]["mock_mode"] = True
        cfg2["paths"]["state_db"] = os.path.join(tmp2, "demo2.db")
        cfg2["paths"]["daily_logs_dir"] = os.path.join(tmp2, "logs")
        tmp_cfg2 = os.path.join(tmp2, "config.yaml")
        with open(tmp_cfg2, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg2, f)
        shutil.copytree(os.path.join(proj, "rules"), os.path.join(tmp2, "rules"))
        desk2 = Desk(tmp_cfg2)
        self.assertEqual(desk2.execution_mode, "paper")
        self.assertIsInstance(desk2.sniper.trader, PaperTrader)
        desk2.store.close()


if __name__ == "__main__":
    unittest.main()
