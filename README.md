# Memecoin Desk — Multi-Agent Paper Trading Desk

A production-grade, modular multi-agent memecoin trading desk inspired by
the Gemini 4 Neon "Memecoin Desk" architecture. Six specialised agents,
strict JSON handoffs, hard risk rules, and a Rug Checker with absolute
veto power. **Paper / simulation mode only.**

> ⚠️ **WARNING — READ FIRST**
> Memecoin trading is **extremely high risk. Most tokens go to zero.**
> This system is for **research and paper trading**. Past results
> (e.g. "$500 → $48k") are **not typical and are not guaranteed**.
> **Never share private keys or seed phrases.** Test thoroughly before
> any real capital is considered — and real capital requires a separate,
> audited execution path, a hardware wallet or restricted hot wallet,
> and explicit human approval. There is **no real-trading code** in
> this project on purpose.

## Architecture

```
main_orchestrator.py      fixed daily schedule, routes JSON, enforces veto
rules/AGENTS.md           shared rules every agent loads first
config.yaml               all tunables (size, schedule, thresholds, model)
agents/                   Scout, RugChecker, WhaleWatcher, Sniper,
                          RiskManager, Analyst (+ base + JSON schemas)
tools/                    DexScreener, Solana RPC, Jupiter prices,
                          smart-wallet tracking, paper trading
llm/                      pluggable brain client (Gemini or mock/offline)
state/                    SQLite (positions, trades, decisions) + JSON logs
dashboard.py              CLI status view
```

### The six agents

| Agent | Time | Job | Output |
|---|---|---|---|
| Scout | 06:00 | Find new/overnight climbing memecoins. No quality judgement. | `launches[]` |
| Rug Checker | 07:00 | **Paranoid safety check. Absolute veto.** Mint/freeze authority, LP lock, holder concentration, honeypot signals, liquidity. | `CLEAN` / `DEAD` + risk score |
| Whale Watcher | 09:00 | Are known smart wallets already in? | score 0–10 |
| Sniper | 11:00 | Paper buy only on CLEAN + smart-money tokens. Hard cap $500. Re-checks Rug Checker right before buying. | `BUY` / `SKIP` |
| Risk Manager | 13:00 + ongoing | Take 50% off at 3x, trail the rest, cut losers at −50%. | per-position `HOLD` / `TAKE_50` / `EXIT` |
| Analyst | 00:00 | Daily report, next watchlist, rule-tweak suggestions (never auto-applied). | daily report JSON |

### The veto

If Rug Checker marks a token `DEAD`, the pipeline **stops for that
token**. No other agent — and no in-pipeline human override — can force
a buy. Sniper re-reads the stored verdict immediately before any buy.

### Fail closed

If a tool fails, data is missing, or an agent's JSON is invalid, the
token is marked `DEAD` (Rug Checker) or `SKIP` (everyone else). Numbers
are never invented: every figure comes from a tool call or from code
computation, and the deterministic candidate always wins over any
LLM-adjusted number.

## Setup

```bash
cd memecoin-desk
python3 -m venv .venv && source .venv/bin/activate
pip install pyyaml requests
# Optional: real Gemini brain (otherwise the desk runs in mock mode)
pip install google-genai
export GEMINI_API_KEY="..."   # from env only — never in config or code
```

No other keys are needed for paper mode: DexScreener, Solana public
RPC, and Jupiter prices are free and keyless. (Optional: set
`HELIUS_API_KEY` in the environment for richer metadata — not used yet.)

## Running

```bash
# 1. Full pipeline on mock data — the safe first run. Verifies every
#    handoff validates and that the veto path works.
python main_orchestrator.py run --demo-day

# 2. Full pipeline on LIVE free APIs (still paper mode — buys simulated)
python main_orchestrator.py run

# 3. Status: open positions, realised P&L, today's decisions
python main_orchestrator.py status
python dashboard.py

# 4. Single agent (demo payloads with --demo-day)
python main_orchestrator.py run --agent rug_checker --demo-day
```

## Configuration

Everything tunable lives in `config.yaml`: position size (default
**$500**), take-profit multiple (**3x**, 50% off), trailing stop
(**20%**), stop-loss (**−50%**), liquidity/holder thresholds, schedule
times, model name, RPC URLs, and the smart-wallet watchlist.

**The model:** "Gemini 4 Neon" is not a verified public model ID, so
`brain.model` is a config value — default `gemini-2.5-flash` (a real
public Gemini model). Swap it to any Gemini model ID you have access
to. With `brain.mock_mode: true` (default) the desk runs fully offline
with a deterministic rule-based brain, so the demo day works with no
API calls at all.

## Telegram bot

Use the desk from Telegram — see `telegram_bot/README.md`. Paper mode
only: `/status`, `/run` (one paper run per 30 min), `/watchlist`,
`/decisions`, `/help`. Bot: @ShikamaruInoueBot ("Naruto"). The token
lives in the Secure Vault only (connection custom.telegram); the bot
fetches an authd surrogate at startup, so no token is ever in a file,
env var, or chat. The whitelisted chat id comes from
`TELEGRAM_ALLOWED_CHAT_ID` or `telegram_bot/allowed_chat_id`; the bot
replies to nobody until it is set. `telegram_bot/alerts.py` lets the
daily cron push an alert on a paper-buy, a Rug Checker kill, or a
take-profit / exit. The bot runs as a background process guarded by
the cron watchdog `telegram_bot/watchdog.sh` (every 5 min); systemd
user services do not work on this VM (no user bus).

## State

- `state/desk.db` — SQLite: positions, trades, decisions, rug reports.
- `state/logs/YYYY-MM-DD.jsonl` — every decision, timestamped.
- `state/logs/YYYY-MM-DD-summary.json` — Analyst's daily report.

## Tests

```bash
python -m unittest discover -s tests -v
```

Covers: the veto path (Sniper refuses a DEAD token even with a perfect
whale score), schema validation rejecting bad output, Risk Manager
taking 50% at 3x, and the paper trader's hard cap.

## Known stubs / limitations (honest)

- **LP-lock verification** (`tools/solana.py::check_lp_lock`): the free
  DexScreener API does not expose LP-lock status, so locks are
  unverifiable without a locker-service integration. In strict mode
  (default) an unverifiable lock means `DEAD` — the desk fails closed
  rather than guessing. TODO: integrate a locker API with a key.
- **Smart-wallet watchlist** is empty by default (`config.yaml`).
  Add public wallet addresses to enable Whale Watcher scoring; with an
  empty list it reports score 0 honestly.
- **Deployer concentration** needs a known deployer address; without
  one it is reported as unknown, not invented.
- **Live mode** uses public Solana RPC, which can be slow or
  rate-limited; a paid RPC (e.g. Helius) is recommended for real use.
- **No real execution exists** in this repo by design. Adding it would
  require a separate audited signer service — out of scope here.
