"""幂等键、重放与断点续跑（Task 10 / 36）。

幂等键口径与 models.idempotency_key / events / confirmations 完全一致：
    检查号(accession) + 报告版本(report_version_id) + 条目 id(entry_id)

三条口径：
- 重复投递：同一幂等键已有确认记录 → 跳过（REPLAY_SKIPPED），不产生第二条记录。
- 重放：已确认但尚未回写成功的条目，按幂等键重放写回；确认记录数不变，
  成功后只更新 writeback_result 并推进「已回写」，不新增确认记录。
- 断点续跑：状态与幂等键都落库；服务重启（换连接指向同一 DB_PATH）后
  未完成条目仍可查，状态保持，不丢、不重复写。
"""

from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional

from src import errors
from src.state import machine, models

LOG = logging.getLogger("ultrasound_qc.state")

SUCCESS_RESULT = "draft_ok"


def key(accession: str, report_version_id: str, entry_id: str) -> str:
    """幂等键 = 检查号 + 报告版本 + 条目 id。"""
    return models.idempotency_key(accession, report_version_id, entry_id)


def key_for_entry(conn, entry_id: str) -> str:
    rows = models.query(
        conn, "SELECT accession, report_version_id FROM report_entries WHERE entry_id = ?", (entry_id,)
    )
    if not rows:
        raise errors.StoreError(errors.UNKNOWN_ACCESSION, f"条目不存在：{entry_id}")
    return key(rows[0]["accession"], rows[0]["report_version_id"], entry_id)


def confirmation_for(conn, idempotency_key: str) -> Optional[Dict[str, object]]:
    rows = models.query(conn, "SELECT * FROM confirmations WHERE idempotency_key = ?", (idempotency_key,))
    return rows[0] if rows else None


def is_duplicate(conn, idempotency_key: str) -> bool:
    return confirmation_for(conn, idempotency_key) is not None


def deliver(conn, idempotency_key: str, *, on_first: Optional[Callable[[], object]] = None) -> Dict[str, object]:
    """重复投递去重：幂等键已存在即跳过并记录日志，不调用 on_first。

    on_first 只在首次投递时执行（调用方在里面落确认记录）。返回值带
    {"status": "new"|"duplicate", "error_code": None|REPLAY_SKIPPED, ...}。
    """
    if is_duplicate(conn, idempotency_key):
        LOG.info("重复投递跳过：幂等键 %s（REPLAY_SKIPPED，不重复写）", idempotency_key)
        return {
            "status": "duplicate", "error_code": errors.REPLAY_SKIPPED,
            "idempotency_key": idempotency_key, "detail": "同一幂等键已落确认记录，跳过",
        }
    value = on_first() if on_first is not None else None
    return {
        "status": "new", "error_code": None, "idempotency_key": idempotency_key,
        "value": value, "detail": "首次投递，已落库",
    }


def pending_writebacks(conn) -> List[Dict[str, object]]:
    """已确认但尚未回写成功的条目：按幂等键可重放。

    判据：条目状态为「已确认」且确认记录 writeback_result 不是成功值。
    """
    rows = models.query(
        conn,
        "SELECT e.entry_id, e.accession, e.report_version_id, e.status, "
        "c.idempotency_key, c.writeback_result, c.mapped_instance_uid, c.decision_source, "
        "c.confidence, c.confirmer, c.confirmed_at "
        "FROM confirmations c JOIN report_entries e ON e.entry_id = c.entry_id "
        "WHERE e.status = ? AND (c.writeback_result IS NULL OR c.writeback_result != ?) "
        "ORDER BY c.confirmed_at, c.idempotency_key",
        (machine.STATUS_CONFIRMED, SUCCESS_RESULT),
    )
    return rows


def consecutive_failures(conn, idempotency_key: str) -> int:
    """从 writeback_attempts 尾部数连续失败次数（重放次数上限的判据）。"""
    rows = models.query(
        conn, "SELECT result FROM writeback_attempts WHERE idempotency_key = ? ORDER BY attempt_no DESC",
        (idempotency_key,),
    )
    n = 0
    for row in rows:
        if row["result"] == "failed":
            n += 1
        else:
            break
    return n


