"""Append-only traces for each request and the full scored run."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TraceLogger:
    def __init__(self, traces_dir: Path):
        self.traces_dir = Path(traces_dir)
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self._current: dict[str, Any] | None = None
        self.run_events: list[dict[str, Any]] = []

    def start_case(self, case_id: str, request: dict[str, Any]) -> None:
        self._current = {
            "case_id": case_id,
            "started_at": _now(),
            "request": {
                "campaign_id": request.get("campaign_id"),
                "as_of": request.get("as_of"),
                "budget_usd": request.get("budget_usd"),
                "objective": request.get("objective"),
                "success_event": request.get("success_event"),
                "secondary_metric": request.get("secondary_metric"),
                "secondary_operator": request.get("secondary_operator"),
                "secondary_limit_pct": request.get("secondary_limit_pct"),
            },
            "steps": [],
            "model_calls": [],
            "errors": [],
            "fallbacks": [],
        }

    def step(self, module: str, action: str, detail: Any = None) -> None:
        event = {"ts": _now(), "module": module, "action": action, "detail": detail}
        if self._current is not None:
            self._current["steps"].append(event)
        else:
            self.run_events.append(event)

    def model_call(self, record: dict[str, Any]) -> None:
        record = dict(record)
        record.setdefault("ts", _now())
        if self._current is not None:
            self._current["model_calls"].append(record)
        else:
            self.run_events.append({"type": "model_call", **record})

    def error(self, message: str, extra: Any = None) -> None:
        rec = {"ts": _now(), "message": message, "extra": extra}
        if self._current is not None:
            self._current["errors"].append(rec)
        else:
            self.run_events.append({"type": "error", **rec})

    def fallback(self, reason: str, extra: Any = None) -> None:
        rec = {"ts": _now(), "reason": reason, "extra": extra}
        if self._current is not None:
            self._current["fallbacks"].append(rec)
        else:
            self.run_events.append({"type": "fallback", **rec})

    def finish_case(self, result: dict[str, Any] | None = None) -> Path | None:
        if self._current is None:
            return None
        self._current["finished_at"] = _now()
        if result is not None:
            self._current["result_summary"] = {
                "n_allocations": len(result.get("allocations") or []),
                "unallocated_budget_usd": result.get("unallocated_budget_usd"),
                "n_metrics": len(result.get("decision_metrics") or []),
                "n_creatives": len(result.get("creative_recommendations") or []),
                "n_comparisons": len(result.get("comparisons") or []),
                "n_evidence": len(result.get("evidence_refs") or []),
            }
        path = self.traces_dir / f"{self._current['case_id']}.json"
        path.write_text(json.dumps(self._current, ensure_ascii=False, indent=2), encoding="utf-8")
        self._current = None
        return path
