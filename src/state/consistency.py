"""三处一致性核对（Task 37）：状态 / 确认记录 / 出站请求日志。

验收故事通过判据：同一检查号在三处必须一致。不一致就导出差异行到
reports/consistency_diff.csv（测试传 tmp_path），并返回显式错误码 CONSISTENCY_DIFF。

检出的差异类型：
- 已确认但无出站日志（确认后没有写回记录）
- 出站成功但状态未推进（有成功写回、状态却没到已回写）
- 已确认/已回写但无确认记录
- 有确认记录但状态仍是待对照/未判定（驳回后的「待确认」是合法态，不算差异）
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Dict, List, Optional, Union

from src import errors
from src.state import machine, models

LOG = logging.getLogger("ultrasound_qc.state")

DEFAULT_REPORT_NAME = "consistency_diff.csv"
CSV_HEADER = ("accession", "entry_id", "idempotency_key", "diff_kind", "detail")


def _index_by_entry(rows: List[Dict[str, object]]) -> Dict[str, Dict[str, object]]:
    return {str(r["entry_id"]): r for r in rows}


def compare(conn) -> List[Dict[str, object]]:
    """三处比对，返回差异行（一致时为空列表）。"""
    entries = _index_by_entry(models.query(
        conn, "SELECT entry_id, accession, report_version_id, status, text_offset "
              "FROM report_entries"
    ))
    confirms = _index_by_entry(models.query(conn, "SELECT * FROM confirmations"))
    outbound = models.query(
        conn, "SELECT * FROM outbound_log WHERE direction = 'writeback'"
    )
    by_key = {str(r["idempotency_key"]): r for r in outbound}
    by_entry = {str(r["entry_id"]): r for r in outbound if r.get("entry_id")}

    diffs: List[Dict[str, object]] = []

    def add(entry_id: str, kind: str, detail: str, key: str = "") -> None:
        entry = entries.get(entry_id, {})
        if not key:
            key = str(confirms.get(entry_id, {}).get("idempotency_key") or "")
        if not key:
            out_row = by_entry.get(entry_id, {})
            key = str(out_row.get("idempotency_key") or "")
        diffs.append({
            "accession": str(entry.get("accession") or ""),
            "entry_id": entry_id,
            "idempotency_key": key,
            "diff_kind": kind,
            "detail": detail,
        })

    # 覆盖所有「有状态推进 / 有确认 / 有出站」的条目。
    candidates = set(entries)
    candidates |= set(confirms)
    for row in outbound:
        if row.get("entry_id"):
            candidates.add(str(row["entry_id"]))

    for entry_id in candidates:
        entry = entries.get(entry_id, {})
        status = str(entry.get("status") or "")
        conf = confirms.get(entry_id)
        key = str(conf.get("idempotency_key") or "") if conf else ""
        out = by_key.get(key) if key else None
        if out is None:
            # 「出站成功但状态未推进」的条目往往没有确认记录，按 entry_id 兜底查找。
            out = by_entry.get(entry_id)

        # 1) 已确认但无出站日志
        if status == machine.STATUS_CONFIRMED and out is None:
            add(entry_id, "已确认但无出站日志", "状态为「已确认」，outbound_log 无对应写回记录", key)

        # 2) 出站成功但状态未推进
        if out is not None and out.get("result") == "success" \
                and status not in (machine.STATUS_CONFIRMED, machine.STATUS_WRITTEN_BACK):
            add(entry_id, "出站成功但状态未推进",
                f"outbound_log result=success，当前状态「{status}」", key)

        # 3) 已确认/已回写但无确认记录
        if status in (machine.STATUS_CONFIRMED, machine.STATUS_WRITTEN_BACK) and conf is None:
            add(entry_id, "已确认但无确认记录", f"状态「{status}」，confirmations 无对应记录")

        # 4) 有确认记录但状态未推进（驳回后的「待确认」保留原确认记录，是合法态）
        if conf is not None and status in (machine.STATUS_PENDING_REVIEW, machine.STATUS_UNDECIDED):
            add(entry_id, "有确认记录但状态未推进",
                f"confirmations 已有记录，当前状态「{status}」", key)

    diffs.sort(key=lambda d: (str(d["accession"]), str(d["entry_id"]), str(d["diff_kind"])))
    return diffs


def export_diff(conn, path: Optional[Union[str, Path]] = None,
                diffs: Optional[List[Dict[str, object]]] = None) -> str:
    """差异行导出 CSV；测试传 tmp_path，生产默认落 reports/consistency_diff.csv。"""
    if diffs is None:
        diffs = compare(conn)
    if path is None:
        path = Path(__file__).resolve().parents[2] / "reports" / DEFAULT_REPORT_NAME
    target = Path(path)
    if target.parent and str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(CSV_HEADER))
        writer.writeheader()
        for row in diffs:
            writer.writerow({name: row.get(name, "") for name in CSV_HEADER})
    LOG.info("一致性差异导出 %d 行：%s", len(diffs), target)
    return str(target)


def check(conn, *, export_path: Optional[Union[str, Path]] = None) -> Dict[str, object]:
    """核对入口：一致返回 ok=True；不一致导出差异并返回 CONSISTENCY_DIFF（不抛异常）。"""
    diffs = compare(conn)
    if not diffs:
        return {"ok": True, "error_code": None, "diffs": [], "exported": None}
    exported = export_diff(conn, export_path, diffs)
    return {
        "ok": False, "error_code": errors.CONSISTENCY_DIFF, "diffs": diffs,
        "exported": exported,
    }
