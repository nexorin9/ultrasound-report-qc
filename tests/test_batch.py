"""Task 29 真实规模跑批验收：p95、失败计数、单条超时隔离与整批完成。

只用 conftest 的 db fixture（DB_PATH → tmp_path）；run_bench_cli 走内存库，不连生产库。
"""

import json
import time
from pathlib import Path

import pytest

from src import errors
from src.engine import batch, mapping
from src.state import models

BENCH_PATH = Path(__file__).resolve().parents[1] / "data" / "samples" / "bench_entries_500.json"
SUMMARY_DATE = "2026-11-26"


def _sample():
    return json.loads(BENCH_PATH.read_text(encoding="utf-8"))


def _seed(db, sample):
    accession, rv, study = sample["accession"], sample["report_version_id"], sample["study_uid"]
    models.insert_exam(db, {"accession": accession, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    text = "；".join(e["entry_text"] for e in sample["entries"])
    models.insert_report_version(db, {"report_version_id": rv, "accession": accession,
                                      "report_text": text, "report_done_at": "<EXAMPLE_TIME>"})
    models.insert_image_package(db, {"study_uid": study, "accession": accession,
                                     "instance_count": len(sample["instances"])})
    for inst in sample["instances"]:
        models.insert_image_instance(db, dict(inst, study_uid=study))
    for item in sample["profile_items"]:
        models.insert_profile_item(db, dict(item, profile_name=sample["profile_name"]))
    instances = models.query(db, "SELECT * FROM image_instances WHERE study_uid = ?", (study,))
    return instances


def test_p95_is_deterministic_nearest_rank():
    """p95 可复算：固定输入 → 固定结果；空输入为 0。"""
    assert batch.p95([]) == 0.0
    assert batch.p95(list(range(1, 101))) == 95
    assert batch.p95([5, 1, 3]) == 5
    assert batch.p95(list(range(1, 501))) == 475


def test_500_entries_batch_counts_and_summary(db):
    """约 500 条目跑完计数一致：全部已判定、失败 0，p95 与运行摘要落库。"""
    sample = _sample()
    assert len(sample["entries"]) == 500
    instances = _seed(db, sample)
    decider = lambda conn, entry: mapping.rule_decider(conn, entry, instances)

    summary = batch.run_batch(db, sample["entries"], decider, summary_date=SUMMARY_DATE)
    assert summary["total"] == 500
    assert summary["decided"] + summary["undetermined"] == 500
    assert summary["decided"] == 500 and summary["failed"] == 0 and summary["timeouts"] == 0
    assert summary["p95_ms"] > 0
    assert len(summary["outcomes"]) == 500
    assert models.query(db, "SELECT * FROM confirmations") == []
    assert models.query(db, "SELECT COUNT(*) AS n FROM tool_calls")[0]["n"] == 0

    rows = models.query(db, "SELECT metric, value FROM run_summaries WHERE summary_date = ? ORDER BY metric",
                        (SUMMARY_DATE,))
    values = {r["metric"]: r["value"] for r in rows}
    assert values["batch_total"] == 500 and values["batch_decided"] == 500
    assert values["batch_failed"] == 0 and values["batch_timeouts"] == 0
    assert values["batch_p95_ms"] == int(summary["p95_ms"])


def test_single_timeout_is_isolated_and_batch_still_completes(db):
    """注入一条超时：该条标未判定、整批其余条目仍完成。"""
    sample = _sample()
    instances = _seed(db, sample)
    entries = sample["entries"][:6]
    slow_id = entries[2]["entry_id"]

    def decider(conn, entry):
        if entry["entry_id"] == slow_id:
            time.sleep(0.3)  # 远大于注入的超时，模拟单条 >60 秒
        return mapping.rule_decider(conn, entry, instances)

    started = time.perf_counter()
    summary = batch.run_batch(db, entries, decider, timeout_seconds=0.02,
                              summary_date=SUMMARY_DATE, record_summary=False)
    assert time.perf_counter() - started < 2.0        # 没有被单条拖垮
    assert summary["total"] == 6 and summary["timeouts"] == 1
    assert summary["decided"] == 5 and summary["undetermined"] == 1
    slow = next(o for o in summary["outcomes"] if o["entry_id"] == slow_id)
    assert slow["status"] == "未判定" and slow["error_code"] == errors.TIMEOUT
    assert all(o["status"] == "已判定" for o in summary["outcomes"] if o["entry_id"] != slow_id)
    assert models.query(db, "SELECT * FROM confirmations") == []


def test_decider_exception_counted_as_failure(db):
    """单条业务异常计失败、标未判定，其余条目照常完成。"""
    sample = _sample()
    instances = _seed(db, sample)
    entries = sample["entries"][:4]
    bad_id = entries[1]["entry_id"]

    def decider(conn, entry):
        if entry["entry_id"] == bad_id:
            raise errors.StoreError(errors.SCHEMA_INVALID, "注入失败")
        return mapping.rule_decider(conn, entry, instances)

    summary = batch.run_batch(db, entries, decider, summary_date=SUMMARY_DATE, record_summary=False)
    assert summary["failed"] == 1 and summary["timeouts"] == 0
    assert summary["decided"] == 3 and summary["undetermined"] == 1
    bad = next(o for o in summary["outcomes"] if o["entry_id"] == bad_id)
    assert bad["error_code"] == errors.SCHEMA_INVALID


def test_bench_cli_prints_p95_and_failure_count(capsys):
    """`--bench` 调用签名可用：run_bench_cli(path) 打印 p95 与失败计数。"""
    code = batch.run_bench_cli(str(BENCH_PATH))
    output = capsys.readouterr().out
    assert code == 0
    assert "跑批条目数: 500" in output
    assert "p95 延迟" in output and "失败数" in output and "未判定数" in output
