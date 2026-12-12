"""Task 14：RIS 新报告事件正式字段规范、入站接收台账与事件源适配。

验收点：
- 五项必备字段逐项校验；缺 report_version_id → EVENT_MISSING_FIELD，原事件不丢弃（receipt + 脏行）。
- 正常样例：接收记录行数 = 投递事件数，且与处理记录一一对应。
- EVENT_SOURCE 决定订阅方式（message_queue / http_callback / sample），非法值 EVENT_SOURCE_UNKNOWN。
- 产品代码不只适配样例：消息中间件走真实出站拉取（可注入 fetcher 替身验证），HTTP 回调校验令牌。

测试库走 conftest 的 db fixture（tmp_path），编号全为 <EXAMPLE_*> 占位。
"""

import json
from pathlib import Path

import pytest

from src import errors
from src.listener import event_schema, queue, source
from src.state import models

SAMPLE_PATH = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"


def _sample() -> dict:
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


def _count(conn, table: str) -> int:
    return models.query(conn, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


def _variant(base: dict, index: int) -> dict:
    """同一份脱敏样例派生不同检查号，避免幂等键撞车（编号仍是占位符）。"""
    item = json.loads(json.dumps(base, ensure_ascii=False))
    suffix = f"_{index:03d}"
    item["event"]["event_id"] = item["event"]["event_id"] + suffix
    item["event"]["accession"] = item["event"]["accession"] + suffix
    item["event"]["report_version_id"] = item["event"]["report_version_id"] + suffix
    item["event"]["study_uid"] = item["event"]["study_uid"] + suffix
    item["exam"]["accession"] = item["exam"]["accession"] + suffix
    item["report_version"]["accession"] = item["report_version"]["accession"] + suffix
    item["report_version"]["report_version_id"] = item["report_version"]["report_version_id"] + suffix
    item["image_package"]["accession"] += suffix
    item["image_package"]["study_uid"] += suffix
    for row in item["instances"]:
        row["instance_uid"] += suffix
        row["study_uid"] += suffix
    for row in item["profile_items"]:
        row["profile_name"] += suffix
    for row in item["entries"]:
        row["entry_id"] += suffix
        row["accession"] += suffix
        row["report_version_id"] += suffix
    return item


def test_required_event_fields_and_missing_report_version(db):
    base = _sample()
    event = event_schema.flatten_event(base)
    assert set(event_schema.EVENT_FIELDS) == {
        "accession", "report_version_id", "report_done_at", "reporter", "exam_type"}
    assert event_schema.validate_event(event) is None

    bad = dict(event)
    bad.pop("report_version_id")  # 事件本体缺字段，不从 exam/report_version 回填
    result = event_schema.deliver(db, bad, source="sample")
    assert result["status"] == "rejected"
    assert result["error_code"] == errors.EVENT_MISSING_FIELD
    assert result["missing_fields"] == ["report_version_id"]

    # 原事件没有被丢弃：入站台账可查摘要，脏行表保留原文
    receipt = models.query(db, "SELECT * FROM inbound_receipts WHERE event_id = ?", (event["event_id"],))[0]
    assert receipt["error_code"] == errors.EVENT_MISSING_FIELD
    assert receipt["payload_digest"] and receipt["payload_summary"]
    assert json.loads(receipt["payload_summary"])["report_version_id"] is None
    rejected = models.query(db, "SELECT * FROM rejected_rows WHERE reason_code = ?",
                            (errors.EVENT_MISSING_FIELD,))
    assert len(rejected) == 1 and event["event_id"] in rejected[0]["raw_text"]
    assert _count(db, "events") == 0  # 缺字段不入队、不产生处理记录


def test_receipts_match_processing_one_to_one(db):
    base = _sample()
    for n in (1, 2, 3):
        sample = _variant(base, n)
        queue.ingest_sample(db, sample)
        assert event_schema.deliver(db, sample, source="sample")["status"] == "queued"

    receipts = event_schema.receipt_rows(db, "sample")
    events = models.query(db, "SELECT * FROM events ORDER BY event_id")
    assert len(receipts) == len(events) == 3  # 接收记录行数 = 投递事件数

    processed = queue.drain(db)
    assert len(processed) == 3 and all(r["status"] == "processed" for r in processed)
    assert {r["event_id"] for r in receipts} == {r["event_id"] for r in events}
    assert all(r["payload_digest"] and r["received_at"] for r in receipts)
    assert _count(db, "tool_calls") == 9  # 3 条检查 × 3 条条目，一一对账


def test_event_source_selection_and_unknown_value():
    assert source.resolve_source_name({"EVENT_SOURCE": "message_queue"}) == "message_queue"
    assert source.resolve_source_name({"EVENT_SOURCE": "http_callback"}) == "http_callback"
    assert source.resolve_source_name({"EVENT_SOURCE": "sample"}) == "sample"
    assert source.resolve_source_name({}) == "sample"  # 本轮默认样例投递

    with pytest.raises(errors.StoreError) as exc:
        source.resolve_source_name({"EVENT_SOURCE": "carrier_pigeon"})
    assert exc.value.code == errors.EVENT_SOURCE_UNKNOWN
    assert len(source.EVENT_SOURCES) >= 3  # 产品代码不只适配样例
    assert isinstance(source.make_source("message_queue"), source.MessageQueueSource)
    assert isinstance(source.make_source("http_callback"), source.HttpCallbackSource)
    assert isinstance(source.make_source("sample"), source.SampleSource)


def test_message_queue_adapter_uses_real_fetch_not_sample(db):
    base = _sample()
    queue.ingest_sample(db, base)
    seen = {}

    def fetcher(url, topic, token, timeout):
        seen.update(url=url, topic=topic, token=token, timeout=timeout)
        return [event_schema.flatten_event(base)]

    adapter = source.MessageQueueSource(environ={
        "RIS_MQ_URL": "<EXAMPLE_MQ_ENDPOINT>", "RIS_MQ_TOPIC": "<EXAMPLE_TOPIC>",
        "RIS_WRITE_TOKEN": "<EXAMPLE_RIS_TOKEN>",
    })
    results = adapter.pull(db, fetcher=fetcher)
    assert results[0]["status"] == "queued"
    assert seen["url"] == "<EXAMPLE_MQ_ENDPOINT>"
    assert seen["topic"] == "<EXAMPLE_TOPIC>" and seen["token"] == "<EXAMPLE_RIS_TOKEN>"
    receipt = event_schema.receipt_rows(db, "message_queue")
    assert len(receipt) == 1 and receipt[0]["event_id"] == base["event"]["event_id"]
    assert queue.drain(db)[0]["status"] == "processed"

    no_url = source.MessageQueueSource(environ={})
    with pytest.raises(errors.StoreError) as exc:
        no_url.pull(db, fetcher=fetcher)
    assert exc.value.code == errors.AUTH_FAILED


def test_http_callback_adapter_validates_token_and_delivers(db):
    base = _sample()
    queue.ingest_sample(db, base)
    adapter = source.HttpCallbackSource(environ={"RIS_CALLBACK_TOKEN": "<EXAMPLE_CALLBACK_TOKEN>"})
    event = event_schema.flatten_event(base)

    with pytest.raises(errors.StoreError) as exc:
        adapter.receive(db, event, headers={"X-Callback-Token": "<EXAMPLE_WRONG_TOKEN>"})
    assert exc.value.code == errors.AUTH_FAILED
    assert _count(db, "events") == 0

    result = adapter.receive(db, event, headers={"X-Callback-Token": "<EXAMPLE_CALLBACK_TOKEN>"})
    assert result["status"] == "queued"
    assert event_schema.receipt_rows(db, "http_callback")[0]["event_id"] == event["event_id"]
    assert source.deliver_event(db, event, source="message_queue", environ={})["status"] == "duplicate"
    assert queue.drain(db)[0]["status"] == "processed"
