#!/usr/bin/env python3
"""Exit Option A (classic, default) vs Option B (moon ladder) logic tests. Run: python3 -m unittest ink_trader.test_exit_options"""
import copy, unittest
from ink_trader.trader import decide_exit, migrate_position, normalize_exit_option

def pos(option="A", tokens=1000, peak=1.0, **kw):
    p = dict(symbol="T", tokens=tokens, cost_usd=1.0, peak_mult=peak, half_sold=False, exit_option=option)
    p.update(kw); return migrate_position(p)

class TestOptionAClassic(unittest.TestCase):
    def test_default_is_a(self):
        p = migrate_position(dict(tokens=1000, cost_usd=1.0, half_sold=False))
        self.assertEqual(p["exit_option"], "A")
    def test_half_at_3x(self):
        d = decide_exit(pos("A"), 3.0)
        self.assertEqual((d["action"], d["tokens"]), ("TAKE_HALF", 500))
    def test_no_second_half(self):
        self.assertIsNone(decide_exit(pos("A", tokens=500, peak=3.0, half_sold=True), 3.2))
    def test_cut_50(self):
        d = decide_exit(pos("A"), 0.5)
        self.assertEqual((d["action"], d["frac"]), ("CUT", 1.0))
    def test_trailing_after_1p5(self):
        d = decide_exit(pos("A", peak=2.0, half_sold=True), 1.3)  # <=2*0.65
        self.assertEqual(d["action"], "TRAIL_EXIT")
    def test_hold(self):
        self.assertIsNone(decide_exit(pos("A", peak=1.2), 1.1))

class TestOptionBMoon(unittest.TestCase):
    def test_25_at_3x(self):
        d = decide_exit(pos("B"), 3.0)
        self.assertEqual((d["action"], d["tokens"], d["new_stage"]), ("LADDER_3X", 250, 1))
    def test_25_orig_at_10x(self):
        p = pos("B", tokens=750, peak=10.0, ladder_stage=1, orig_tokens=1000, orig_cost_usd=1.0)
        d = decide_exit(p, 10.0)
        self.assertEqual((d["action"], d["tokens"], d["new_stage"]), ("LADDER_10X", 250, 2))
        self.assertAlmostEqual(d["frac"], 1/3)
    def test_gap_past_10x_combines(self):
        d = decide_exit(pos("B"), 12.0)
        self.assertEqual((d["action"], d["tokens"], d["new_stage"]), ("LADDER_3X_10X", 500, 2))
    def test_moonbag_rides_no_early_trail(self):
        # stage 1, peak 9x, dropped >35% but above cut: still rides toward 10x
        p = pos("B", tokens=750, peak=9.0, ladder_stage=1, orig_tokens=1000, orig_cost_usd=1.0)
        self.assertIsNone(decide_exit(p, 5.0))
    def test_moonbag_trailing(self):
        p = pos("B", tokens=500, peak=20.0, ladder_stage=2, orig_tokens=1000, orig_cost_usd=1.0)
        d = decide_exit(p, 13.0)  # <=20*0.65
        self.assertEqual((d["action"], d["tokens"]), ("TRAIL_EXIT", 500))
    def test_cut_anytime(self):
        self.assertEqual(decide_exit(pos("B"), 0.49)["action"], "CUT")
        p = pos("B", tokens=750, peak=4.0, ladder_stage=1, orig_tokens=1000, orig_cost_usd=1.0)
        self.assertEqual(decide_exit(p, 0.5)["action"], "CUT")

class TestMigration(unittest.TestCase):
    def test_legacy_ioi_shape(self):
        p = migrate_position(dict(symbol="IOI", tokens=37332063749699962171422, cost_usd=1.0, half_sold=False))
        self.assertEqual(p["exit_option"], "A"); self.assertEqual(p["ladder_stage"], 0)
        self.assertEqual(p["orig_tokens"], 37332063749699962171422); self.assertEqual(p["orig_cost_usd"], 1.0)
    def test_aliases(self):
        self.assertEqual(normalize_exit_option("classic"), "A")
        self.assertEqual(normalize_exit_option("moon"), "B")
        with self.assertRaises(ValueError): normalize_exit_option("C")

if __name__ == "__main__":
    unittest.main()
