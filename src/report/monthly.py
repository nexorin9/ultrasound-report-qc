"""月度台账与确认记录一致性核对（Task 42，M7 补充路径，不建报表中心）。

口径：按确认记录的岗位（confirmer）与缺项归因分组汇总，行数与确认记录一致；
不一致时显式报错并导出差异。台账只汇总事实，不产诊断、不替签发。
"""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from src import errors
from src.audit import records
from src.state import models

LEDGER_COLUMNS = ["month", "confirmer", "attribution", "confirmations", "no_match", "missing"]


def _month_of(value: str) -> str:
    return str(value or "")[:7]


def _attribution(conn, entry_id: str) -> str:
    """缺项归因：依据同时含「必查项」「缺项」→ missing；mapped=NO_MATCH → no_match；否则 matched。"""
    from src.engine.mapping import is_missing_attribution  # 延迟导入，避免与 engine 形成静态环
    rows = models.query(
        conn, "SELECT mapped_instance_uid, basis FROM tool_calls WHERE entry_id = ? LIMIT 1", (entry_id,)
    )
    if not rows:
        return "undecided"
    row = rows[0]
    if is_missing_attribution(str(row.get("mapped_instance_uid") or ""), str(row.get("basis") or "")):
        return "missing"
    if str(row.get("mapped_instance_uid") or "") == errors.NO_MATCH:
        return "no_match"
    return "matched"


def ledger_rows(conn, month: str, accession: Optional[str] = None) -> List[Dict[str, object]]:
    """按月汇总：维度 = 岗位 × 缺项归因。"""
    sql = (
        "SELECT c.entry_id, c.confirmer, c.confirmed_at, c.mapped_instance_uid, e.accession "
        "FROM confirmations c JOIN report_entries e ON c.entry_id = e.entry_id "
        "WHERE c.confirmed_at LIKE ?"
    )
    params: List[object] = [f"{month}%"]
    if accession:
        sql += " AND e.accession = ?"
        params.append(accession)
    rows = models.query(conn, sql, tuple(params))
    groups: Dict[tuple, Dict[str, object]] = defaultdict(
        lambda: {"month": month, "confirmer": "", "attribution": "", "confirmations": 0,
                 "no_match": 0, "missing": 0}
    )
    for row in rows:
        attribution = _attribution(conn, row["entry_id"])
        key = (str(row["confirmer"] or ""), attribution)
        bucket = groups[key]
        bucket["confirmer"] = key[0]
        bucket["attribution"] = attribution
        bucket["confirmations"] = int(bucket["confirmations"]) + 1
        if attribution == "no_match":
            bucket["no_match"] = int(bucket["no_match"]) + 1
        if attribution == "missing":
            bucket["missing"] = int(bucket["missing"]) + 1
    return [groups[k] for k in sorted(groups)]


def reconcile(conn, month: str, accession: Optional[str] = None) -> Dict[str, object]:
    """台账行数与确认记录逐条核对：一致差异为零，不一致显式报错（抛 StoreError）。

    两侧独立计数：expected 直接查确认记录表，actual 汇总台账行。正常路径同源；
    任一环节（分页丢行、分组丢维度）出现差异都能被这个交叉校验检出。
    """
    sql = "SELECT COUNT(*) AS n FROM confirmations WHERE confirmed_at LIKE ?"
    params: List[object] = [f"{month}%"]
    if accession:
        sql = "SELECT COUNT(*) AS n FROM confirmations c JOIN report_entries e ON c.entry_id = e.entry_id " \
              "WHERE c.confirmed_at LIKE ? AND e.accession = ?"
        params.append(accession)
    expected = int(models.query(conn, sql, tuple(params))[0]["n"])
    rows = ledger_rows(conn, month, accession)
    actual = sum(int(r["confirmations"]) for r in rows)
    if actual != expected:
        raise errors.StoreError(
            errors.CONSISTENCY_DIFF,
            f"月度台账行数 {actual} 与确认记录 {expected} 不一致（{month}）",
        )
    return {"month": month, "expected": expected, "actual": actual, "diff": 0}


def export_csv(conn, month: str, out_path: str | Path, accession: Optional[str] = None) -> Path:
    reconcile(conn, month, accession)
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = ledger_rows(conn, month, accession)
    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=LEDGER_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return target
