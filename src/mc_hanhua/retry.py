"""Selective retries are bound to one completed report, including nested paths."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .quality import INTENTIONAL_KEEP, unit_outcome_status
from .task_records import unit_key

FAILURES = ("request_failed", "candidate_rejected", "writeback_failed")
MODES = {"pending": ("pending",), "failed": FAILURES}
OUTCOMES = ("written", "pending", *FAILURES, INTENTIONAL_KEEP, "source_preserved", "mechanism_locked")


class RetryPlan:
    def __init__(self, spec: dict[str, str], fingerprint: str):
        payload = json.loads(Path(spec["path"]).read_text(encoding="utf8"))
        report = payload["report"]
        if (not fingerprint or report.get("input_fingerprint") != fingerprint
                or report.get("task_id") != spec["task_id"]
                or report.get("audit_blocked") or report.get("publication_status") != "published"):
            raise ValueError("输入或报告已变化，或上轮未通过审计，无法补翻。")
        self.used_auto_glossary = report.get("used_auto_glossary", False)
        selected = MODES.get(spec["mode"], ())
        self.rows = {}
        self.selected = set()
        counts = Counter()
        for row in payload["units"]:
            key = unit_key([], row["file_path"], row["format"], row["locator"], row["source_text"])
            status = row.get("outcome")
            if key in self.rows or status not in OUTCOMES:
                raise ValueError("报告缺少分类或定位重复，无法安全补翻。")
            counts[status] += 1
            self.rows[key] = row
            if status in selected:
                self.selected.add(key)
        if not self.selected or counts != report.get("unit_outcomes") or len(self.rows) != report["scanned"]:
            raise ValueError("报告统计不一致或没有符合条件的条目。")

    def prepare(self, unit, key):
        """Clear unrelated prior seeds. Only selected rows enter translation."""
        row = self.rows.get(key)
        if row is None or row["policy"] != unit.policy:
            raise ValueError("补翻定位或保护策略已变化。")
        unit.final_target = None
        if key in self.selected:
            return
        unit.metadata["desktop_skip"] = True
        status = row["outcome"]
        if status == "written" and row.get("sentence_atomic_group"):
            unit.metadata["sentence_atomic_group"] = row["sentence_atomic_group"]
        if status == INTENTIONAL_KEEP:
            unit.metadata[INTENTIONAL_KEEP] = {"reason": row["intentional_keep"], "origin": "retry"}
        elif status == "candidate_rejected":
            unit.metadata["candidate_validation"] = {"reason": "previously_rejected"}
        elif status == "writeback_failed":
            unit.metadata["writeback_status"] = "failed"
        elif status == "request_failed":
            unit.metadata["translation_status"] = status
        elif status == "source_preserved":
            unit.metadata["writeback_status"] = "blocked"

    def verify(self, units):
        remaining = set(self.rows)
        for unit in units:
            key = unit_key([], unit.file_path, unit.format, unit.locator, unit.source_text)
            if key not in remaining:
                raise ValueError("补翻定位不一致，已中止发布。")
            remaining.remove(key)
            row = self.rows[key]
            if key not in self.selected and (
                unit_outcome_status(unit) != row["outcome"]
                or (row["outcome"] == "written" and unit.final_target != row["final_target"])
            ):
                raise ValueError("补翻会改变未选条目，已中止发布。")
        if remaining:
            raise ValueError("补翻缺少原报告中的条目，已中止发布。")
