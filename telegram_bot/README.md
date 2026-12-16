# Memecoin Desk — Telegram Bot

Use the desk from Telegram. **Read-only, plus one run trigger** — the
bot reads the desk's state, runs ad-hoc safety checks, and can trigger
a desk run. It never flips execution flags, arms live trading, or
moves funds: arming stays a deliberate step in the main chat, and the
run it triggers follows whatever mode `config.yaml` says.

Bot: **@ShikamaruInoueBot** ("Naruto", id 9051591799).

## What it does

Tap a button on the main menu (`/start`) — no commands needed.
Every button has a `/command` alias that does the same thing.

| Button | Command | What you get |
|---|---|---|
| 📊 Status | `/status` | Open positions, entry/peak, realised P&L, execution mode, today's scan (scanned / killed / bought) |
| ▶️ Run desk | `/run` | Run today's scan now (live APIs, ~2 min; max 1 per 30 min); reports when it finishes |
| 📝 Decisions | `/decisions` | Last 10 agent decisions |
| 👀 Watchlist | `/watchlist` | Smart-money wallets tracked + tomorrow's watchlist from the Analyst |
| 🔍 Check a token | — | Paste a Solana mint address; the desk's Rug Checker runs on it live and replies CLEAN or DEAD with risk score, LP lock %, top holder %, liquidity, mint/freeze authority. Nothing is bought or sold. |
| 👛 Wallet | — | Hot wallet address, live SOL balance, execution mode, how to fund it |
| ❓ Help | `/help` | Button + command list |

Demo data is labelled: the `--demo-day` test run left a mock NeonCat
position and $550 of mock P&L in the DB. `/status` marks those rows
`[DEMO]` and says plainly they are not real paper trades.

## Auth — no token in any file

The bot token lives in the Secure Vault only (connection
`custom.telegram`, see `~/workspace/custom-connectors/custom.telegram/CONNECTOR.md`).
At startup the bot fetches an `hsurr:...` surrogate from authd and
passes it to python-telegram-bot as the token. The surrogate goes RAW
into the request URL path, where Sentinel swaps it for the real token
on egress to api.telegram.org. Never percent-encode the surrogate:
encoding hides the literal string from the swap and Telegram answers
404 (verified with live getMe calls, 2026-11-30). A stale surrogate
(Telegram 401 / InvalidToken) is re-fetched and the bot rebuilds
itself instead of crash-looping.

## Setup (do once)

**1. Whitelist your chat.** The bot replies to exactly one chat:
`TELEGRAM_ALLOWED_CHAT_ID` env var, or the file
`telegram_bot/allowed_chat_id` (one chat id, digits only — a chat id
is not a secret). Until it is set the bot starts fine but replies to
nobody. Every other chat is ignored silently (its chat id is logged
once, so you can whitelist it).

Find your chat id: start the bot (step 2), then send `/start` to
@ShikamaruInoueBot in Telegram. The bot ignores you (no whitelist
yet) but logs your chat id — read it with:

```bash
tail -f ~/workspace/memecoin-desk/telegram_bot/bot.log
# look for: ignored /start from unregistered chat 123456789
```

(Or ask `@userinfobot` on Telegram for your id.) Write that number
into `telegram_bot/allowed_chat_id`, then restart the bot.

**2. Start it.**

```bash
cd ~/workspace/memecoin-desk
./telegram_bot/run-bot.sh
```

The bot runs in the foreground when started this way; the cron
watchdog (below) keeps it alive. Stop it with Ctrl-C, or `pkill -f
telegram_bot/bot.py` (use the exact PID from `pgrep -f
telegram_bot/bot.py` if you want to be precise).

**3. Durability — cron watchdog.** systemd user services do NOT work
on this VM (no user bus: `systemctl --user` fails with "No medium
found"). The durable route is a cron check every 5 minutes that
restarts the bot if it is missing:

```bash
# watchdog script (durable, in the repo):
~/workspace/memecoin-desk/telegram_bot/watchdog.sh
# it starts the bot with the proxy env from /etc/environment
# (no password in it) and logs to telegram_bot/bot.log
```

If the bot stops, the watchdog restarts it within 5 minutes and the
log shows the gap. Check the bot is alive with:

```bash
pgrep -af telegram_bot/bot.py
tail -5 ~/workspace/memecoin-desk/telegram_bot/bot.log
```

## Alerts (for the daily cron job)

`alerts.py` sends one message to the whitelisted chat, standalone.
It fetches the surrogate itself; it only needs the chat id (env var
or the `allowed_chat_id` file):

```bash
cd ~/workspace/memecoin-desk
.venv/bin/python telegram_bot/alerts.py "Sniper PAPER-BOUGHT NeonCat: \$500 @ \$0.0012"
```

Exit 0 = sent, 1 = send failed, 2 = missing chat id / no message.
The daily cron job can call it after a run when Sniper paper-buys,
Rug Checker kills a token (DEAD), or Risk Manager takes profit / exits.
On a first failure it retries once with a fresh surrogate.

## Safety rules (enforced in code)

- The token is never in code, config, env vars, logs, or prompts —
  only the Secure Vault holds it; the bot holds a surrogate.
- Only the whitelisted chat gets replies. Everyone else is ignored
  silently (their chat id is logged once, so you can whitelist it).
- A pasted token-like string (or a pasted surrogate) is refused,
  never stored or logged.
- Any message asking for real trading / real money / keys is refused.
- The bot never flips execution flags, arms live trading, or moves
  funds. A token check only reads (RugCheck + DexScreener + RPC) and
  writes nothing to the desk DB. The run it triggers follows whatever
  mode `config.yaml` says.
- `/run` is rate-limited to one run per 30 minutes, with a lock so two
  runs can't overlap. The run itself is `./run-live.sh run` — live
  APIs, exactly what the CLI does.
- The bot only logs command names + chat ids, never message text.
- The bot reads the desk DB read-only (`mode=ro`) — it cannot change
  positions, trades, or decisions.
- httpx needs `no_proxy` without bracketed IPv6 entries (`[::1]`
  breaks its URL-pattern parsing) and generous timeouts (the egress
  proxy + credential swap are slow): the bot sanitizes `no_proxy` at
  startup and uses 15s connect / 65s read timeouts.

## Files

```
telegram_bot/
  bot.py          the bot (python-telegram-bot v21, polling, surrogate auth)
  desk.py         read-only desk-state access + message formatting
  alerts.py       standalone alert sender for cron jobs (surrogate auth)
  run-bot.sh      start script (runs the venv python, no env file)
  watchdog.sh     cron liveness check (restarts the bot if missing)
  memecoin-desk-bot.service   systemd template — NOT usable on this VM
  allowed_chat_id whitelisted chat id (created during setup)
  bot.log         bot log (created at first start)
  requirements.txt
  tests/test_bot.py   unit tests (mocked Telegram objects, no network)
```

## Tests

```bash
cd ~/workspace/memecoin-desk
.venv/bin/python -m unittest discover -s telegram_bot/tests -v
```

No network, no token needed: handlers are tested with mocked
`Update`/`Context` objects, and `/status` is tested against a copy
of the real `state/desk.db`.
