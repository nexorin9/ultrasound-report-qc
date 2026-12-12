"""事件入队与逐条处理（M2 主干切片 + Task 4 监听深度）。

正式事件规范（本轮落盘，见 EVENT_FIELDS）：对端是 RIS 的报告完成事件（厂商推送或 HL7 v2 ORU/RAD 消息），
凭据从环境变量读（RIS_WRITE_TOKEN）。本轮事件源为**脱敏样例投递**（data/samples/）——
测试替身只用于验证，不是最终对接方式；字段规范与错误语义按本节，后续任务接真实投递时不改业务层。

口径：
- 处理一条事件产生一条可核对记录（events 表一行 + 该检查的逐条映射记录）。
- 事件字段缺失显式记 EVENT_MISSING_FIELD 并进 rejected_rows，不猜、不入队。
- 幂等键 = 检查号 + 报告版本 + 条目 id（与确认记录同一口径）：同一业务事件即使换了 event_id
  重复投递，也撞 UNIQUE 被跳过并记日志，不重复处理、不重复写记录。条目 id 缺省时按整份报告口径记 'ALL'。
- 断线重连与退避按源侧口径（multiplier=1、min=4、max=10、stop_after_attempt(3)，见 src/listener/retry.py）：
  连接类失败逐次退避重试并逐次记账（attempt_count / last_attempt_at），连续 3 次失败返回显式错误码
  RECONNECT_FAILED；此时事件仍留在队列里可续跑，条目状态不被改写。业务性失败（歧义绑定等）不重试。
- 断点续跑：队列状态落库（events.status），服务重启后未处理事件仍在队列并可继续。
- 事件只表示「数据到达」，不推进业务状态；状态由映射结果与报告医师的确认决定。
"""

from __future__ import annotations

import json
import logging
from typing import Callable, Dict, Optional

from src import errors
from src.engine import mapping
from src.listener import binding
from src.listener import retry
from src.rules import gate
from src.state import models

LOG = logging.getLogger("ultrasound_qc.listener")

EVENT_TYPE = "new_report"
# 条目 id 缺省时的幂等键口径：整份报告级事件（一次投递覆盖该报告版本的全部条目）。
ENTRY_SCOPE_ALL = "ALL"

# 正式事件规范（字段 → 含义）。缺任一项显式报 EVENT_MISSING_FIELD。
EVENT_FIELDS = {
    "event_id": "事件 id（投递侧标识，重复投递由业务幂等键判定）",
    "event_type": "事件类型（本轮：new_report）",
    "accession": "检查号（权威键，RIS 为权威源）",
    "report_version_id": "报告版本 id（同一检查可有多版）",
    "study_uid": "图像包 study uid（PACS 为权威源）",
    "received_at": "事件到达时间（ISO8601，UTC）",
}
EVENT_OPTIONAL_FIELDS = ("source", "message_id", "entry_id")

INSERTERS = {
    "exams": models.insert_exam,
    "report_versions": models.insert_report_version,
    "image_packages": models.insert_image_package,
    "image_instances": models.insert_image_instance,
    "profile_items": models.insert_profile_item,
}


def missing_event_fields(event: Dict[str, object]) -> list:
    return [f for f in EVENT_FIELDS if not str(event.get(f) or "").strip()]


def validate_event(event: Dict[str, object]) -> Optional[str]:
    return errors.EVENT_MISSING_FIELD if missing_event_fields(event) else None


def event_idempotency_key(accession: str, report_version_id: str, entry_id: Optional[str] = None) -> str:
    """事件幂等键：检查号 + 报告版本 + 条目 id（与确认记录同一口径）。"""
    entry = str(entry_id or "").strip() or ENTRY_SCOPE_ALL
    return models.idempotency_key(str(accession).strip(), str(report_version_id).strip(), entry)


