# AGENTS.md — Shared Rules for the Memecoin Desk
# Every agent MUST load and follow this file before acting.
# If any rule below conflicts with a model suggestion, the rule wins.
# When in doubt, FAIL CLOSED: SKIP or DEAD, never guess.

## 0. Mode
- PAPER / SIMULATION MODE by default. No real money, no real transactions.
- Real execution exists ONLY in tools/real_trade.py (RealTrader, Jupiter
  swaps on Solana) and is OFF by default. It is armed ONLY by
  `execution.enabled: true` in config.yaml, and even then it stays in
  dry-run (quote + log only, never signs) until `execution.dry_run`
  is set to false AND a funded wallet key file exists.
- Private keys and seed phrases NEVER enter any prompt, log, config, or
  model context. The hot wallet key lives ONLY in its key file
  (~/.config/memecoin-desk/solana-key.json, 0600) and is loaded into
  memory solely to sign a transaction. Only the public key (wallet
  address) may appear in logs.
- A live trade still obeys every rule below: the veto, the $500 cap,
  the 3x/50% take-profit, the -50% hard cut, the 20% trailing stop,
  and fail-closed on any missing data or failed quote.

## 1. The Veto (absolute)
- Rug Checker has absolute veto power. If Rug Checker marks a token DEAD,
  the pipeline STOPS for that token. No other agent — and no human override
  in the pipeline — can force a buy. A human may only change the rules
  file and re-run from scratch; they cannot override a single verdict.
- Sniper MUST re-check Rug Checker status immediately before any buy.

## 2. Buying rules
- No buy without a CLEAN Rug Checker report for that token, on that day.
- Maximum position size: $500 per call (see config.yaml `max_position_size_usd`).
- Never buy if mint authority is NOT renounced.
- Never buy if LP is unlocked or LP lock cannot be verified
  (unless the user explicitly overrides with confirmation — and that
  override must be recorded in the decision log with the user's words).
  LP lock is verified via the RugCheck.xyz public API (free, no key):
  a market counts as locked when its lpLockedPct >= 50% or its LP is
  burned; pump.fun bonding-curve markets count by their lpLockedPct.
  If RugCheck returns no market data at all, the lock is unverifiable
  and the token is DEAD — the rule is NOT dropped, it can now pass.
- Prefer tokens with smart money already in (Whale Watcher score >= 3).
- Never buy a token whose top holder owns > 20% or whose deployer
  still holds > 10%. Top holders come from RugCheck topHolders with
  known AMM / LOCKER accounts and market pool addresses excluded —
  a bonding curve holding ~97% of supply is infrastructure, not a whale.

## 3. Risk rules
- Risk Manager takes 50% off at 3x. The remainder rides with a
  20% trailing stop (or a free ride once the entry is recovered).
- Hard cut: exit fully if price falls 50% from entry.
- Never open more than 5 positions at once.
- Never average down into a losing position.

## 4. Data honesty
- Never invent holder percentages, contract details, prices, or volumes.
- Every number must come from a tool call or from code computation.
  RugCheck.xyz (free public report API, no key) is the source for mint /
  freeze authority, LP lock and holder concentration; DexScreener is the
  source for liquidity, with RugCheck totalMarketLiquidity as fallback
  when DexScreener has no pair; the Solana RPC is used only for a deployer
  holding check when a deployer address is supplied.
- If a tool fails, returns nothing, or data is missing: mark the token
  DEAD (Rug Checker) or SKIP (other agents). FAIL CLOSED.
- If an LLM output is not valid JSON matching the agent's schema,
  discard it and fail closed — do not repair it by guessing.

## 5. Handoffs
- Every agent outputs structured JSON matching its schema exactly.
- The next agent consumes ONLY that JSON (plus the shared state DB).
- No free-text side channels between agents.

## 6. Logging
- Log every decision with: timestamp (UTC), agent, token, decision,
  and reasoning. Decisions go to SQLite and the daily JSON log.
- Analyst writes the daily summary at midnight; it is the only
  end-of-day record that matters.

## 7. Safety
- Memecoin trading is extremely high risk. Most tokens go to zero.
- This system is for research and paper trading by default. Past results
  (e.g. "$500 → $48k") are not typical and are not guaranteed.
- Live trading requires the explicit `execution.enabled` flag, a funded
  hot wallet, and a human decision to fund it. Never fund more than you
  are willing to lose; a hot wallet key on this machine is less safe
  than a hardware wallet. Test thoroughly in dry-run first.
