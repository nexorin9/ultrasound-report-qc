"""逐条确认记录与按检查号导出（Task 13，M6 审计）。

口径（对应源侧 ToolCallLog + _save_tool_calls 的逐条落记录）：
- 导出列与 spec.md「确认记录」字段逐字段对齐：entry_id / mapped_instance_uid 或 NO_MATCH /
  decision_source / confidence / confirmer / confirmed_at / writeback_result；
- 同一检查号的确认记录、状态记录、幂等键三处行数可核对；
- 未判定行（无确认记录）与 NO_MATCH 行也要出现在导出里，标出「未判定」不掩盖。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List, Optional

from src import errors
from src.state import models

CSV_COLUMNS = [
    "entry_id", "accession", "report_version_id", "entry_kind", "entry_text",
    "mapped_instance_uid", "decision_source", "confidence",
    "confirmer", "confirmed_at", "writeback_result", "idempotency_key", "status",
]


def confirmation_rows(conn, accession: str) -> List[Dict[str, object]]:
    """确认记录 + 条目状态 + 幂等键三处 JOIN：一行一条，可逐列核对。"""
    return models.query(
        conn,
        "SELECT c.entry_id, e.accession, e.report_version_id, e.entry_kind, e.entry_text, "
        "c.mapped_instance_uid, c.decision_source, c.confidence, c.confirmer, c.confirmed_at, "
        "c.writeback_result, c.idempotency_key, e.status "
        "FROM confirmations c JOIN report_entries e ON c.entry_id = e.entry_id "
        "WHERE e.accession = ? ORDER BY e.text_offset",
        (accession,),
    )


def undecided_rows(conn, accession: str) -> List[Dict[str, object]]:
    """未判定 / 待确认且无确认记录的行：保留原文，导出标「未判定」，不静默丢。"""
    return models.query(
        conn,
        "SELECT e.entry_id, e.accession, e.report_version_id, e.entry_kind, e.entry_text, "
        "COALESCE(t.mapped_instance_uid, ?) AS mapped_instance_uid, "
        "COALESCE(t.decision_source, '') AS decision_source, COALESCE(t.confidence, 0) AS confidence, "
        "'' AS confirmer, '' AS confirmed_at, '' AS writeback_result, "
        "'' AS idempotency_key, e.status "
        "FROM report_entries e LEFT JOIN tool_calls t ON t.entry_id = e.entry_id "
        "WHERE e.accession = ? AND e.entry_id NOT IN (SELECT entry_id FROM confirmations) "
        "ORDER BY e.text_offset",
        (errors.NO_MATCH, accession),
    )


def export_rows(conn, accession: str) -> List[Dict[str, object]]:
    """导出集合 = 确认记录 + 未判定/未确认记录（后者用空确认字段占位）。"""
    rows = confirmation_rows(conn, accession) + undecided_rows(conn, accession)
    return rows


def consistency(conn, accession: str) -> Dict[str, int]:
    """三处行数核对：确认记录 / 条目状态非空且非待对照 / 幂等键非空。"""
    conf = len(confirmation_rows(conn, accession))
    status = models.query(
        conn, "SELECT COUNT(*) AS n FROM report_entries WHERE accession = ? AND status IN ('已确认', '已回写')",
        (accession,),
    )[0]["n"]
    keys = models.query(
        conn, "SELECT COUNT(*) AS n FROM confirmations c JOIN report_entries e ON c.entry_id = e.entry_id "
              "WHERE e.accession = ? AND c.idempotency_key <> ''", (accession,),
    )[0]["n"]
    return {"confirmations": conf, "status_advanced": int(status), "idempotency_keys": int(keys)}


def export_csv(conn, accession: str, out_path: str | Path) -> Path:
    """按检查号导出 CSV（UTF-8 BOM 便于 Excel 直接打开），返回产物路径。"""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = export_rows(conn, accession)
    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return target