def enqueue(conn, event: Dict[str, object]) -> Dict[str, object]:
    """事件入队：字段缺失显式拒绝并进脏行表；幂等键撞车即跳过并记日志。"""
    missing = missing_event_fields(event)
    if missing:
        models.reject(conn, "events", errors.EVENT_MISSING_FIELD, event.get("accession"),
                      json.dumps(event, ensure_ascii=False))
        return {"event_id": event.get("event_id"), "status": "rejected",
                "error_code": errors.EVENT_MISSING_FIELD, "detail": "缺字段：" + "、".join(missing)}

    event_id = str(event["event_id"]).strip()
    key = event_idempotency_key(str(event["accession"]), str(event["report_version_id"]), event.get("entry_id"))

    existing = models.query(conn, "SELECT * FROM events WHERE idempotency_key = ?", (key,))
    if existing:
        LOG.info("重复事件跳过：幂等键 %s（已入队事件 %s，本次 event_id %s）",
                 key, existing[0]["event_id"], event_id)
        return {"event_id": event_id, "status": "duplicate", "error_code": errors.EVENT_DUPLICATE,
                "idempotency_key": key, "detail": "同一业务事件已入队，不重复处理"}

    try:
        conn.execute(
            "INSERT INTO events (event_id, event_type, accession, report_version_id, study_uid, entry_id, "
            "received_at, source, status, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
            (event_id, str(event.get("event_type") or EVENT_TYPE), str(event["accession"]).strip(),
             str(event["report_version_id"]).strip(), str(event["study_uid"]).strip(),
             (str(event.get("entry_id") or "").strip() or None), str(event["received_at"]).strip(),
             event.get("source"), key),
        )
        conn.commit()
    except Exception as exc:  # 并发投递撞 UNIQUE：跳过并记日志，不重复入队
        conn.rollback()
        LOG.info("重复事件跳过（并发撞幂等键）：%s（%s）", key, exc)
        return {"event_id": event_id, "status": "duplicate", "error_code": errors.EVENT_DUPLICATE,
                "idempotency_key": key, "detail": "同一业务事件已入队，不重复处理"}

    LOG.info("事件入队：%s（幂等键 %s）", event_id, key)
    return {"event_id": event_id, "status": "queued", "error_code": None,
            "idempotency_key": key, "detail": "已入队"}


def pending_events(conn) -> list:
    """队列中仍未处理的事件（状态落库，重启后从这里继续）。"""
    return models.query(conn, "SELECT * FROM events WHERE status = 'queued' ORDER BY received_at")


def _record_attempt(conn, event_id: str, attempt: int) -> None:
    """逐次记账：第几次尝试、什么时候试的（可核对是哪几次失败）。"""
    conn.execute("UPDATE events SET attempt_count = ?, last_attempt_at = ? WHERE event_id = ?",
                 (attempt, models.now_iso(), event_id))
    conn.commit()


def _handle_once(conn, event_row: Dict[str, object]) -> Dict[str, object]:
    """单次尝试：按权威键绑定 → 逐条目映射。不写事件台账（由调用方落状态）。"""
    bound = binding.bind(conn, event_row["accession"], event_row["report_version_id"], event_row["study_uid"])
    if not bound.ok:
        return {"event_id": event_row["event_id"], "status": "failed", "error_code": bound.error_code,
                "entry_count": 0, "mapping_count": 0, "no_match_count": 0}

    # 规则守门（Task 8）：数量口径对不上就落告警，本次映射按「暂不判定缺项」执行。
    # 顺序必须在映射之前 —— 告警先落库，rule_decider 才看得到，缺项归因据此收口。
    # 事件重放时告警按 UNIQUE 幂等，不重复写。
    gate_result = gate.run_gate(conn, event_row["accession"])
    records = mapping.run_exam(conn, event_row["accession"], event_row["report_version_id"], event_row["study_uid"])
    return {
        "event_id": event_row["event_id"], "status": "processed", "error_code": None,
        "entry_count": len(records),
        "mapping_count": sum(1 for r in records if r.mapped_instance_uid != "NO_MATCH"),
        "no_match_count": sum(1 for r in records if r.mapped_instance_uid == "NO_MATCH"),
        "gate_warnings": len(gate_result["warnings"]),
    }


