"""LLM provider abstraction (mock | anthropic | openai) with per-call logging."""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .io_utils import append_jsonl, sha256_text

DEFAULT_MODELS = {"mock": "mock-extractive-v1", "anthropic": "claude-sonnet-5-5", "openai": "gpt-4o-mini"}
KEY_VARS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


class LLMClient:
    """One interface for every provider; every call is logged to llm_calls.jsonl."""

    def __init__(self, provider: str, log_path: Path, model: str | None = None) -> None:
        self.provider, self.log_path, self._client = provider, log_path, None
        if provider != "mock":
            try:
                if not os.environ.get(KEY_VARS[provider]):
                    raise RuntimeError(f"{KEY_VARS[provider]} not set")
                if provider == "anthropic":
                    import anthropic
                    self._client = anthropic.Anthropic()
                else:
                    import openai
                    self._client = openai.OpenAI()
            except Exception as exc:  # missing key, missing SDK, bad provider
                print(f"WARNING: LLM provider '{provider}' unavailable ({exc}); falling back to mock", file=sys.stderr)
                self.provider = "mock"
        self.model = model if (model and self.provider != "mock") else DEFAULT_MODELS[self.provider]

    @property
    def is_mock(self) -> bool:
        """True when responses come from the deterministic mock."""
        return self.provider == "mock"

    def complete(self, stage: str, ticket_id: str, system: str, user: str,
                 input_artifacts: list[str], output_artifact: str,
                 mock: Callable[[], str] | None = None) -> str:
        """Run one completion (mock or real) and log it."""
        if self.is_mock:
            text = mock() if mock else "{}"
        elif self.provider == "anthropic":
            resp = self._client.messages.create(model=self.model, max_tokens=800, temperature=0,
                                                system=system, messages=[{"role": "user", "content": user}])
            text = "".join(getattr(b, "text", "") for b in resp.content)
        else:
            resp = self._client.chat.completions.create(
                model=self.model, temperature=0,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
            text = resp.choices[0].message.content or ""
        append_jsonl(self.log_path, {
            "stage": stage,
            "ticket_id": ticket_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "provider": self.provider,
            "model": self.model,
            "prompt_hash": sha256_text(system + user),
            "input_artifacts": input_artifacts,
            "output_artifact": output_artifact,
        })
        return text


def parse_json_reply(text: str) -> tuple[dict | None, str | None]:
    """Parse a JSON object from model text, tolerating code fences; returns (obj, error)."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None, "no JSON object found"
    try:
        obj = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc}"
    return (obj, None) if isinstance(obj, dict) else (None, "JSON is not an object")
