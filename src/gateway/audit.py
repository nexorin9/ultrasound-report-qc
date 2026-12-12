"""调用元数据按检查号导出（M3 可审计性 · Task 28）。

口径（对应源侧 `ToolCallLog` 逐条落记录）：每次模型调用在 `model_calls` 落一行，字段为
请求 id、模型名、耗时、返回可解析性、降级标志、错误码、尝试次数、条目 id、幂等键。
本模块只做按 accession 的查询 / CSV 导出，不写业务表、不推进状态。

只用既有 `model_calls` 表与 `report_entries.accession` 关联，不改 schema.sql。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from src.state import models

EXPORT_COLUMNS = ("accession", "entry_id", "request_id", "model_name", "started_at", "elapsed_ms",
                  "http_status", "parseable", "degraded", "error_code", "attempt_count", "tool_call_id")


def query_by_accession(conn, accession: str,
                       entry_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """按检查号查询调用轨迹（model_calls ↔ report_entries 关联，只读）。"""
    sql = (
        "SELECT e.accession AS accession, c.* FROM model_calls c "
        "JOIN report_entries e ON e.entry_id = c.entry_id WHERE e.accession = ?"
    )
    params: List[Any] = [accession]
    if entry_ids is not None:
        marks = ",".join("?" for _ in entry_ids)
        sql += f" AND c.entry_id IN ({marks})"
        params.extend(entry_ids)
    sql += " ORDER BY c.started_at, c.entry_id"
    return models.query(conn, sql, tuple(params))


def summary(conn, accession: str) -> Dict[str, int]:
    """按检查号汇总：调用条数、可解析 / 降级 / 失败条数。"""
    rows = query_by_accession(conn, accession)
    return {
        "calls": len(rows),
        "entries": len({r["entry_id"] for r in rows}),
        "parseable": sum(1 for r in rows if int(r["parseable"]) == 1),
        "degraded": sum(1 for r in rows if int(r["degraded"]) == 1),
        "failed": sum(1 for r in rows if r["error_code"]),
    }


def export_csv(conn, accession: str, path: str,
               entry_ids: Optional[Sequence[str]] = None) -> Path:
    """导出 CSV：条目、请求 id、模型、耗时、可解析性、降级标志逐列可见。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = query_by_accession(conn, accession, entry_ids)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(EXPORT_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in EXPORT_COLUMNS})
    return target