def process_event(conn, event_row: Dict[str, object], *, handler: Optional[Callable] = None,
                  attempts: int = retry.MAX_ATTEMPTS,
                  sleeper: Optional[Callable[[float], None]] = None) -> Dict[str, object]:
    """处理一条事件：连接类失败按退避重试（最多 3 次），耗尽后显式报错。

    失败不静默：每次失败写日志、逐次记账；耗尽后事件状态保持 'queued'（可续跑）并记 RECONNECT_FAILED，
    条目状态与原文不被改写。业务性失败（歧义绑定等）不重试，直接落 'failed' 并记错误码。
    """
    handler = handler or _handle_once
    event_id = event_row["event_id"]
    last_error: Optional[str] = None

    for attempt in range(1, attempts + 1):
        _record_attempt(conn, event_id, attempt)
        try:
            result = handler(conn, event_row)
        except retry.RETRYABLE_ERRORS as exc:
            last_error = str(exc)
            LOG.warning("事件 %s 第 %d/%d 次失败（断线）：%s", event_id, attempt, attempts, exc)
            if attempt < attempts:
                wait = retry.wait_seconds(attempt)
                LOG.info("退避 %.1f 秒后重试事件 %s", wait, event_id)
                (sleeper or retry.time.sleep)(wait)
            continue

        conn.execute("UPDATE events SET status = ?, error_code = ?, processed_at = ? WHERE event_id = ?",
                     (result["status"], result.get("error_code"), models.now_iso(), event_id))
        conn.commit()
        LOG.info("事件 %s 处理结束：%s", event_id, result["status"])
        return dict(result, attempts=attempt)

    # 连续 attempts 次失败：显式报错，事件留在队列可续跑，条目状态保持原样
    conn.execute("UPDATE events SET status = 'queued', error_code = ?, processed_at = ? WHERE event_id = ?",
                 (errors.RECONNECT_FAILED, models.now_iso(), event_id))
    conn.commit()
    LOG.error("事件 %s 连续 %d 次失败，显式报错 %s：%s（条目状态未改动，事件仍在队列）",
              event_id, attempts, errors.RECONNECT_FAILED, last_error)
    return {"event_id": event_id, "status": "queued", "error_code": errors.RECONNECT_FAILED,
            "attempts": attempts, "entry_count": 0, "mapping_count": 0, "no_match_count": 0,
            "detail": f"连续 {attempts} 次失败：{last_error}"}


def drain(conn, limit: Optional[int] = None, *, handler: Optional[Callable] = None,
          attempts: int = retry.MAX_ATTEMPTS, sleeper: Optional[Callable[[float], None]] = None) -> list:
    """处理队列中排队的事件（常驻服务与定时作业共用这一入口）。"""
    rows = pending_events(conn)
    if limit:
        rows = rows[:limit]
    return [process_event(conn, row, handler=handler, attempts=attempts, sleeper=sleeper) for row in rows]


def resume(conn, *, limit: Optional[int] = None, handler: Optional[Callable] = None,
           attempts: int = retry.MAX_ATTEMPTS, sleeper: Optional[Callable[[float], None]] = None) -> Dict[str, object]:
    """断点续跑：服务重启后从库里读未处理事件继续（队列状态落库，重启不丢）。

    重启后先探活重连（按退避口径），再处理仍排队的事件；重连失败显式报错，不静默跳过。
    """
    conn = retry.reconnect(conn, attempts=attempts, sleeper=sleeper)
    rows = pending_events(conn)
    LOG.info("重启续跑：队列中仍有 %d 条未处理事件", len(rows))
    results = drain(conn, limit=limit, handler=handler, attempts=attempts, sleeper=sleeper)
    return {"resumed": len(rows), "results": results}


def ingest_sample(conn, sample: Dict[str, object]) -> Dict[str, int]:
    """脱敏样例投递（本轮事件源）：把样例写入五类实体，脏行按错误码进 rejected 表。"""
    counts = {t: 0 for t in INSERTERS}
    counts["report_entries"] = 0
    counts["rejected"] = 0

    def put(table: str, raw: Dict[str, object]) -> None:
        status, _value = INSERTERS[table](conn, raw)
        if status == "inserted":
            counts[table] += 1
        else:
            counts["rejected"] += 1

    put("exams", sample["exam"])
    put("report_versions", sample["report_version"])
    put("image_packages", sample["image_package"])
    for raw in sample.get("instances", []):
        put("image_instances", raw)
    for raw in sample.get("profile_items", []):
        put("profile_items", raw)

    report_len = len(str(sample["report_version"].get("report_text") or ""))
    for raw in sample.get("entries", []):
        status, _value = models.insert_report_entry(conn, raw, report_text_len=report_len)
        if status == "inserted":
            counts["report_entries"] += 1
        else:
            counts["rejected"] += 1
    return counts
