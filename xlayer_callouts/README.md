# X Layer Callouts (Pump.fun)
Scanner only — NO trades, NO posting. Pump terms ban bot callouts; Braham (@MaxDramaticPig) manually buys ~$1 + posts in app.
Run: python3 xlayer_callouts/scanner.py <output.json>
Sources: GeckoTerminal x-layer trending/new pools, GoPlus token_security chain 196.
Gates (fail-closed): liq>=$20k, mcap $50k-$10M, no honeypot/cannot-sell/hidden-owner/pausable/blacklist/proxy, tax<=10%, no mintable+owner, no parabolic +300%/1h, wash vol/liq<=30x.
Note: GoPlus chain 196 returns no holder_count/LP data (holders=0 means UNKNOWN, verify via explorer/Gecko before calling).
Max 2 candidates/day. Track entry mcap + 1/4/24/48h max gain + reward in tracker.csv.
