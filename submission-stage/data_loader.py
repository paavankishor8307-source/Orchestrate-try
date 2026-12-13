"""Load CSVs, SQLite tables, campaign briefs, and media metadata once."""

from __future__ import annotations

import csv
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
DATASET = REPO_ROOT / "dataset"


def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


class DataLoader:
    def __init__(self, dataset_dir: Path | None = None):
        self.dataset_dir = Path(dataset_dir) if dataset_dir else DATASET
        self.media_dir = self.dataset_dir / "media"
        self.briefs_dir = self.dataset_dir / "campaign_briefs"
        self._conns: dict[str, sqlite3.Connection] = {}
        self.ads: dict[str, dict[str, Any]] = {}
        self.scopes_by_case: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.scopes: dict[str, dict[str, Any]] = {}
        self.deliveries_by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.outcomes_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.secondaries_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.limits: list[dict[str, Any]] = []
        self.ab_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.ab_by_comparison: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.segments_by_delivery: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.briefs: dict[str, dict[str, Any]] = {}
        self.media_index: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def connect(self, name: str) -> sqlite3.Connection:
        if name not in self._conns:
            path = self.dataset_dir / name
            try:
                con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            except sqlite3.OperationalError:
                con = sqlite3.connect(str(path))
            con.row_factory = sqlite3.Row
            self._conns[name] = con
        return self._conns[name]

    def close(self) -> None:
        for con in self._conns.values():
            con.close()
        self._conns.clear()

    def load_all(self) -> None:
        if self._loaded:
            return
        self._load_ads()
        self._load_scopes()
        self._load_deliveries()
        self._load_outcomes()
        self._load_secondaries()
        self._load_limits()
        self._load_ab()
        self._load_segments()
        self._load_briefs()
        self._index_media()
        self._loaded = True

    def _table(self, db: str, table: str) -> list[dict[str, Any]]:
        con = self.connect(db)
        return [row_dict(r) for r in con.execute(f"SELECT * FROM {table}")]

    def _load_ads(self) -> None:
        for row in self._table("ads.sqlite", "ads"):
            self.ads[row["ad_id"]] = row

    def _load_scopes(self) -> None:
        for row in self._table("case_scopes.sqlite", "case_scopes"):
            self.scopes[row["scope_id"]] = row
            self.scopes_by_case[row["case_id"]].append(row)

    def _load_deliveries(self) -> None:
        for row in self._table("delivery_report.sqlite", "delivery_report"):
            self.deliveries[row["delivery_id"]] = row
            self.deliveries_by_scope[row["scope_id"]].append(row)

    def _load_outcomes(self) -> None:
        for row in self._table("outcome_reports.sqlite", "outcome_reports"):
            self.outcomes_by_delivery[row["delivery_id"]].append(row)

    def _load_secondaries(self) -> None:
        for row in self._table("secondary_reports.sqlite", "secondary_reports"):
            self.secondaries_by_delivery[row["delivery_id"]].append(row)

    def _load_limits(self) -> None:
        self.limits = self._table("ad_limits.sqlite", "ad_limits")

    def _load_ab(self) -> None:
        for row in self._table("ab_tests.sqlite", "ab_tests"):
            self.ab_by_delivery[row["delivery_id"]].append(row)
            self.ab_by_comparison[row["comparison_id"]].append(row)

    def _load_segments(self) -> None:
        for row in self._table("video_segment_metrics.sqlite", "video_segment_metrics"):
            self.segments_by_delivery[row["delivery_id"]].append(row)

    def _load_briefs(self) -> None:
        if not self.briefs_dir.exists():
            return
        for path in sorted(self.briefs_dir.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            match = re.search(r"Campaign ID[`\s]*`?(campaign_\d+)`?", text, re.I)
            campaign_id = match.group(1) if match else path.stem
            self.briefs[campaign_id] = {
                "campaign_id": campaign_id,
                "path": str(path.relative_to(self.dataset_dir.parent)),
                "filename": path.name,
                "text": text,
            }

    def _index_media(self) -> None:
        if not self.media_dir.exists():
            return
        for path in self.media_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(self.dataset_dir).as_posix()
            self.media_index[rel] = {
                "path": str(path),
                "relpath": rel,
                "suffix": path.suffix.lower(),
                "brand_folder": path.parent.name,
                "size_bytes": path.stat().st_size,
            }

    def load_requests(self, path: Path) -> list[dict[str, Any]]:
        with open(path, encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    def visible(self, date_str: str | None, as_of: str) -> bool:
        if not date_str:
            return True
        return str(date_str)[:10] <= str(as_of)[:10]

    def latest_visible(self, rows: Iterable[dict[str, Any]], as_of: str, date_key: str = "reported_on") -> dict[str, Any] | None:
        visible = [r for r in rows if self.visible(r.get(date_key), as_of)]
        if not visible:
            return None
        visible.sort(key=lambda r: str(r.get(date_key) or ""))
        return visible[-1]

    def deliveries_for_scope(self, scope_id: str, as_of: str) -> list[dict[str, Any]]:
        rows = self.deliveries_by_scope.get(scope_id, [])
        return [r for r in rows if self.visible(r.get("delivery_date"), as_of)]

    def outcome_for(
        self, delivery_id: str, event: str, as_of: str, stage: str | None = "outcome"
    ) -> dict[str, Any] | None:
        rows = [
            r
            for r in self.outcomes_by_delivery.get(delivery_id, [])
            if r.get("event") == event and (stage is None or r.get("stage") == stage)
        ]
        return self.latest_visible(rows, as_of)

    def funnel_for(self, delivery_id: str, as_of: str) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.outcomes_by_delivery.get(delivery_id, [])
            if r.get("stage") == "funnel" and self.visible(r.get("reported_on"), as_of)
        ]
        latest: dict[str, dict[str, Any]] = {}
        for row in sorted(rows, key=lambda r: str(r.get("reported_on") or "")):
            latest[row["event"]] = row
        return list(latest.values())

    def secondary_for(self, delivery_id: str, metric: str, as_of: str) -> dict[str, Any] | None:
        rows = [
            r for r in self.secondaries_by_delivery.get(delivery_id, []) if r.get("metric") == metric
        ]
        return self.latest_visible(rows, as_of)

    def ad_limit_for(self, scope_id: str, ad_id: str, as_of: str) -> dict[str, Any] | None:
        rows = [
            r
            for r in self.limits
            if r.get("scope_id") == scope_id
            and r.get("ad_id") == ad_id
            and self.visible(r.get("reported_on"), as_of)
            and self.visible(r.get("effective_on"), as_of)
        ]
        if not rows:
            return None
        rows.sort(key=lambda r: str(r.get("reported_on") or r.get("effective_on") or ""))
        return rows[-1]

    def segments_for(self, delivery_id: str, as_of: str) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.segments_by_delivery.get(delivery_id, [])
            if self.visible(r.get("reported_on"), as_of)
        ]
        rows.sort(key=lambda r: int(r.get("segment_start_ms") or 0))
        return rows

    def comparisons_for_deliveries(self, delivery_ids: set[str], as_of: str) -> list[str]:
        found: set[str] = set()
        for did in delivery_ids:
            for row in self.ab_by_delivery.get(did, []):
                if self.visible(row.get("reported_on"), as_of):
                    found.add(row["comparison_id"])
        return sorted(found)

    def media_abspath(self, media_path: str | None) -> Path | None:
        if not media_path:
            return None
        rel = str(media_path).replace("\\", "/").lstrip("/")
        candidate = self.dataset_dir / rel
        if candidate.exists():
            return candidate
        info = self.media_index.get(rel)
        if info:
            return Path(info["path"])
        return None
