"""事件源适配层（Task 14）与 500 条/日规模跑批（Task 16）。

EVENT_SOURCE 决定订阅方式：
- message_queue：消息中间件订阅（RIS_MQ_URL / RIS_MQ_TOPIC / RIS_WRITE_TOKEN），真实出站拉取；
- http_callback：RIS HTTP 回调推送（RIS_CALLBACK_TOKEN 校验），回调入口逐条投递；
- sample：脱敏样例投递，**仅用于测试**，不是最终事件源。

三条通道都走同一字段规范与入站台账（src/listener/event_schema.py），产品代码不只适配样例。
非法 EVENT_SOURCE 显式 EVENT_SOURCE_UNKNOWN，不静默回退到样例通道。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from src import errors
from src.listener import event_schema, queue
from src.state import models

EVENT_SOURCE_ENV = "EVENT_SOURCE"
# 未显式配置时沿用本轮的事件源（脱敏样例投递）；生产应显式设置 EVENT_SOURCE。
DEFAULT_EVENT_SOURCE = "sample"
EVENT_SOURCES = {
    "message_queue": "消息中间件订阅（RIS_MQ_URL / RIS_MQ_TOPIC）",
    "http_callback": "RIS HTTP 回调推送（RIS_CALLBACK_TOKEN）",
    "sample": "脱敏样例投递（仅测试层，不是最终事件源）",
}


def resolve_source_name(environ: Optional[Dict[str, str]] = None) -> str:
    """按 EVENT_SOURCE 选通道；取值不在规范内显式拒绝，不降级到样例。"""
    env = environ if environ is not None else os.environ
    name = str(env.get(EVENT_SOURCE_ENV) or DEFAULT_EVENT_SOURCE).strip().lower()
    if name not in EVENT_SOURCES:
        raise errors.StoreError(
            errors.EVENT_SOURCE_UNKNOWN,
            f"EVENT_SOURCE={name!r} 不在规范内，可选：{', '.join(EVENT_SOURCES)}",
        )
    return name


class EventSource:
    """通道基类：所有通道共用字段规范、入站台账与幂等入队。"""

    name = ""

    def deliver(self, conn, event: Dict[str, object], **kwargs) -> Dict[str, object]:
        return event_schema.deliver(conn, event, source=self.name, **kwargs)

    def pull(self, conn, *args, **kwargs) -> List[Dict[str, object]]:
        raise NotImplementedError(f"{self.name} 通道没有拉取入口")


class MessageQueueSource(EventSource):
    """消息中间件订阅：从 RIS_MQ_URL 拉取报告完成事件，凭据从环境变量读。"""

    name = "message_queue"

    def __init__(self, environ: Optional[Dict[str, str]] = None) -> None:
        env = environ if environ is not None else os.environ
        self.url = str(env.get("RIS_MQ_URL") or "").strip()
        self.topic = str(env.get("RIS_MQ_TOPIC") or "").strip()
        self.token = str(env.get("RIS_WRITE_TOKEN") or "").strip()

    @staticmethod
    def http_fetch(url: str, topic: str, token: str, timeout: float = 10.0) -> list:
        """真实出站 GET（httpx），非 2xx 显式报错；测试可注入 fetcher 替身。"""
        import httpx

        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = httpx.get(url, params={"topic": topic} if topic else None,
                             headers=headers, timeout=timeout)
        if response.status_code >= 400:
            raise errors.StoreError(errors.HTTP_ERROR, f"消息中间件拉取失败：HTTP {response.status_code}")
        payload = response.json()
        events = payload.get("events", []) if isinstance(payload, dict) else payload
        return list(events or [])

    def pull(self, conn, *, fetcher: Optional[Callable] = None,
             limit: Optional[int] = None, timeout: float = 10.0) -> List[Dict[str, object]]:
        if not self.url:
            raise errors.StoreError(errors.AUTH_FAILED, "RIS_MQ_URL 未设置：消息中间件订阅通道不可用")
        fetch = fetcher or self.http_fetch
        events = fetch(self.url, self.topic, self.token, timeout)
        if limit:
            events = events[:limit]
        return [self.deliver(conn, event) for event in events]


class HttpCallbackSource(EventSource):
    """HTTP 回调：RIS 推送报告完成事件到本服务，校验回调令牌后逐条投递。"""

    name = "http_callback"
    TOKEN_HEADER = "X-Callback-Token"

    def __init__(self, environ: Optional[Dict[str, str]] = None) -> None:
        env = environ if environ is not None else os.environ
        self.token = str(env.get("RIS_CALLBACK_TOKEN") or "").strip()

    def receive(self, conn, event: Dict[str, object], headers: Optional[Dict[str, str]] = None
                ) -> Dict[str, object]:
        if self.token and str((headers or {}).get(self.TOKEN_HEADER) or "").strip() != self.token:
            raise errors.StoreError(errors.AUTH_FAILED, "HTTP 回调令牌缺失或不匹配")
        return self.deliver(conn, event)

    def pull(self, conn, *, events: Iterable[Dict[str, object]] = (),
             headers: Optional[Dict[str, str]] = None) -> List[Dict[str, object]]:
        """批量处理回调收件箱（推送通道的落地入口，不额外订阅第二套通道）。"""
        return [self.receive(conn, event, headers) for event in events]


class SampleSource(EventSource):
    """脱敏样例投递：仅测试层；正式事件源由 EVENT_SOURCE 选上面两条通道。"""

    name = "sample"

    def __init__(self, environ: Optional[Dict[str, str]] = None) -> None:
        self.environ = environ if environ is not None else os.environ

    @staticmethod
    def load(path: str) -> list:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            return list(doc.get("events") or [doc])
        return list(doc or [])

    def pull(self, conn, path: str, *, limit: Optional[int] = None) -> List[Dict[str, object]]:
        samples = self.load(path)
        if limit:
            samples = samples[:limit]
        return [self.deliver(conn, sample) for sample in samples]


def make_source(name: Optional[str] = None, environ: Optional[Dict[str, str]] = None) -> EventSource:
    resolved = str(name or resolve_source_name(environ)).strip().lower()
    if resolved not in EVENT_SOURCES:
        raise errors.StoreError(errors.EVENT_SOURCE_UNKNOWN, f"未知事件源：{resolved}")
    return {"message_queue": MessageQueueSource, "http_callback": HttpCallbackSource,
            "sample": SampleSource}[resolved](environ=environ)


def deliver_event(conn, event: Dict[str, object], *, source: Optional[str] = None,
                  environ: Optional[Dict[str, str]] = None, **kwargs) -> Dict[str, object]:
    """按 EVENT_SOURCE 选通道投递一条事件（显式 source 优先，用于测试）。"""
    adapter = make_source(source, environ)
    if isinstance(adapter, HttpCallbackSource):
        return adapter.receive(conn, event, kwargs.pop("headers", None))
    return adapter.deliver(conn, event, **kwargs)


# ---------------------------------------------------------------- Task 16 规模跑批

def _write_run_summary(conn, summary_date: str, metrics: Dict[str, int]) -> None:
    """与每日运行摘要同一张表、同一计数来源（run_summaries，按日期 + 指标幂等）。"""
    for metric, value in metrics.items():
        conn.execute(
            "INSERT INTO run_summaries (summary_date, metric, value, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(summary_date, metric) DO UPDATE SET value = excluded.value",
            (summary_date, metric, int(value), models.now_iso()),
        )
    conn.commit()


def run_bench(sample_path: str, db_path: Optional[str] = None, *, source: str = "sample",
              fail_event_ids: Optional[Sequence[str]] = None,
              sleeper: Optional[Callable[[float], None]] = None,
              redeliver: bool = True, quiet: bool = False) -> Dict[str, object]:
    """500 条/日规模跑批：投递数 = 已处理数 + 失败数；失败留队可重跑、重跑不重复写。

    参数
      sample_path  脱敏事件样例 JSON（{"events": [...]} 或单条样例对象）
      db_path      SQLite 路径；None 时读 DB_PATH（测试走 tmp_path）
      source       事件源标签（规模跑批默认样例投递）
      fail_event_ids  注入失败的 event_id 集合（连接类失败，留队可重跑）
      sleeper      退避等待注入（测试传空函数，默认不真睡）
      redeliver    False = 只重跑队列里未处理事件，不重复投递样例

    返回
      {"delivered", "processed", "failed", "avg_ms_per_event", "queue_depth",
       "events_per_sec", "receipts", "results", "summary_date"}
    """
    path = Path(sample_path)
    if not path.exists():
        raise errors.StoreError(errors.EMPTY_FIELD, f"规模跑批样例不存在：{path}")
    samples = SampleSource.load(str(path))
    fail_ids = set(fail_event_ids or ())
    conn = models.connect(db_path)
    models.init_schema(conn)
    # 跑批专用：每条事件要多次 commit，临时库关闭 fsync、日志放内存以测真实吞吐
    # （只影响本次跑批连接，不触碰业务库的持久化配置，也不对其他连接设独占锁）。
    if type(conn).__module__.startswith("sqlite3"):
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA journal_mode = MEMORY")
    try:
        started = time.perf_counter()
        deliveries: List[Dict[str, object]] = []
        if redeliver:
            for sample in samples:
                exam = sample.get("exam") or {}
                accession = str(exam.get("accession") or "")
                exists = models.query(conn, "SELECT 1 AS n FROM exams WHERE accession = ?", (accession,))
                if not exists:
                    queue.ingest_sample(conn, sample)
                deliveries.append(event_schema.deliver(conn, sample, source=source))
            delivered = len(deliveries)
        else:
            delivered = len(queue.pending_events(conn))

        def handler(c, event_row):
            if str(event_row["event_id"]) in fail_ids:
                raise ConnectionError("规模跑批注入失败（测试/演练）")
            return queue._handle_once(c, event_row)

        results = queue.drain(conn, handler=handler if fail_ids else None,
                              sleeper=sleeper or (lambda _seconds: None))
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        # 重复投递已处理的事件按幂等跳过，仍计入「已处理」（不重复跑、不重复写）。
        already_processed = 0
        for d in deliveries:
            if d.get("status") == "duplicate":
                row = models.query(conn, "SELECT status FROM events WHERE idempotency_key = ?",
                                   (d.get("idempotency_key"),))
                if row and row[0]["status"] == "processed":
                    already_processed += 1
        processed = already_processed + sum(1 for r in results if r["status"] == "processed")
        failed = delivered - processed
        queue_depth = len(queue.pending_events(conn))
        receipts = len(event_schema.receipt_rows(conn, source))
        summary_date = models.now_iso()[:10]

        _write_run_summary(conn, summary_date, {
            "bench_delivered": delivered, "bench_processed": processed, "bench_failed": failed,
            "queue_depth": queue_depth, "avg_ms_per_event": elapsed_ms // max(len(results), 1),
            "processing_rate_per_sec": int(processed * 1000 / elapsed_ms),
        })

        if not quiet:
            print(f"投递数: {delivered}")
            print(f"已处理数: {processed}")
            print(f"失败数: {failed}")
            print(f"每条平均耗时: {elapsed_ms / max(len(results), 1):.2f} ms")
            print(f"队列深度: {queue_depth}")
            print(f"处理速率: {processed * 1000 / elapsed_ms:.1f} 条/秒")
            print(f"入站接收记录: {receipts}（运行摘要 {summary_date}，表 run_summaries）")
        return {
            "delivered": delivered, "processed": processed, "failed": failed,
            "avg_ms_per_event": round(elapsed_ms / max(len(results), 1), 2),
            "queue_depth": queue_depth, "events_per_sec": round(processed * 1000 / elapsed_ms, 2),
            "receipts": receipts, "results": results, "summary_date": summary_date,
        }
    finally:
        conn.close()
