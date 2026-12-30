# X Layer Callouts (Pump.fun) — LOW-CAP mode
Scanner only — NO trades, NO posting. Pump terms ban bot callouts; Braham (@MaxDramaticPig) manually buys ~$1 + posts in app.
Run: python3 xlayer_callouts/scanner.py <output.json> [--check 40]
Sources: GeckoTerminal x-layer trending/new/top pools (5 pages each), GoPlus token_security chain 196.
Gates (fail-closed, Braham 2026-12-30): mcap $5k-$40k (prefer $5k-$30k in ranking), liq>=$4k, liq/mcap>=0.25,
vol24>=$10k, vol1h>=$500, >=10 buys + >=8 buyers/1h, buys/sells>=0.7, pool age>=2h,
no parabolic +150%/1h or +300%/24h, no dumping -35%/1h, wash vol24/liq<=20x, flat-price+vol1h>liq rejected,
no honeypot/cannot-sell/hidden-owner/pausable/blacklist/proxy, tax<=10%, no mintable+owner,
tokenized-stock/wrapped and known ticker collisions (e.g. fake XDOG) rejected.
Note: GoPlus chain 196 returns no holder_count/LP data (holders=0 means UNKNOWN, verify via Gecko/explorer before calling).
Max 3 candidates/run, max 2 calls/day. Track entry mcap + 1/4/24/48h max gain + reward in tracker.csv.
