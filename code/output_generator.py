"""Write output.csv using the official column contract."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def dumps(value: Any) -> str:
    if value is None:
        return "[]"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def result_to_row(result: dict[str, Any]) -> dict[str, Any]:
    unalloc = result.get("unallocated_budget_usd")
    return {
        "case_id": result["case_id"],
        "allocations_json": dumps(result.get("allocations") or []),
        "unallocated_budget_usd": unalloc if unalloc is not None else 0,
        "decision_metrics_json": dumps(result.get("decision_metrics") or []),
        "creative_recommendations_json": dumps(result.get("creative_recommendations") or []),
        "comparisons_json": dumps(result.get("comparisons") or []),
        "evidence_refs_json": dumps(result.get("evidence_refs") or []),
        "rationale": (result.get("rationale") or "").replace("\r\n", "\n").replace("\n", " "),
    }


class OutputGenerator:
    def write(self, results: list[dict[str, Any]], path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [result_to_row(r) for r in results]
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=COLUMNS,
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        return path
