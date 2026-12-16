"""Tests for the RugCheck.xyz wiring — client, summarise, and the
Rug Checker live path (mocked network, mocked brain).

Run:  .venv/bin/python -m unittest discover -s tests -v
All tests run in paper/mock mode against a throwaway SQLite DB.
No network, no keys, no real money.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml

from agents.rug_checker import RugChecker
from llm.client import BrainClient
from state.store import Store
from tools.dexscreener import DexScreener
from tools.rugcheck import RugCheck


def _test_config(tmp: str) -> dict:
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["brain"]["mock_mode"] = True
    cfg["paths"]["state_db"] = os.path.join(tmp, "test.db")
    cfg["paths"]["daily_logs_dir"] = os.path.join(tmp, "logs")
    return cfg


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


# ------------------------------------------------------------- canned reports
def _market(lp_locked_pct, lp_burned=None, market_type="pump_fun_amm",
            pubkey="MKT111111111111111111111111111111111111111"):
    lp = {"lpLockedPct": lp_locked_pct, "lpLocked": 1, "lpUnlocked": 0}
    if lp_burned is not None:
        lp["lpBurned"] = lp_burned
    return {"pubkey": pubkey, "marketType": market_type,
            "mintLP": "LP1111111111111111111111111111111111111111",
            "liquidityA": "LQA1111111111111111111111111111111111111111",
            "liquidityB": "LQB1111111111111111111111111111111111111111",
            "lp": lp}


def _holder(address, owner, pct):
    return {"address": address, "owner": owner, "pct": pct}


def _report(*, mint_auth=None, freeze_auth=None, markets=None,
            holders=None, known=None, risks=None, score_normalised=1,
            total_market_liquidity=None):
    rep = {
        "mintAuthority": mint_auth,
        "freezeAuthority": freeze_auth,
        "markets": markets if markets is not None else [],
        "topHolders": holders if holders is not None else [],
        "knownAccounts": known if known is not None else {},
        "risks": risks if risks is not None else [],
        "score": score_normalised * 100,
        "score_normalised": score_normalised,
    }
    if total_market_liquidity is not None:
        rep["totalMarketLiquidity"] = total_market_liquidity
    return rep


CLEAN_REPORT = _report(
    markets=[_market(100)],
    holders=[_holder("U1111111111111111111111111111111111111111",
                     "W1111111111111111111111111111111111111111", 1.5),
             _holder("U2222222222222222222222222222222222222222",
                     "W2222222222222222222222222222222222222222", 0.8)],
    known={"MKT111111111111111111111111111111111111111": {"name": "Pump", "type": "AMM"}},
)

# A pump.fun bonding curve holding ~97% — infrastructure, not a whale.
AMM_HEAVY_REPORT = _report(
    markets=[_market(100, market_type="pump_fun",
                     pubkey="AMM11111111111111111111111111111111111111")],
    holders=[_holder("TA1111111111111111111111111111111111111111",
                     "AMM11111111111111111111111111111111111111", 97.8),
             _holder("U1111111111111111111111111111111111111111",
                     "W1111111111111111111111111111111111111111", 0.5)],
    known={"AMM11111111111111111111111111111111111111": {"name": "Pump Fun", "type": "AMM"}},
)

UNLOCKED_REPORT = _report(
    markets=[_market(0)],
    holders=[_holder("U1111111111111111111111111111111111111111",
                     "W1111111111111111111111111111111111111111", 1.5)],
)

NO_MARKET_REPORT = _report(
    markets=[],
    holders=[_holder("U1111111111111111111111111111111111111111",
                     "W1111111111111111111111111111111111111111", 1.5)],
)

MINT_AUTH_REPORT = _report(
    mint_auth="AUTH111111111111111111111111111111111111111",
    markets=[_market(100)],
    holders=[_holder("U1111111111111111111111111111111111111111",
                     "W1111111111111111111111111111111111111111", 1.5)],
)


class TestRugCheckClient(unittest.TestCase):
    def test_get_report_success(self):
        with patch("tools.rugcheck.requests.get",
                   return_value=FakeResponse(200, CLEAN_REPORT)) as get:
            rc = RugCheck(retry_backoff_secs=0)
            self.assertEqual(rc.get_report("MINT"), CLEAN_REPORT)
            self.assertEqual(get.call_count, 1)

    def test_get_report_retries_once_on_429_then_succeeds(self):
        with patch("tools.rugcheck.requests.get",
                   side_effect=[FakeResponse(429), FakeResponse(200, CLEAN_REPORT)]) as get:
            rc = RugCheck(retry_backoff_secs=0)
            self.assertEqual(rc.get_report("MINT"), CLEAN_REPORT)
            self.assertEqual(get.call_count, 2)

    def test_get_report_returns_none_on_persistent_500(self):
        with patch("tools.rugcheck.requests.get",
                   side_effect=[FakeResponse(500), FakeResponse(500)]) as get:
            rc = RugCheck(retry_backoff_secs=0)
            self.assertIsNone(rc.get_report("MINT"))
            self.assertEqual(get.call_count, 2)

    def test_get_report_returns_none_on_404_without_retry(self):
        with patch("tools.rugcheck.requests.get",
                   return_value=FakeResponse(404)) as get:
            rc = RugCheck(retry_backoff_secs=0)
            self.assertIsNone(rc.get_report("MINT"))
            self.assertEqual(get.call_count, 1)

    def test_get_report_returns_none_on_network_error(self):
        import requests
        with patch("tools.rugcheck.requests.get",
                   side_effect=requests.RequestException("down")):
            rc = RugCheck(retry_backoff_secs=0)
            self.assertIsNone(rc.get_report("MINT"))


class TestSummarise(unittest.TestCase):
    def test_locked_lp_passes(self):
        s = RugCheck.summarise(CLEAN_REPORT)
        self.assertTrue(s["lp_locked"])
        self.assertTrue(s["lp_verifiable"])
        self.assertEqual(s["lp_locked_pct"], 100)
        self.assertTrue(s["mint_authority"] is None)
        self.assertAlmostEqual(s["top_holder_pct"], 0.015)

    def test_bonding_curve_lp_counts(self):
        s = RugCheck.summarise(AMM_HEAVY_REPORT)
        self.assertTrue(s["lp_locked"])
        self.assertTrue(s["lp_verifiable"])

    def test_unlocked_lp_is_not_locked_but_verifiable(self):
        s = RugCheck.summarise(UNLOCKED_REPORT)
        self.assertFalse(s["lp_locked"])
        self.assertTrue(s["lp_verifiable"])
        self.assertEqual(s["lp_locked_pct"], 0)

    def test_no_markets_is_unverifiable(self):
        s = RugCheck.summarise(NO_MARKET_REPORT)
        self.assertFalse(s["lp_locked"])
        self.assertFalse(s["lp_verifiable"])
        self.assertIsNone(s["lp_locked_pct"])

    def test_pump_amm_excluded_from_holder_concentration(self):
        s = RugCheck.summarise(AMM_HEAVY_REPORT)
        self.assertAlmostEqual(s["top_holder_pct_raw"], 0.978)
        self.assertAlmostEqual(s["top_holder_pct"], 0.005)

    def test_burned_lp_counts_as_locked(self):
        s = RugCheck.summarise(_report(markets=[_market(0, lp_burned=12345)]))
        self.assertTrue(s["lp_locked"])

    def test_risk_points_from_risks_and_score(self):
        rep = _report(
            risks=[{"name": "Bad thing", "level": "danger", "score": 500},
                   {"name": "Mild thing", "level": "warn", "score": 100}],
            score_normalised=80)
        s = RugCheck.summarise(rep)
        self.assertEqual(s["risk_points"], 25)  # 10 + 5, +10 for score >= 70
        self.assertEqual(s["risks"], ["Bad thing", "Mild thing"])

    def test_total_market_liquidity_passthrough(self):
        s = RugCheck.summarise(_report(total_market_liquidity=1490.17))
        self.assertAlmostEqual(s["total_market_liquidity_usd"], 1490.17)
        self.assertIsNone(RugCheck.summarise(_report())["total_market_liquidity_usd"])


# ------------------------------------------------------- Rug Checker live path
class FakeDex(DexScreener):
    """DexScreener that returns one canned Solana pair per mint."""

    def __init__(self, liquidity_usd: float):
        super().__init__("https://example.invalid")
        self._liquidity = liquidity_usd

    def token_pairs(self, mint: str):
        pair = {"chainId": "solana", "pairAddress": "PAIR",
                "dexId": "pumpfun", "baseToken": {"symbol": "T"},
                "priceUsd": "0.001", "liquidity": {"usd": self._liquidity},
                "volume": {"h24": 1000.0}, "priceChange": {"h24": 5.0},
                "fdv": 100000.0, "pairCreatedAt": 1700000000000}
        return True, [pair]


class FakeDexNoPairs(DexScreener):
    """DexScreener with no pair for the token (bonding curve not listed)."""

    def __init__(self):
        super().__init__("https://example.invalid")

    def token_pairs(self, mint: str):
        return True, []


class FakeRugCheck:
    def __init__(self, reports: dict):
        self.reports = reports

    def get_report(self, mint: str):
        return self.reports.get(mint)


class TestRugCheckerLivePath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = _test_config(self.tmp)
        self.store = Store(self.cfg["paths"]["state_db"], self.cfg["paths"]["daily_logs_dir"])
        self.llm = BrainClient(self.cfg)

    def tearDown(self):
        self.store.close()

    def _checker(self, reports, liquidity_usd=25000.0):
        return RugChecker(config=self.cfg, store=self.store, llm=self.llm,
                          rpc=None, dex=FakeDex(liquidity_usd),
                          rugcheck=FakeRugCheck(reports))

    def test_locked_lp_passes(self):
        rug = self._checker({"MINT": CLEAN_REPORT})
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "CLEAN")
        self.assertTrue(out["details"]["lp_locked"])

    def test_unlocked_lp_is_dead(self):
        rug = self._checker({"MINT": UNLOCKED_REPORT})
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "DEAD")
        self.assertTrue(any("unlocked" in r for r in out["reasons"]))

    def test_pump_amm_excluded_from_holder_concentration(self):
        rug = self._checker({"MINT": AMM_HEAVY_REPORT})
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "CLEAN")
        self.assertAlmostEqual(out["details"]["top_holder_pct"], 0.005)
        self.assertAlmostEqual(out["details"]["top_holder_pct_raw"], 0.978)

    def test_api_failure_fails_closed(self):
        rug = self._checker({})  # get_report returns None for every mint
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "DEAD")
        self.assertIn("tool failure", "; ".join(out["reasons"]))

    def test_mint_authority_is_dead(self):
        rug = self._checker({"MINT": MINT_AUTH_REPORT})
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "DEAD")
        self.assertTrue(any("mint authority" in r for r in out["reasons"]))

    def test_no_market_data_fails_closed(self):
        rug = self._checker({"MINT": NO_MARKET_REPORT})
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "DEAD")
        self.assertTrue(any("unverifiable" in r for r in out["reasons"]))

    def test_low_liquidity_still_dead(self):
        rug = self._checker({"MINT": CLEAN_REPORT}, liquidity_usd=5000.0)
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "DEAD")
        self.assertTrue(any("liquidity" in r for r in out["reasons"]))

    def test_rugcheck_liquidity_fallback_when_dexscreener_blind(self):
        # DexScreener has no pair, but RugCheck reports $1,490 total
        # market liquidity — below the $20k minimum, so DEAD.
        rep = _report(markets=[_market(100)],
                      holders=[_holder("U1111111111111111111111111111111111111111",
                                       "W1111111111111111111111111111111111111111", 1.5)],
                      total_market_liquidity=1490.17)
        rug = RugChecker(config=self.cfg, store=self.store, llm=self.llm,
                         rpc=None, dex=FakeDexNoPairs(),
                         rugcheck=FakeRugCheck({"MINT": rep}))
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "DEAD")
        self.assertTrue(any("liquidity $1,490" in r for r in out["reasons"]))

    def test_dexscreener_liquidity_wins_over_fallback(self):
        # DexScreener says $25k; RugCheck's $1,000 fallback must not override it.
        rep = _report(markets=[_market(100)],
                      holders=[_holder("U1111111111111111111111111111111111111111",
                                       "W1111111111111111111111111111111111111111", 1.5)],
                      total_market_liquidity=1000.0)
        rug = self._checker({"MINT": rep}, liquidity_usd=25000.0)
        out = rug.run({"token": "T", "address": "MINT", "date": "2026-12-07"})
        self.assertEqual(out["status"], "CLEAN")


if __name__ == "__main__":
    unittest.main()
