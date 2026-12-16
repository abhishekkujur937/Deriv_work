"""Ordered pipeline stages and a state machine that enforces them."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from .io_utils import save_json


class Stage(Enum):
    """Pipeline stages in their only legal order."""
    INIT = 0
    INPUTS_LOADED = 1
    DATA_VALIDATED = 2
    TICKETS_NORMALISED = 3
    RULES_CLASSIFIED = 4
    KB_INDEXED = 5
    CANDIDATES_RETRIEVED = 6
    SAFETY_DECISIONS_APPLIED = 7
    DRAFTS_GENERATED = 8
    REVIEW_QUEUE_BUILT = 9
    REPORT_GENERATED = 10
    VALIDATION_COMPLETE = 11
    RESULTS_FINALISED = 12


class PipelineState:
    """Tracks the current stage; only allows moving to the next one."""

    def __init__(self, out_dir: Path, meta: dict | None = None) -> None:
        self.out_dir = out_dir
        self.stage = Stage.INIT
        self.meta = meta or {}
        self.history: list[dict] = [{"stage": Stage.INIT.name, "at": _now()}]
        self._write()

    def advance(self, to: Stage) -> None:
        """Move to `to`, which must be exactly the next stage."""
        if to.value != self.stage.value + 1:
            raise RuntimeError(f"Illegal stage transition {self.stage.name} -> {to.name}")
        self.stage = to
        self.history.append({"stage": to.name, "at": _now()})
        self._write()

    def require(self, min_stage: Stage) -> None:
        """Raise unless the pipeline has reached at least `min_stage`."""
        if self.stage.value < min_stage.value:
            raise RuntimeError(f"Stage {min_stage.name} required, pipeline is at {self.stage.name}")

    def _write(self) -> None:
        """Persist the stage history to run_state.json."""
        save_json(self.out_dir / "run_state.json",
                  {"current_stage": self.stage.name, "history": self.history, "meta": self.meta})


def _now() -> str:
    """Current UTC time as ISO-8601."""
    return datetime.now(timezone.utc).isoformat()
