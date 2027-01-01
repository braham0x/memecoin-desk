# Ink Trader (chain 57073)

Full live-ready memecoin trader + paper mode. **Paper is default. Live only when wallet funded + Braham says go.**

## Rules
- Hookit low-cap coins only: mcap $5k–$30k (prefer ≤$15k), ETH-quoted, vol24 ≥ $1k, trades24 ≥ 15,
  age 1h–72h, buy%24 ≥45, no chasing (+150%/24h or +80%/1h = reject)
- Rug veto fail-closed: factory+hook allowlist (LP locked by design), holders ≥30, top holder ≤10%,
  bytecode danger-function scan (mint/pause/setTax/blacklist), fixed ~1B supply,
  buy+sell simulation via HookitRouterV3 quote (roundtrip loss >15% = reject; catches tax/honeypot)
- $1/trade, max 5 open. **Stagnation rotation (Braham 2027-01-01): not moving = dispose, buy again.**
  Age >6h + peak <1.2x + current <1.0x (or dead volume/momentum) sells and refills the slot same
  cycle; early-dead (age >2h, peak <1.1x, current <0.85x) rotates faster. Ladder/winner positions
  never rotated. Disposed tokens on 24h rebuy cooldown. Every buy logs a thesis line. Two exit options; **Braham picked Option B on 2026-12-31 — B is now default**
  for open paper positions, future paper runs, the 5-min loop, and live when funded:
  - **Option A / classic (original, selectable):** sell half at 3x, cut -50%, trailing -35% from peak after 1.5x
  - **Option B / moon ladder (DEFAULT):** sell 25% at 3x, sell 25% at 10x, remaining 50% rides
    trailing -35% from peak (for 20x/50x/70x), cut -50% anytime. If price gaps straight past 10x,
    both 25% stages sell together (50% total), moonbag keeps riding.
  - Selectable per run (`--exit-option A|B`, or env `INK_EXIT_OPTION`) and stored per position
    (`exit_option`, `ladder_stage`, `orig_tokens`, `orig_cost_usd`). A run's option applies to NEW
    positions; open positions keep their own option unless `--apply-exit-option-to-open` is also
    passed (positions with a partial exit already taken are never switched mid-ladder).
    Paper positions IOI/BEARINK/INKIO switched to Option B 2026-12-31 (`--apply-exit-option-to-open`).
- GoPlus does not support Ink; Blockscout API unreachable from VM (403) — own rug module above instead.
  Holder/LP data from Hookit indexer + factory/hook provenance.

## Run
```
.venv/bin/python ink_trader/trader.py scan          # candidates only
.venv/bin/python ink_trader/trader.py run           # PAPER, Option B moon ladder (default)
.venv/bin/python ink_trader/trader.py run --exit-option A   # PAPER, new positions on classic
.venv/bin/python ink_trader/trader.py run --exit-option B --apply-exit-option-to-open  # switch open too
.venv/bin/python ink_trader/trader.py status
.venv/bin/python -m unittest ink_trader.test_exit_options   # both exit options' logic tests
.venv/bin/python ink_trader/trader.py run --live    # REAL money, Option B default — funded wallet + Braham go only
.venv/bin/python ink_trader/trader.py run --live --exit-option A  # live + classic for new buys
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

## Selection scoring (early + lore, 2026-12-31)
Pre-filter still $5k–$40k mcap / vol / trades, but candidates are pre-sorted and ranked by
early+momentum+lore, not raw volume: age 1–6h scores highest (sniper window <1h still vetoed),
then 6–24h, decaying to 0 by 7d. Lore score 0–20 from Hookit metadata: image, description,
X/Twitter link, Telegram link, website link, metadataURI, dev-buy completed. Holders, buy%,
moderate 1h momentum (+5–80%) add; roundtrip loss subtracts. Lore never overrides rug veto.

## Continuous paper loop (every 5 min)
`ink_trader/paper_loop.sh` runs a paper check every 300s with `--exit-option B` (cycle ~3.5min, `timeout 280`,
flock in trader.py prevents overlap), logs to `ink_trader/paper_loop.log`, pid in
`ink_trader/paper_loop.pid`. Paper only — never `--live`. systemd user bus unavailable on
this VM; `ink_trader/watchdog.sh` restarts the loop if dead (call it from any periodic check).
