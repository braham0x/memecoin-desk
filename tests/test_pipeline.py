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
        self.assertEqual(handoffs["rug_checker"]["RugPull Inu"]["status"], "DEAD")
        self.assertEqual(handoffs["rug_checker"]["NeonCat"]["status"], "CLEAN")
        self.assertEqual(handoffs["sniper"]["NeonCat"]["action"], "BUY")
        self.assertEqual(handoffs["sniper"]["SlowMoon"]["action"], "SKIP")
        self.assertEqual(handoffs["risk_manager"]["positions"][0]["action"], "TAKE_50")
        self.assertTrue(desk.veto_test("2026-11-30"))
        desk.store.close()


if __name__ == "__main__":
    unittest.main()
