#!/bin/bash
# Run the Memecoin Desk with the LIVE Gemini brain (paper mode still on).
# The API key is read from Braham's existing key file at
# ~/.config/gta6-clips/gemini.key — it is never printed, copied, or stored
# anywhere else. The desk itself only ever sees it via the GEMINI_API_KEY
# environment variable, exactly as llm/client.py expects.
#
# Usage:
#   ./run-live.sh run --demo-day     # full pipeline, live brain, mock data
#   ./run-live.sh run                # live free APIs, live brain, paper mode
#   ./run-live.sh status             # positions, P&L, decisions
set -euo pipefail
cd "$(dirname "$0")"
KEY_FILE="$HOME/.config/gta6-clips/gemini.key"
if [ ! -f "$KEY_FILE" ]; then
  echo "Gemini key file not found at $KEY_FILE" >&2
  exit 1
fi
export GEMINI_API_KEY="$(cat "$KEY_FILE")"
exec .venv/bin/python main_orchestrator.py "$@"
