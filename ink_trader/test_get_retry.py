#!/usr/bin/env python3
"""get() must survive Hookit IncompleteRead truncation (2026-12-31 paper loop)."""
import http.client, io, json, os, sys, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ink_trader.trader as t

def run_case(name, side_effects, expect):
    calls = {"n": 0}
    orig_fetch, orig_sleep = t._fetch_json, t.time.sleep
    t.time.sleep = lambda s: None
    def fake(url, timeout):
        calls["n"] += 1
        eff = side_effects[min(calls["n"] - 1, len(side_effects) - 1)]
        if isinstance(eff, Exception): raise eff
        return eff
    t._fetch_json = fake
    try:
        try:
            got = t.get("https://example.invalid/x")
            assert expect == got, (name, got, expect)
        except Exception as e:
            assert expect is type(e), (name, type(e), expect)
        print(f"PASS {name} calls={calls['n']}")
    finally:
        t._fetch_json, t.time.sleep = orig_fetch, orig_sleep

run_case("incomplete-then-ok",
         [http.client.IncompleteRead(b"partial"), {"ok": True}], {"ok": True})
run_case("urlerror-then-ok",
         [urllib.error.URLError("reset"), {"ok": 1}], {"ok": 1})
run_case("truncated-json-then-ok",
         [json.JSONDecodeError("Expecting value", "{", 1), {"pools": []}], {"pools": []})
run_case("404-fails-fast",
         [urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b""))],
         urllib.error.HTTPError)
run_case("500-then-ok",
         [urllib.error.HTTPError("u", 502, "bad gw", {}, io.BytesIO(b"")), {"ok": 2}],
         {"ok": 2})
run_case("persistent-incomplete-raises",
         [http.client.IncompleteRead(b"x")], http.client.IncompleteRead)
print("ALL PASS")
