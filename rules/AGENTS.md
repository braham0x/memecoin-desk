# AGENTS.md — Shared Rules for the Memecoin Desk
# Every agent MUST load and follow this file before acting.
# If any rule below conflicts with a model suggestion, the rule wins.
# When in doubt, FAIL CLOSED: SKIP or DEAD, never guess.

## 0. Mode
- PAPER / SIMULATION MODE ONLY. No real money, no real transactions.
- Private keys and seed phrases NEVER enter any prompt, log, config, or
  model context. Execution happens only through the paper-trade module.
- There is no real-execution code path in this project.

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
- Prefer tokens with smart money already in (Whale Watcher score >= 3).
- Never buy a token whose top holder owns > 20% or whose deployer
  still holds > 10%.

## 3. Risk rules
- Risk Manager takes 50% off at 3x. The remainder rides with a
  20% trailing stop (or a free ride once the entry is recovered).
- Hard cut: exit fully if price falls 50% from entry.
- Never open more than 5 positions at once.
- Never average down into a losing position.

## 4. Data honesty
- Never invent holder percentages, contract details, prices, or volumes.
- Every number must come from a tool call or from code computation.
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
- This system is for research and paper trading. Past results
  (e.g. "$500 → $48k") are not typical and are not guaranteed.
- Test thoroughly before any real capital is considered — and real
  capital requires a separate, audited execution path, a hardware
  wallet or restricted hot wallet, and explicit human approval.
