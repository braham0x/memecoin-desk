"""Pluggable brain client (the "Gemini 4 Neon" seat).

NOTE: "Gemini 4 Neon" is not a verified public model ID as of Nov 2026.
The model is therefore a config value (`brain.model`, default
`gemini-2.5-flash` — a real public Gemini model). Swap it to any model
ID you have access to; nothing else in the desk depends on the name.

Security rules enforced here:
  - The API key is read ONLY from the environment variable GEMINI_API_KEY.
    It is never read from config, prompts, logs, or files.
  - The key is never passed to any prompt, and never logged.
  - If the key is absent OR the google-genai SDK is not installed,
    the client runs in mock/offline mode: deterministic, rule-based
    JSON built from the tool data in the prompt. The pipeline runs
    end-to-end without any API call, and agents still fail closed on
    missing data because the mock refuses to invent numbers.
"""
from __future__ import annotations

import json
import logging
import os
import re

logger = logging.getLogger(__name__)


class BrainClient:
    def __init__(self, config: dict):
        self.model = config["brain"]["model"]
        self.mock = bool(config["brain"].get("mock_mode", True))
        self._genai = None
        self._client = None
        if not self.mock:
            key = os.environ.get("GEMINI_API_KEY")
            if not key:
                logger.warning("GEMINI_API_KEY not set; falling back to mock mode")
                self.mock = True
            else:
                try:
                    from google import genai  # type: ignore
                    self._genai = genai
                    self._client = genai.Client(api_key=key)
                except ImportError:
                    logger.warning("google-genai SDK not installed; falling back to mock mode")
                    self.mock = True
        if self.mock:
            logger.info("Brain running in MOCK mode (model=%s, no API calls)", self.model)

    # ------------------------------------------------------------------ main
    def complete_json(self, prompt: str) -> str | None:
        """Return a JSON string (single object). None on failure."""
        if self.mock:
            return self._mock_complete(prompt)
        try:
            resp = self._client.models.generate_content(
                model=self.model,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            text = (resp.text or "").strip()
            return text or None
        except Exception as exc:  # network / quota / model error -> fail closed
            logger.warning("Brain API call failed (%s); returning None", exc)
            return None

    # ------------------------------------------------------------- mock brain
    # Deterministic and deliberately dumb: it echoes the tool data and
    # applies the shared rules. It NEVER invents a number — every value
    # in its output comes from the TOOL DATA block of the prompt.
    def _mock_complete(self, prompt: str) -> str | None:
        tool_data = self._extract_tool_data(prompt)
        if tool_data is None:
            return None  # no facts -> no answer -> agent fails closed
        # Agents send their deterministic candidate inside the tool data.
        # The mock brain echoes it back verbatim: the code decides the
        # numbers, the "brain" only gets a chance to refine text fields
        # (and merge_with_candidate discards any numeric changes anyway).
        cand = tool_data.get("candidate")
        if isinstance(cand, dict):
            return json.dumps(cand)
        if "launches" in tool_data:
            return json.dumps({"date": tool_data.get("date", ""),
                               "launches": tool_data.get("launches", [])})
        if "positions" in tool_data:
            return json.dumps(tool_data)
        if "watchlist" in tool_data:
            return json.dumps(tool_data)
        # Unknown shape: refuse rather than hallucinate.
        return None

    @staticmethod
    def _extract_tool_data(prompt: str) -> dict | None:
        """Pull the TOOL DATA JSON block out of the prompt."""
        marker = "TOOL DATA (JSON, the only facts you may use)"
        idx = prompt.find(marker)
        if idx == -1:
            return None
        blob = prompt[idx + len(marker):].strip()
        # The block is a JSON object; find its matching braces.
        start = blob.find("{")
        if start == -1:
            return None
        depth = 0
        for i in range(start, len(blob)):
            if blob[i] == "{":
                depth += 1
            elif blob[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(blob[start:i + 1])
                    except json.JSONDecodeError:
                        return None
        return None
