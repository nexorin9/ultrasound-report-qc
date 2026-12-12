"""RIS 新报告事件正式字段规范与入站接收台账（Task 14）。

对端是 RIS 的报告完成事件（厂商推送 / HL7 v2 ORU/RAD / 消息中间件）：
字段规范本轮落盘，缺任一项显式 EVENT_MISSING_FIELD，原事件不丢弃 ——
先记入站接收台账 inbound_receipts（event_id / source / received_at / payload_digest /
payload_summary / error_code），摘要只保留占位编号，不落患者可识别明细。

事件源由 EVENT_SOURCE 决定（见 src/listener/source.py）；脱敏样例投递只作测试层。
入站台账在校验之前落库，缺字段被拒仍可按 event_id + source 查到原文摘要。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Dict, List, Optional

from src import errors
from src.listener import queue
from src.state import models

LOG = logging.getLogger("ultrasound_qc.listener")

# 正式事件必备字段（spec.md「检查记录」口径）：缺任一项显式拒收，不猜、不合并。
EVENT_FIELDS = {
    "accession": "检查号（权威键，RIS 为权威源）",
    "report_version_id": "报告版本 id（同一检查可有多版）",
    "report_done_at": "报告完成时间（ISO8601，UTC）",
    "reporter": "报告医师（占位标识，不落真实姓名）",
    "exam_type": "检查类型（来自院内可编辑口径，不硬编码条目数）",
}


def flatten_event(sample: Dict[str, object]) -> Dict[str, object]:
    """投递样例 → 扁平事件字段；已是扁平事件则原样返回。

    样例把字段分散在 event / exam / report_version 三段（当前事件源仅用于测试），
    正式通道投递的是扁平事件。这里只做字段归位，不猜值、不改写原文。
    """
    if not isinstance(sample, dict):
        return {}
    if "event" not in sample:
        return dict(sample)
    event = dict(sample.get("event") or {})
    sources = (sample.get("exam") or {}, sample.get("report_version") or {})
    for key in EVENT_FIELDS:
        if str(event.get(key) or "").strip():
            continue
        for source in sources:
            if isinstance(source, dict) and source.get(key) is not None:
                event[key] = source[key]
                break
    return event


def missing_event_fields(event: Dict[str, object]) -> List[str]:
    """逐字段必填校验：空串、空白、None 都算缺失。"""
    return [name for name in EVENT_FIELDS if not str((event or {}).get(name) or "").strip()]


def validate_event(event: Dict[str, object]) -> Optional[str]:
    return errors.EVENT_MISSING_FIELD if missing_event_fields(event) else None


def _payload_digest(event: Dict[str, object]) -> str:
    canonical = json.dumps(event, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _payload_summary(event: Dict[str, object]) -> str:
    """摘要只保留规范字段（全部为脱敏占位），不写整段报告原文。"""
    return json.dumps({k: event.get(k) for k in EVENT_FIELDS}, ensure_ascii=False, sort_keys=True, default=str)


def record_receipt(conn, event: Dict[str, object], source: str,
                   error_code: Optional[str] = None) -> Dict[str, object]:
    """先记入站接收记录，再校验；同一 (event_id, source) 重复到达不重复写。"""
    digest = _payload_digest(event)
    event_id = str(event.get("event_id") or "").strip() or f"<EXAMPLE_EVENT_{digest[:12]}>"
    existing = models.query(
        conn, "SELECT * FROM inbound_receipts WHERE event_id = ? AND source = ?", (event_id, source)
    )
    if existing:
        return existing[0]
    conn.execute(
        "INSERT INTO inbound_receipts (event_id, source, received_at, payload_digest, payload_summary, error_code) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (event_id, str(source), str(event.get("received_at") or models.now_iso()), digest,
         _payload_summary(event), error_code),
    )
    conn.commit()
    return models.query(
        conn, "SELECT * FROM inbound_receipts WHERE event_id = ? AND source = ?", (event_id, source)
    )[0]


def mark_receipt_error(conn, receipt_id: int, error_code: Optional[str]) -> None:
    conn.execute("UPDATE inbound_receipts SET error_code = ? WHERE receipt_id = ?", (error_code, receipt_id))
    conn.commit()


def deliver(conn, event: Dict[str, object], source: str = "sample",
            *, flatten: bool = True) -> Dict[str, object]:
    """投递一条事件：先记 receipt → 逐字段校验 → 合格后入队。

    缺字段返回 EVENT_MISSING_FIELD，原事件原文进 rejected_rows，receipt 留可查摘要；
    合格事件由 queue.enqueue 按既有幂等键入队（不重复写）。
    """
    payload = flatten_event(event) if flatten else dict(event or {})
    receipt = record_receipt(conn, payload, str(source))
    missing = missing_event_fields(payload)
    if missing:
        detail = "缺字段：" + "、".join(missing)
        models.reject(conn, "events", errors.EVENT_MISSING_FIELD, payload.get("accession"),
                      json.dumps(payload, ensure_ascii=False))
        mark_receipt_error(conn, receipt["receipt_id"], errors.EVENT_MISSING_FIELD)
        LOG.warning("事件 %s 字段规范校验失败：%s（原文已保留在入站台账与脏行表）",
                    receipt["event_id"], detail)
        return {"event_id": receipt["event_id"], "status": "rejected",
                "error_code": errors.EVENT_MISSING_FIELD, "missing_fields": missing,
                "receipt_id": receipt["receipt_id"], "detail": detail}

    result = dict(queue.enqueue(conn, payload))
    mark_receipt_error(conn, receipt["receipt_id"], result.get("error_code"))
    result.update({"receipt_id": receipt["receipt_id"], "missing_fields": []})
    return result


def receipt_rows(conn, source: Optional[str] = None) -> list:
    if source:
        return models.query(conn, "SELECT * FROM inbound_receipts WHERE source = ? ORDER BY receipt_id", (source,))
    return models.query(conn, "SELECT * FROM inbound_receipts ORDER BY receipt_id")
