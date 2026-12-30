# Ink Trader (chain 57073)

Full live-ready memecoin trader + paper mode. **Paper is default. Live only when wallet funded + Braham says go.**

## Rules
- Hookit low-cap coins only: mcap $5k–$40k, ETH-quoted, vol24 ≥ $3k, trades24 ≥ 30, age 1h–14d
- Rug veto fail-closed: factory+hook allowlist (LP locked by design), holders ≥30, top holder ≤10%,
  bytecode danger-function scan (mint/pause/setTax/blacklist), fixed ~1B supply,
  buy+sell simulation via HookitRouterV3 quote (roundtrip loss >25% = reject; catches tax/honeypot)
- $1/trade, max 3 open, sell half at 3x, cut -50%, trailing -35% from peak after 1.5x
- GoPlus does not support Ink; Blockscout API unreachable from VM (403) — own rug module above instead.
  Holder/LP data from Hookit indexer + factory/hook provenance.

## Run
```
.venv/bin/python ink_trader/trader.py scan          # candidates only
.venv/bin/python ink_trader/trader.py run           # PAPER: exits + entries, P/L in state.json
.venv/bin/python ink_trader/trader.py status
.venv/bin/python ink_trader/trader.py run --live    # REAL money — funded wallet + Braham go only
```
Paper fills use real router quotes (hook fees + slippage included). Every would-be buy/sell logged
with timestamps in `state.json` history (gitignored runtime state).

## Go live (Braham)
1. Create a fresh EVM hot wallet, back it up himself. Key goes ONLY in
   `~/.config/memecoin-desk/ink-key.txt` (chmod 600) or env `INK_PRIVATE_KEY` — never repo/chat.
2. Fund it on **Ink chain (57073)** with **ETH**: ~$5 = 3 × $1 trades + $0.50 gas reserve + buffer.
   At ETH ~$1,586 that's ~0.0032 ETH; send **0.004 ETH** to be safe. Gas per swap well under $0.01.
   Routes: Kraken ETH withdrawal to Ink (cheapest), or Across/Relay bridge from Base/Arbitrum/OP.
3. Say go → `run --live`. Executor re-simulates buy+sell, checks balance+reserve, signs EIP-1559
   swaps via HookitRouterV3 `0x163e77A0Ac77dC88c918527038feac6E8AEB80E8`, exact-amount approvals for sells.

Kill criteria: paper/live bankroll -50% with no 3x = stop; any unsellable buy = pause + rug fix.
