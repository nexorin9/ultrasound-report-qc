"""事件监听深度（Task 4）：重复到达、断线重连与多报告版本歧义下的续跑。

验收点（对应 task.json 步骤）：
- 入队幂等键 = 检查号 + 报告版本 + 条目 id：同一业务事件换 event_id 投递 3 次，
  只有第一条入队，后两条跳过并记日志；库中只有一条确认记录。
- 断线重连与退避按源侧口径（multiplier=1、min=4、max=10、stop_after_attempt(3)）：
  注入连续 3 次失败后返回显式错误码 RECONNECT_FAILED，逐次记账，条目状态不被改写。
- 断点续跑：失败事件仍留在队列（状态落库），关闭连接再重开后队列长度与关闭前一致，
  续跑只处理一次、不重复写记录。
- 业务性失败不重试（attempt_count = 1），与连接类失败区分。

测试库指向 tmp_path（conftest 的 db fixture），不连真实生产库；注入的失败处理器只是测试替身。
"""

import logging

from fastapi.testclient import TestClient

from src import errors
from src.listener import queue
from src.listener import retry
from src.state import models
from src.web import app as web_app

CONFIRMER = "<CONFIRMER>"
LOG = logging.getLogger("ultrasound_qc.listener")


def _sample() -> dict:
    import json
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _count(conn, table: str) -> int:
    return models.query(conn, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


def _deliver_three_times(conn, sample: dict) -> list:
    """同一业务事件（检查号 + 报告版本 + 条目口径）投递 3 次，event_id 每次不同。"""
    statuses = []
    for n in range(1, 4):
        event = dict(sample["event"])
        event["event_id"] = f"<EXAMPLE_EVENT_ID_{n}>"
        statuses.append(queue.enqueue(conn, event))
    return statuses


def test_backoff_matches_source_params():
    """退避时长与源侧 wait_exponential(multiplier=1, min=4, max=10) 逐字一致。"""
    assert retry.BACKOFF_MULTIPLIER == 1 and retry.BACKOFF_MIN_SECONDS == 4
    assert retry.BACKOFF_MAX_SECONDS == 10 and retry.MAX_ATTEMPTS == 3
    assert retry.wait_seconds(1) == 4.0
    assert retry.wait_seconds(2) == 4.0
    assert retry.wait_seconds(5) == 10.0  # 上限封顶


def test_same_event_delivered_three_times_keeps_one_record(db, caplog):
    """重复投递 3 次：只有第一条入队，后两次跳过并记日志；库中只有一条确认记录。"""
    caplog.set_level(logging.INFO, logger=LOG.name)
    sample = _sample()
    queue.ingest_sample(db, sample)

    results = _deliver_three_times(db, sample)
    assert [r["status"] for r in results] == ["queued", "duplicate", "duplicate"]
    assert all(r["error_code"] == errors.EVENT_DUPLICATE for r in results[1:])
    key = queue.event_idempotency_key(
        sample["event"]["accession"], sample["event"]["report_version_id"], None)
    assert results[0]["idempotency_key"] == key
    assert "重复事件跳过" in caplog.text

    # 幂等键撞车后不重复处理：事件台账一行、映射记录只跑了一遍
    processed = queue.drain(db)
    assert len(processed) == 1 and processed[0]["status"] == "processed"
    assert _count(db, "events") == 1
    assert _count(db, "tool_calls") == 3

    entry = models.query(db, "SELECT entry_id FROM report_entries ORDER BY text_offset")[0]
    raw = {"entry_id": entry["entry_id"], "decision_source": "rule", "confidence": 0.6,
          "confirmer": CONFIRMER}
    status, _key = models.insert_confirmation(db, raw)
    assert status == "inserted"
    # 同一幂等键再确认两次（重放）：撞 UNIQUE 被拒，不重复写
    for _ in range(2):
        status, code = models.insert_confirmation(db, raw)
        assert status == "rejected" and code == errors.INTEGRITY_ERROR
    assert _count(db, "confirmations") == 1
    assert models.query(db, "SELECT COUNT(*) AS n FROM confirmations")[0]["n"] == 1


def test_three_consecutive_failures_return_explicit_error_and_keep_entry_state(db, caplog):
    """注入连续 3 次断线：显式 RECONNECT_FAILED，逐次记账，条目状态与映射记录不被改写。"""
    caplog.set_level(logging.WARNING, logger=LOG.name)
    sample = _sample()
    queue.ingest_sample(db, sample)
    queue.enqueue(db, sample["event"])

    sleeps = []

    def failing_handler(conn, event_row):
        raise ConnectionError("投递通道断开（测试注入）")

    def sleeper(seconds):
        sleeps.append(seconds)

    result = queue.drain(db, handler=failing_handler, sleeper=sleeper)
    assert len(result) == 1
    row = result[0]
    assert row["error_code"] == errors.RECONNECT_FAILED
    assert row["attempts"] == retry.MAX_ATTEMPTS
    assert sleeps == [4.0, 4.0]  # 第 1、2 次失败后退避，第 3 次失败即停止
    assert "连续 3 次失败" in caplog.text

    # 失败不静默：逐次记账可核对是哪几次失败
    event = models.query(db, "SELECT * FROM events")[0]
    assert event["status"] == "queued" and event["error_code"] == errors.RECONNECT_FAILED
    assert event["attempt_count"] == 3 and event["last_attempt_at"]
    # 条目状态保持原样（未被映射推进），也没有写入任何映射记录
    entries = models.query(db, "SELECT status FROM report_entries")
    assert all(e["status"] == "待对照" for e in entries)
    assert _count(db, "tool_calls") == 0

    # 通道恢复后同一条事件可继续处理（仍留在队列）
    recovered = queue.drain(db)
    assert recovered[0]["status"] == "processed"
    assert _count(db, "tool_calls") == 3


def test_pending_events_survive_restart(db):
    """断点续跑：队列状态落库，关闭连接再重开后未处理事件仍在队列并可继续。"""
    sample = _sample()
    queue.ingest_sample(db, sample)
    queue.enqueue(db, sample["event"])

    def failing_handler(conn, event_row):
        raise ConnectionError("服务进程中断（测试注入）")

    queue.drain(db, handler=failing_handler, sleeper=lambda _s: None)
    before = len(queue.pending_events(db))
    assert before == 1

    # 模拟服务重启：关闭连接，按同一 DB_PATH 重新连接
    db.close()
    restarted = models.connect()
    try:
        after = queue.pending_events(restarted)
        assert len(after) == before
        # 重启前已退避重试 3 次并显式报错：逐次记账与错误码都留在库里
        assert after[0]["attempt_count"] == retry.MAX_ATTEMPTS
        assert after[0]["error_code"] == errors.RECONNECT_FAILED and after[0]["last_attempt_at"]

        resumed = queue.resume(restarted)
        assert resumed["resumed"] == 1
        assert resumed["results"][0]["status"] == "processed"
        # 续跑只处理一次：不重复写映射记录，条目状态只推进一遍
        assert _count(restarted, "tool_calls") == 3
        assert len(queue.pending_events(restarted)) == 0
    finally:
        restarted.close()


def test_business_failure_is_not_retried(db):
    """业务性失败（权威键不存在）不重试：attempt_count = 1，显式错误码，状态落 failed。"""
    sample = _sample()
    queue.ingest_sample(db, sample)
    event = dict(sample["event"])
    event["event_id"] = "<EXAMPLE_EVENT_ID_UNKNOWN>"
    event["accession"] = "<UNKNOWN_ACCESSION>"
    queue.enqueue(db, event)

    result = queue.drain(db)
    assert result[0]["status"] == "failed"
    assert result[0]["error_code"] == errors.UNKNOWN_ACCESSION
    assert result[0]["attempts"] == 1
    row = models.query(db, "SELECT * FROM events WHERE event_id = ?", (event["event_id"],))[0]
    assert row["status"] == "failed" and row["attempt_count"] == 1
    assert _count(db, "tool_calls") == 0


def test_multi_report_version_is_not_silently_merged(db):
    """同一检查号的多报告版本：各版本按权威键各算各的；挂错检查号的版本显式报错、不落合并记录。"""
    sample = _sample()
    queue.ingest_sample(db, sample)
    accession = sample["exam"]["accession"]

    # 同一检查号的第二份报告版本（修订版）
    models.insert_report_version(db, {
        "report_version_id": "<EXAMPLE_REPORT_VERSION_ID_2>", "accession": accession,
        "report_text": "肝外形正常（修订版）", "report_done_at": "<EXAMPLE_REPORT_DONE_AT_2>",
    })
    # 别的检查号的版本：挂到本检查号上属于跨检查号引用，一律拒绝
    models.insert_exam(db, {"accession": "<EXAMPLE_ACCESSION_2>", "exam_type": "超声",
                            "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(db, {
        "report_version_id": "<EXAMPLE_REPORT_VERSION_ID_OTHER>", "accession": "<EXAMPLE_ACCESSION_2>",
        "report_text": "另一检查的报告", "report_done_at": "<EXAMPLE_REPORT_DONE_AT_3>",
    })

    base = dict(sample["event"])
    event_v1 = dict(base, event_id="<EXAMPLE_EVENT_ID_V1>")
    event_v2 = dict(base, event_id="<EXAMPLE_EVENT_ID_V2>",
                    report_version_id="<EXAMPLE_REPORT_VERSION_ID_2>")
    event_bad = dict(base, event_id="<EXAMPLE_EVENT_ID_BAD>",
                     report_version_id="<EXAMPLE_REPORT_VERSION_ID_OTHER>")
    for ev in (event_v1, event_v2, event_bad):
        assert queue.enqueue(db, ev)["status"] == "queued"

    results = {r["event_id"]: r for r in queue.drain(db)}
    assert results["<EXAMPLE_EVENT_ID_V1>"]["status"] == "processed"
    assert results["<EXAMPLE_EVENT_ID_V2>"]["status"] == "processed"
    assert results["<EXAMPLE_EVENT_ID_BAD>"]["status"] == "failed"
    assert results["<EXAMPLE_EVENT_ID_BAD>"]["error_code"] == errors.BINDING_MISMATCH

    # 歧义与跨检查号引用都不落合并记录：只有两条按权威键的绑定
    bindings = models.query(db, "SELECT * FROM bindings ORDER BY report_version_id")
    assert len(bindings) == 2
    assert {b["report_version_id"] for b in bindings} == {
        sample["event"]["report_version_id"], "<EXAMPLE_REPORT_VERSION_ID_2>"}
    assert all(b["accession"] == accession for b in bindings)

    # 页面显式标出错误码（不是静默合并）
    client = TestClient(web_app.create_app(db))
    codes = {r["event_id"]: r["error_code"] for r in client.get("/api/queue").json()["rows"]}
    assert codes["<EXAMPLE_EVENT_ID_BAD>"] == errors.BINDING_MISMATCH
    assert errors.BINDING_MISMATCH in client.get("/").text
