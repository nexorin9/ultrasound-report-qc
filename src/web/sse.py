"""SSE 事件流：按事件刷新 + 断线重连补发（Task 12/39）。

口径（对应源侧 interface.py 每个 process/execute 事件后 yield）：
- 每次业务事件（新事件入队、确认、写回结果、告警）落一行 sse_events，带自增 seq；
- 页面用 EventSource 连接 /events，服务端按 Last-Event-ID 补发断线期间的事件；
- 补发按 seq 去重：客户端收到 event: refresh 后带 id: <seq>，重连时只发 seq > Last-Event-ID 的行；
- 断线期间的确认动作仍由 /api/confirm 正常写库，恢复后页面读到的是同一份库状态。

实现只依赖标准库 + FastAPI；不引入第三方消息中间件，常驻服务单进程内即可闭环。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Dict, Iterator, List, Optional

from src.state import models

LOG = logging.getLogger("ultrasound_qc.web.sse")

POLL_INTERVAL = 0.5          # 无新事件时的轮询间隔（秒）
HEARTBEAT_EVERY = 15         # 每 N 次轮询发一条注释心跳，避免中间件断连


def publish(conn, event_type: str, accession: Optional[str] = None,
            entry_id: Optional[str] = None, payload: Optional[Dict[str, object]] = None) -> int:
    """落一条 SSE 事件并返回序号（唯一真相源是 sse_events 表）。"""
    cursor = conn.execute(
        "INSERT INTO sse_events (event_type, accession, entry_id, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        (event_type, accession, entry_id, json.dumps(payload or {}, ensure_ascii=False), models.now_iso()),
    )
    conn.commit()
    seq = int(cursor.lastrowid)
    LOG.info("SSE 事件 %d：%s（检查号 %s，条目 %s）", seq, event_type, accession, entry_id)
    return seq


def events_since(conn, last_seq: int = 0, limit: Optional[int] = None) -> List[Dict[str, object]]:
    """取断线期间未收到的事件（seq > last_seq），按序号升序、去重由 seq 单调保证。"""
    sql = "SELECT * FROM sse_events WHERE seq > ? ORDER BY seq"
    params: List[object] = [int(last_seq or 0)]
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return models.query(conn, sql, tuple(params))


def format_event(row: Dict[str, object]) -> str:
    """SSE 线格式：id 为序号（供断线补发）、event 为类型、data 为 JSON。"""
    payload = row.get("payload") or "{}"
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            payload = {}
    data = dict(payload)
    data.setdefault("seq", row["seq"])
    data.setdefault("event_type", row["event_type"])
    data.setdefault("accession", row.get("accession"))
    return (f"id: {row['seq']}\nevent: refresh\n"
            f"data: {json.dumps(data, ensure_ascii=False)}\n\n")


def replay(conn, last_seq: int = 0, limit: Optional[int] = None) -> str:
    """一次性补发断线期间的事件（用于测试与一次性消费），返回 SSE 文本。"""
    return "".join(format_event(row) for row in events_since(conn, last_seq, limit))


def stream(conn, last_seq: int = 0, *, sleep=time.sleep, max_idle: Optional[int] = None) -> Iterator[str]:
    """常驻流：先按 Last-Event-ID 补发，再持续轮询新事件。

    sleep 可注入（测试用），max_idle 限定空轮询次数（测试用；产品默认无限，由客户端断开结束）。
    """
    cursor = int(last_seq or 0)
    idle = 0
    while True:
        rows = events_since(conn, cursor)
        if rows:
            idle = 0
            for row in rows:
                cursor = max(cursor, int(row["seq"]))
                yield format_event(row)
        else:
            idle += 1
            yield ": heartbeat\n\n" if idle % HEARTBEAT_EVERY == 0 else ": keep-alive\n\n"
            if max_idle is not None and idle >= max_idle:
                return
        sleep(POLL_INTERVAL)
