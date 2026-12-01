#!/usr/bin/env python3
"""Dashboard / CLI status view for the Memecoin Desk (paper mode).

Usage:
  python dashboard.py            # today's snapshot
  python dashboard.py --date 2026-11-30
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main_orchestrator import Desk, cmd_status


def main() -> int:
    ap = argparse.ArgumentParser(description="Memecoin Desk dashboard (paper mode)")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--date", default=None)
    args = ap.parse_args()
    date = args.date or datetime.now(timezone.utc).date().isoformat()
    desk = Desk(args.config)
    cmd_status(desk, date)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