def record_attempt(conn, idempotency_key: str, entry_id: str, attempt_no: int,
                   result: Dict[str, object]) -> Dict[str, object]:
    """一次回写尝试落 writeback_attempts（逐次可查，不静默）。"""
    ok = bool(result.get("ok"))
    conn.execute(
        "INSERT OR IGNORE INTO writeback_attempts "
        "(idempotency_key, entry_id, attempt_no, result, error_code, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (idempotency_key, entry_id, attempt_no, "success" if ok else "failed",
         None if ok else result.get("error_code"),
         str(result.get("detail") or result.get("error_code") or ""), models.now_iso()),
    )
    conn.commit()
    return {"attempt_no": attempt_no, "result": "success" if ok else "failed"}


def replay_pending(conn, writer: Optional[Callable] = None, *,
                   max_attempts: int = 3, sleeper: Optional[Callable[[float], None]] = None) -> Dict[str, object]:
    """按幂等键重放所有「已确认但未回写成功」的条目。

    writer 签名：writer(conn, entry_row, confirmation_row, *, max_attempts=..., sleeper=...) -> dict
    默认用 writeback.writeback_confirmed_entry（延迟导入，避免循环）。

    成功条目不在 pending 列表里，天然不重放；确认记录一条都不会新增。
    连续失败已达 max_attempts 的条目停止自动重放，返回 WRITEBACK_RETRY_EXHAUSTED。
    """
    if writer is None:
        from src.state import writeback
        writer = writeback.writeback_confirmed_entry

    results: List[Dict[str, object]] = []
    for row in pending_writebacks(conn):
        key_value = row["idempotency_key"]
        failures = consecutive_failures(conn, key_value)
        if failures >= max_attempts:
            conn.execute(
                "UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
                (errors.WRITEBACK_RETRY_EXHAUSTED, key_value),
            )
            conn.commit()
            LOG.error("条目 %s 连续 %d 次回写失败，停止自动重放（%s）",
                      row["entry_id"], failures, errors.WRITEBACK_RETRY_EXHAUSTED)
            results.append({
                "ok": False, "entry_id": row["entry_id"], "idempotency_key": key_value,
                "error_code": errors.WRITEBACK_RETRY_EXHAUSTED, "attempts": failures,
            })
            continue
        remaining = max_attempts - failures
        outcome = writer(conn, row, confirmation_for(conn, key_value) or row,
                         max_attempts=remaining, sleeper=sleeper)
        results.append(dict(outcome, entry_id=row["entry_id"], idempotency_key=key_value))
    return {"replayed": len(results), "results": results}


def unfinished_entries(conn) -> List[Dict[str, object]]:
    """断点续跑：仍未确认/未回写的条目（含无确认记录的待对照/待确认）。"""
    return models.query(
        conn,
        "SELECT e.entry_id, e.accession, e.report_version_id, e.status, "
        "c.idempotency_key, c.writeback_result FROM report_entries e "
        "LEFT JOIN confirmations c ON c.entry_id = e.entry_id "
        "WHERE e.status IN (?, ?) OR (e.status = ? AND (c.writeback_result IS NULL OR c.writeback_result != ?)) "
        "ORDER BY e.text_offset",
        (machine.STATUS_PENDING_REVIEW, machine.STATUS_PENDING_CONFIRM,
         machine.STATUS_CONFIRMED, SUCCESS_RESULT),
    )


def resume(conn, *, processor: Optional[Callable] = None) -> Dict[str, object]:
    """重启后从库里读未完成条目继续处理：状态保持，不重置、不重复写。

    processor 可选，签名 processor(conn, entry_row) -> dict；不传时只返回待续跑清单，
    供调用方（常驻服务 / CLI）按同一状态机继续。
    """
    rows = unfinished_entries(conn)
    results = []
    if processor is not None:
        for row in rows:
            results.append(processor(conn, row))
    LOG.info("断点续跑：库中未完成条目 %d 条（状态保持）", len(rows))
    return {"resumed": len(rows), "entries": rows, "results": results}


def confirmation_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM confirmations").fetchone()["n"]
