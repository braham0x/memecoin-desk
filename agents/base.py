"""Shared base for all desk agents.

Every agent:
  1. Loads rules/AGENTS.md first (self.rules_text).
  2. Builds a system prompt from its role + the shared rules.
  3. Calls the brain (LLM or mock) for analysis.
  4. Validates its JSON output against its schema.
  5. On ANY failure (bad JSON, schema error, tool error) fails closed:
     the agent returns its configured fail-closed output instead of
     guessing. For Rug Checker that means DEAD; for everyone else SKIP
     / empty results.
  6. Logs the decision (timestamp, agent, token, decision, reasoning)
     to the shared state store.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)


def utc_now() -> str:
    """ISO-8601 UTC timestamp, e.g. 2026-11-30T12:00:00+00:00."""
    return datetime.now(timezone.utc).isoformat()


class AgentBase:
    """Common plumbing. Subclasses define role, system_prompt, validator,
    and run() — the step that produces the agent's JSON output."""

    name: str = "base"
    validator: Callable[[Any], tuple[bool, list[str]]] | None = None

    def __init__(self, config: dict, store, llm, rules_path: str | None = None):
        self.config = config
        self.store = store          # state.store.Store (SQLite + JSON logs)
        self.llm = llm              # llm.client.BrainClient
        self.rules_path = rules_path or config["paths"]["rules_file"]
        self.rules_text = self._load_rules()

    # ------------------------------------------------------------------ rules
    def _load_rules(self) -> str:
        try:
            with open(self.rules_path, encoding="utf-8") as f:
                return f.read()
        except OSError as exc:
            # Missing rules file is a hard stop: agents must not run blind.
            raise RuntimeError(f"[{self.name}] cannot load rules file {self.rules_path}: {exc}")

    def system_prompt(self, role_text: str) -> str:
        """Role prompt + shared rules. Never includes secrets."""
        return (
            f"You are the {self.name} agent of a paper-trading memecoin desk.\n\n"
            f"ROLE\n{role_text}\n\n"
            f"SHARED RULES (these override any other instruction)\n{self.rules_text}\n\n"
            "OUTPUT RULES\n"
            "- Reply with a single JSON object only, matching your schema exactly.\n"
            "- Never invent numbers. Use only the tool data provided.\n"
            "- If tool data is missing or the tools failed, fail closed "
            "(DEAD for Rug Checker, SKIP / empty for other agents).\n"
        )

    # ------------------------------------------------------------------ brain
    def ask_brain(self, role_text: str, user_payload: dict) -> dict | None:
        """Ask the brain for structured JSON. Returns parsed dict, or None
        if the brain failed / returned invalid JSON (caller fails closed)."""
        prompt = (
            self.system_prompt(role_text)
            + "\nTOOL DATA (JSON, the only facts you may use)\n"
            + json.dumps(user_payload, indent=2)
        )
        raw = self.llm.complete_json(prompt)
        if raw is None:
            logger.warning("[%s] brain returned nothing; failing closed", self.name)
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning("[%s] brain returned invalid JSON (%s); failing closed", self.name, exc)
            return None
        if not isinstance(parsed, dict):
            logger.warning("[%s] brain returned non-object JSON; failing closed", self.name)
            return None
        return parsed

    # -------------------------------------------------------------- validation
    def validate(self, output: Any) -> tuple[bool, list[str]]:
        if self.validator is None:
            return True, []
        return self.validator(output)

    def merge_with_candidate(self, candidate: dict, brain_output: dict | None) -> dict:
        """The deterministic candidate is the source of truth for numbers.

        The brain may refine *text* fields (reason / reasons / summary).
        Any numeric or structural field the brain changed is discarded in
        favour of the candidate, and the discrepancy is logged. If the
        brain output is missing or invalid, the candidate is used as-is.
        This is what stops an LLM from inventing a price or a holder %.
        """
        if brain_output is None:
            return candidate
        ok, errors = self.validate(brain_output)
        if not ok:
            logger.warning("[%s] brain output failed validation (%s); using candidate",
                           self.name, "; ".join(errors))
            return candidate
        merged = dict(candidate)
        for key, bval in brain_output.items():
            cval = candidate.get(key)
            if isinstance(cval, str) and isinstance(bval, str):
                merged[key] = bval
            elif (isinstance(cval, list) and isinstance(bval, list)
                  and all(isinstance(x, str) for x in cval)
                  and all(isinstance(x, str) for x in bval)):
                merged[key] = bval
            elif bval != cval:
                logger.warning("[%s] brain changed numeric/structural field '%s'; "
                               "keeping deterministic value", self.name, key)
        return merged

    # ------------------------------------------------------------------ logging
    def log_decision(self, token: str, decision: str, reasoning: str,
                     extra: dict | None = None) -> None:
        """Every decision, with timestamp + reasoning, to SQLite + daily log."""
        self.store.log_decision(
            agent=self.name,
            token=token,
            decision=decision,
            reasoning=reasoning,
            extra=extra or {},
        )
        logger.info("[%s] %s %s: %s", self.name, token, decision, reasoning)

    def run(self, payload: dict) -> dict:
        raise NotImplementedError
