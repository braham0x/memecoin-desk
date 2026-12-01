"""JSON schemas for every agent handoff.

Validation is manual (stdlib only — no pydantic in this environment).
Each validator returns (ok: bool, errors: list[str]) and never raises on
bad input: invalid agent output is a fail-closed event, not an exception
the pipeline tries to repair by guessing.
"""
from __future__ import annotations

from typing import Any


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_fields(obj: dict, spec: dict[str, type | tuple], errors: list[str], ctx: str) -> None:
    for name, kind in spec.items():
        if name not in obj:
            errors.append(f"{ctx}: missing field '{name}'")
            continue
        v = obj[name]
        if kind is float:
            if not _is_number(v):
                errors.append(f"{ctx}: '{name}' must be a number, got {type(v).__name__}")
        elif kind is int:
            if not isinstance(v, int) or isinstance(v, bool):
                errors.append(f"{ctx}: '{name}' must be an int, got {type(v).__name__}")
        elif isinstance(kind, tuple):
            if not isinstance(v, kind):
                errors.append(f"{ctx}: '{name}' must be one of {kind}, got {type(v).__name__}")
        elif not isinstance(v, kind):
            errors.append(f"{ctx}: '{name}' must be {kind.__name__}, got {type(v).__name__}")


def validate_scout(data: Any) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["scout: output must be a JSON object"]
    _check_fields(data, {"date": str, "launches": list}, errors, "scout")
    if errors:
        return False, errors
    for i, item in enumerate(data["launches"]):
        if not isinstance(item, dict):
            errors.append(f"scout.launches[{i}]: must be an object")
            continue
        _check_fields(item, {
            "token": str, "symbol": str, "address": str,
            "volume_24h": float, "price_change_24h": float, "source": str,
        }, errors, f"scout.launches[{i}]")
    return not errors, errors


def validate_rug_checker(data: Any) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["rug_checker: output must be a JSON object"]
    _check_fields(data, {"token": str, "status": str, "reasons": list,
                          "risk_score": int, "details": dict}, errors, "rug_checker")
    if errors:
        return False, errors
    if data["status"] not in ("CLEAN", "DEAD"):
        errors.append("rug_checker: status must be CLEAN or DEAD")
    if not 0 <= data["risk_score"] <= 100:
        errors.append("rug_checker: risk_score must be 0-100")
    _check_fields(data["details"], {
        "mint_renounced": bool, "lp_locked": bool,
        "top_holder_pct": float, "deployer_pct": float,
    }, errors, "rug_checker.details")
    return not errors, errors


def validate_whale_watcher(data: Any) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["whale_watcher: output must be a JSON object"]
    _check_fields(data, {"token": str, "smart_wallets_in": list, "score": int},
                  errors, "whale_watcher")
    if errors:
        return False, errors
    if not 0 <= data["score"] <= 10:
        errors.append("whale_watcher: score must be 0-10")
    for i, w in enumerate(data["smart_wallets_in"]):
        if not isinstance(w, dict):
            errors.append(f"whale_watcher.smart_wallets_in[{i}]: must be an object")
            continue
        _check_fields(w, {"wallet": str, "size_usd": float, "entry_time": str},
                      errors, f"whale_watcher.smart_wallets_in[{i}]")
    return not errors, errors


def validate_sniper(data: Any) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["sniper: output must be a JSON object"]
    _check_fields(data, {"token": str, "action": str, "size_usd": float,
                          "tx": str, "price": float, "reason": str}, errors, "sniper")
    if errors:
        return False, errors
    if data["action"] not in ("BUY", "SKIP"):
        errors.append("sniper: action must be BUY or SKIP")
    if data["action"] == "BUY" and data["size_usd"] <= 0:
        errors.append("sniper: BUY requires size_usd > 0")
    return not errors, errors


def validate_risk_manager(data: Any) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["risk_manager: output must be a JSON object"]
    _check_fields(data, {"positions": list}, errors, "risk_manager")
    if errors:
        return False, errors
    for i, p in enumerate(data["positions"]):
        if not isinstance(p, dict):
            errors.append(f"risk_manager.positions[{i}]: must be an object")
            continue
        _check_fields(p, {"token": str, "entry": float, "current": float,
                           "pnl_pct": float, "action": str, "reason": str},
                      errors, f"risk_manager.positions[{i}]")
        if p.get("action") not in ("HOLD", "TAKE_50", "EXIT"):
            errors.append(f"risk_manager.positions[{i}]: action must be HOLD, TAKE_50 or EXIT")
    return not errors, errors


def validate_analyst(data: Any) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["analyst: output must be a JSON object"]
    _check_fields(data, {"date": str, "summary": str, "trades": int,
                          "wins": int, "losses": int, "total_pnl_usd": float,
                          "watchlist": list, "rule_tweaks": list}, errors, "analyst")
    if errors:
        return False, errors
    for i, w in enumerate(data["watchlist"]):
        if not isinstance(w, dict):
            errors.append(f"analyst.watchlist[{i}]: must be an object")
            continue
        _check_fields(w, {"token": str, "address": str, "reason": str},
                      errors, f"analyst.watchlist[{i}]")
    return not errors, errors


VALIDATORS = {
    "scout": validate_scout,
    "rug_checker": validate_rug_checker,
    "whale_watcher": validate_whale_watcher,
    "sniper": validate_sniper,
    "risk_manager": validate_risk_manager,
    "analyst": validate_analyst,
}
