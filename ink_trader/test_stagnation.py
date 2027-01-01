#!/usr/bin/env python3
"""Stagnation rotation tests (Braham 2027-01-01: not moving = dispose, buy again)."""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import datetime, timezone, timedelta
from ink_trader.trader import decide_stagnation, thesis

def pos(age_h, peak, stage=0):
    return dict(symbol="X", entry_ts=(datetime.now(timezone.utc)-timedelta(hours=age_h)).isoformat(),
                peak_mult=peak, ladder_stage=stage, half_sold=False)

cases = [
    # (pos, mult, coin, should_rotate, label)
    (pos(35, 1.01), 0.99, None, True,  "BEARINK-like: old, peak 1.01, under 1x"),
    (pos(20, 1.00), 0.82, None, True,  "INKIO-like: old, never moved"),
    (pos(35, 1.47), 1.47, None, False, "IOI-like: moved to 1.47x, keep"),
    (pos(35, 1.30), 0.95, None, False, "peaked 1.3x then dipped: it moved, keep"),
    (pos(3, 1.02), 0.95, None, False,  "young 3h, give it time"),
    (pos(3, 1.05), 0.80, None, True,   "early-dead: 3h, peak 1.05, 0.80x"),
    (pos(10, 1.10), 1.05, {"volume24h": 500, "trades24h": 5, "change24h": 0}, True, "dead flow"),
    (pos(10, 1.10), 1.05, {"volume24h": 9000, "trades24h": 200, "change24h": 20}, False, "alive flow above 1x"),
    (pos(10, 1.10, stage=1), 0.90, None, False, "ladder stage taken, never rotate"),
    (pos(10, 1.10), 0.90, {"volume24h": 9000, "trades24h": 200, "change24h": -40}, True, "stagnant+bleeding"),
]
fails = 0
for p, mult, coin, want, label in cases:
    got = decide_stagnation(p, mult, coin=coin)
    ok = bool(got) == want
    print(("PASS" if ok else "FAIL"), label, "->", got)
    fails += 0 if ok else 1

t = thesis(dict(symbol="INKTERNS", age_h=22.3, mcap=8141, vol24=13641, change24h=64.6,
                change1h=5.0, holders_indexed=150, buy_pct24=60, top_holder_pct=2.93,
                lore_score=9, lore_tags=["image", "desc"], sim={"roundtrip_loss_pct": 7.87}, rank=82.7))
print("thesis:", t)
assert "why:" in t and "low mcap" in t
print(f"\n{len(cases)+1-fails}/{len(cases)+1} pass")
sys.exit(1 if fails else 0)
