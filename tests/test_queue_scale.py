"""Task 16：真实规模 500 条/日队列跑批、失败保留与重跑不重复。

验收点：
- 500 条跑完：投递数 = 已处理数 + 失败数；平均耗时、队列深度、处理速率写入 run_summaries；
- 注入 20 条失败后队列仍含这 20 条（可重跑），重跑不产生重复事件/映射/确认记录；
- 样例编号全为 <EXAMPLE_*> 占位，不含真实患者信息。

测试库走 conftest 的 db fixture（DB_PATH → tmp_path），不连真实生产库。
"""

import json
from pathlib import Path

from src.listener import event_schema, queue, source
from src.state import models

BENCH_PATH = Path(__file__).resolve().parent.parent / "data" / "samples" / "bench_500.json"


def _doc() -> dict:
    return json.loads(BENCH_PATH.read_text(encoding="utf-8"))


def _fail_ids(doc: dict, count: int = 20) -> list:
    return [item["event"]["event_id"] for item in doc["events"][:count]]


def _summary(db, metric: str) -> int:
    rows = models.query(db, "SELECT value FROM run_summaries WHERE metric = ?", (metric,))
    return rows[0]["value"] if rows else -1


def test_bench_samples_are_deidentified_and_counted():
    doc = _doc()
    assert doc["count"] == 500 and len(doc["events"]) == 500
    first = doc["events"][0]
    for key in ("event", "exam", "report_version", "image_package"):
        assert first[key]["accession"] == first["event"]["accession"]
    assert all(item["event"]["event_id"].startswith("<EXAMPLE_EVENT_ID_") for item in doc["events"])
    assert all(item["exam"]["reporter"] == "<EXAMPLE_REPORTER>" for item in doc["events"])
    assert "<EXAMPLE_ACCESSION_0001>" in BENCH_PATH.read_text(encoding="utf-8")


def test_bench_500_counts_consistent_and_summary_written(db, capsys):
    result = source.run_bench(str(BENCH_PATH))
    assert result["delivered"] == 500
    assert result["processed"] + result["failed"] == result["delivered"]
    assert result["processed"] == 500 and result["failed"] == 0
    assert result["receipts"] == 500 and result["queue_depth"] == 0
    assert result["avg_ms_per_event"] >= 0

    out = capsys.readouterr().out
    assert "投递数: 500" in out and "已处理数: 500" in out and "失败数: 0" in out
    assert "每条平均耗时" in out

    counts = models.entity_counts(db)
    assert counts["events"] == 500 and counts["tool_calls"] == 1000
    assert len(event_schema.receipt_rows(db, "sample")) == 500
    assert _summary(db, "bench_delivered") == 500
    assert _summary(db, "bench_processed") == 500
    assert _summary(db, "queue_depth") == 0
    assert _summary(db, "processing_rate_per_sec") >= 0


def test_twenty_injected_failures_stay_in_queue_and_rerun_is_idempotent(db, capsys):
    doc = _doc()
    fail_ids = _fail_ids(doc, 20)
    result = source.run_bench(str(BENCH_PATH), fail_event_ids=fail_ids)
    assert result["delivered"] == 500
    assert result["processed"] == 480 and result["failed"] == 20
    assert result["processed"] + result["failed"] == result["delivered"]

    pending = [r["event_id"] for r in queue.pending_events(db)]
    assert len(pending) == 20 and set(pending) == set(fail_ids)
    assert _summary(db, "bench_failed") == 20 and _summary(db, "queue_depth") == 20

    # 注入失败期间已有一份确认记录：重跑不得产生第二条
    entry = models.query(db, "SELECT entry_id FROM report_entries ORDER BY entry_id LIMIT 1")[0]
    status, _key = models.insert_confirmation(db, {
        "entry_id": entry["entry_id"], "decision_source": "rule", "confidence": 0.6,
        "confirmer": "<CONFIRMER>",
    })
    assert status == "inserted"

    rerun = source.run_bench(str(BENCH_PATH), redeliver=False)
    assert rerun["processed"] == 20 and rerun["failed"] == 0
    counts = models.entity_counts(db)
    assert counts["events"] == 500 and counts["tool_calls"] == 1000  # 重跑不重复写
    assert counts["confirmations"] == 1
    assert len(event_schema.receipt_rows(db, "sample")) == 500
    assert not queue.pending_events(db)
    assert "失败数: 0" in capsys.readouterr().out
