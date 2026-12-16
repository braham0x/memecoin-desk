"""Tests for the Memecoin Desk — veto path, schemas, risk rules, caps.

Run:  python -m unittest discover -s tests -v
All tests run in paper/mock mode against a throwaway SQLite DB.
No network, no keys, no real money.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml

from agents.risk_manager import RiskManager
from agents.rug_checker import RugChecker
from agents.schemas import validate_rug_checker, validate_sniper
from agents.sniper import Sniper
from tools.dexscreener import DexScreener
from llm.client import BrainClient
from main_orchestrator import DEMO_LAUNCHES, DEMO_PRICES, DEMO_RUG, DEMO_WHALES, Desk
from state.store import Store
from tools import JupiterPrice, PaperTrader


def _test_config(tmp: str) -> dict:
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["brain"]["mock_mode"] = True
    cfg["paths"]["state_db"] = os.path.join(tmp, "test.db")
    cfg["paths"]["daily_logs_dir"] = os.path.join(tmp, "logs")
    return cfg


class DeskTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = _test_config(self.tmp)
        self.store = Store(self.cfg["paths"]["state_db"], self.cfg["paths"]["daily_logs_dir"])
        self.llm = BrainClient(self.cfg)
        self.prices = JupiterPrice(self.cfg["chains"]["jupiter_price_api"])
        self.trader = PaperTrader(self.store, self.cfg)

    def tearDown(self):
        self.store.close()


class TestVeto(DeskTestBase):
    def test_sniper_refuses_dead_token_even_with_perfect_whale_score(self):
        """The core safety property: DEAD + whale score 10 -> SKIP, no buy."""
        rug = RugChecker(config=self.cfg, store=self.store, llm=self.llm,
                         rpc=None, dex=None)  # mock path needs no tools
        sniper = Sniper(config=self.cfg, store=self.store, llm=self.llm,
                        trader=self.trader, prices=self.prices)
        dead = DEMO_LAUNCHES[1]
        report = rug.run({"token": dead["token"], "address": dead["address"],
                          "date": "2026-11-30", "mock_rug": DEMO_RUG[dead["address"]]})
        self.assertEqual(report["status"], "DEAD")
        out = sniper.run({"token": dead["token"], "symbol": dead["symbol"],
                          "address": dead["address"], "date": "2026-11-30",
                          "whale_score": 10, "mock_price": 0.001})
        self.assertEqual(out["action"], "SKIP")
        self.assertEqual(self.store.get_open_positions(), [])

    def test_clean_token_with_smart_money_buys(self):
        rug = RugChecker(config=self.cfg, store=self.store, llm=self.llm,
                         rpc=None, dex=None)
        sniper = Sniper(config=self.cfg, store=self.store, llm=self.llm,
                        trader=self.trader, prices=self.prices)
        good = DEMO_LAUNCHES[0]
        report = rug.run({"token": good["token"], "address": good["address"],
                          "date": "2026-11-30", "mock_rug": DEMO_RUG[good["address"]]})
        self.assertEqual(report["status"], "CLEAN")
        out = sniper.run({"token": good["token"], "symbol": good["symbol"],
                          "address": good["address"], "date": "2026-11-30",
                          "whale_score": 6, "mock_price": DEMO_PRICES[good["address"]]})
        self.assertEqual(out["action"], "BUY")
        self.assertTrue(out["tx"].startswith("PAPER-"))
        self.assertEqual(len(self.store.get_open_positions()), 1)


class TestSchemas(unittest.TestCase):
    def test_rug_checker_rejects_bad_status(self):
        ok, errors = validate_rug_checker({
            "token": "X", "status": "MAYBE", "reasons": [], "risk_score": 10,
            "details": {"mint_renounced": True, "lp_locked": True,
                        "top_holder_pct": 0.1, "deployer_pct": 0.0}})
        self.assertFalse(ok)
        self.assertTrue(any("status" in e for e in errors))

    def test_sniper_rejects_missing_fields(self):
        ok, _ = validate_sniper({"token": "X", "action": "BUY"})
        self.assertFalse(ok)


class TestRiskManager(DeskTestBase):
    def test_take_50_at_3x(self):
        self.store.open_position("NeonCat", "NEON", "addr", 0.0012, 500.0, "PAPER-test")
        rm = RiskManager(config=self.cfg, store=self.store, llm=self.llm,
                         trader=self.trader, prices=self.prices)
        out = rm.run({"mock_prices": {"NeonCat": 0.00384}})  # 3.2x
        self.assertEqual(out["positions"][0]["action"], "TAKE_50")
        pos = self.store.get_position("NeonCat")
        self.assertAlmostEqual(pos["remaining_usd"], 250.0)

    def test_hard_stop_at_minus_50(self):
        self.store.open_position("NeonCat", "NEON", "addr", 0.0012, 500.0, "PAPER-test")
        rm = RiskManager(config=self.cfg, store=self.store, llm=self.llm,
                         trader=self.trader, prices=self.prices)
        out = rm.run({"mock_prices": {"NeonCat": 0.0005}})  # -58%
        self.assertEqual(out["positions"][0]["action"], "EXIT")
        self.assertIsNone(self.store.get_position("NeonCat"))


class TestPaperTrader(DeskTestBase):
    def test_hard_cap_enforced(self):
        res = self.trader.execute_buy("X", "X", "addr", 0.01, 501.0, "over cap")
        self.assertFalse(res["ok"])
        self.assertIn("cap", res["error"])

    def test_no_duplicate_position(self):
        self.assertTrue(self.trader.execute_buy("X", "X", "addr", 0.01, 100.0, "ok")["ok"])
        res = self.trader.execute_buy("X", "X", "addr", 0.01, 100.0, "dup")
        self.assertFalse(res["ok"])


class TestIdentity(DeskTestBase):
    """Two different mints can share a symbol. Verdicts, whale scores
    and sniper handoffs must be keyed by mint address, never by symbol.

    Regression test for 2026-12-09: two tokens both called "Retail"
    were scanned; the CLEAN one (risk 0) had its verdict overwritten
    by the DEAD one (liquidity $5), so the Sniper skipped a clean token.
    The reverse order would be worse: a DEAD verdict overwritten by
    CLEAN could let the Sniper buy a token that failed its checks.
    """

    _CLEAN_RUG = {"mint_renounced": True, "freeze_renounced": True,
                  "top_holder_pct": 0.02, "deployer_pct": 0.0,
                  "liquidity_usd": 50000, "lp_locked": True,
                  "lp_verifiable": True}
    _DEAD_RUG = {"mint_renounced": False, "freeze_renounced": True,
                 "top_holder_pct": 0.02, "deployer_pct": 0.0,
                 "liquidity_usd": 5, "lp_locked": False,
                 "lp_verifiable": True}

    def test_same_symbol_different_mints_keep_separate_verdicts(self):
        rug = RugChecker(config=self.cfg, store=self.store, llm=self.llm,
                         rpc=None, dex=None)
        sniper = Sniper(config=self.cfg, store=self.store, llm=self.llm,
                        trader=self.trader, prices=self.prices)
        clean_addr = "RETAlLCLEAN11111111111111111111111111111111"
        dead_addr = "RETAlLDEAD111111111111111111111111111111111"
        # Same symbol, different mints, checked in the order the
        # 2026-12-09 scan saw them: CLEAN first, DEAD second.
        rep_clean = rug.run({"token": "Retail", "address": clean_addr,
                             "date": "2026-12-09", "mock_rug": self._CLEAN_RUG})
        rep_dead = rug.run({"token": "Retail", "address": dead_addr,
                            "date": "2026-12-09", "mock_rug": self._DEAD_RUG})
        self.assertEqual(rep_clean["status"], "CLEAN")
        self.assertEqual(rep_dead["status"], "DEAD")
        # The store must still return each verdict by address.
        self.assertEqual(self.store.get_rug_report(clean_addr, "2026-12-09")["status"], "CLEAN")
        self.assertEqual(self.store.get_rug_report(dead_addr, "2026-12-09")["status"], "DEAD")
        # Sniper: DEAD mint is vetoed even with a perfect whale score...
        out_dead = sniper.run({"token": "Retail", "symbol": "RETAIL",
                               "address": dead_addr, "date": "2026-12-09",
                               "whale_score": 10, "mock_price": 0.001})
        self.assertEqual(out_dead["action"], "SKIP")
        # ...while the CLEAN mint with smart-money interest buys.
        out_clean = sniper.run({"token": "Retail", "symbol": "RETAIL",
                                "address": clean_addr, "date": "2026-12-09",
                                "whale_score": 6, "mock_price": 0.001})
        self.assertEqual(out_clean["action"], "BUY")

    def test_scout_skips_non_solana_profiles(self):
        """The DexScreener profiles feed is multi-chain; EVM profiles
        have no RugCheck report and fail closed, wasting scan slots."""
        from agents.scout import Scout

        class _FakeDex:
            # Reuse the real pair helpers; only the feed is faked.
            best_solana_pair = staticmethod(DexScreener.best_solana_pair)
            pair_snapshot = staticmethod(DexScreener.pair_snapshot)

            def latest_profiles(self):
                return True, [
                    {"chainId": "ethereum", "tokenAddress": "0xEVM11111111111111111111111111111111111111",
                     "symbol": "EvilEth"},
                    {"chainId": "solana", "tokenAddress": "SOL1111111111111111111111111111111111111111",
                     "symbol": "GoodOne"},
                    {"chainId": "bsc", "tokenAddress": "0xBSC1111111111111111111111111111111111111111",
                     "symbol": "BscCoin"},
                    {"chainId": "solana", "tokenAddress": "SOL2222222222222222222222222222222222222222",
                     "symbol": "GoodTwo"},
                ]

            def token_pairs(self, mint):
                return True, [{"chainId": "solana", "dexId": "raydium",
                               "pairAddress": "pair1", "priceUsd": "0.01",
                               "baseToken": {"symbol": "X"}, "quoteToken": {"symbol": "SOL"},
                               "liquidity": {"usd": 50000}, "volume": {"h24": 1000},
                               "priceChange": {"h24": 5}, "fdv": 100000,
                               "pairCreatedAt": 0}]

        scout = Scout(config=self.cfg, store=self.store, llm=self.llm, dex=_FakeDex())
        out = scout.run({"date": "2026-12-09"})
        addrs = [l["address"] for l in out["launches"]]
        self.assertEqual(addrs, ["SOL1111111111111111111111111111111111111111",
                                 "SOL2222222222222222222222222222222222222222"])


class TestDemoDay(unittest.TestCase):
    def test_full_demo_day_pipeline(self):
        """End-to-end demo day: every handoff validates, veto holds."""
        import tempfile
        tmp = tempfile.mkdtemp()
        desk = Desk.__new__(Desk)
        # Build a Desk pointed at a throwaway DB.
        import copy
        cfg_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "config.yaml")
        with open(cfg_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        cfg["paths"]["state_db"] = os.path.join(tmp, "demo.db")
        cfg["paths"]["daily_logs_dir"] = os.path.join(tmp, "logs")
        tmp_cfg = os.path.join(tmp, "config.yaml")
        with open(tmp_cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f)
        # Mirror a real project layout: the rules file must sit next to config.
        import shutil
        proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        shutil.copytree(os.path.join(proj, "rules"), os.path.join(tmp, "rules"))
        desk = Desk(tmp_cfg)
        handoffs = desk.run_day("2026-11-30", demo=True)
        self.assertEqual(len(handoffs["scout"]["launches"]), 3)
        # Handoffs are keyed by mint address, not symbol (see TestIdentity).
        self.assertEqual(handoffs["rug_checker"]["RUG11111111111111111111111111111111111111111"]["status"], "DEAD")
        self.assertEqual(handoffs["rug_checker"]["NEON1111111111111111111111111111111111111111"]["status"], "CLEAN")
        self.assertEqual(handoffs["sniper"]["NEON1111111111111111111111111111111111111111"]["action"], "BUY")
        self.assertEqual(handoffs["sniper"]["MOON1111111111111111111111111111111111111111"]["action"], "SKIP")
        self.assertEqual(handoffs["risk_manager"]["positions"][0]["action"], "TAKE_50")
        self.assertTrue(desk.veto_test("2026-11-30"))
        desk.store.close()


if __name__ == "__main__":
    unittest.main()
