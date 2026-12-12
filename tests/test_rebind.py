"""Task 15：报告先到、图像包迟到的再绑定时序。

验收点：
- 未到达时页面/导出显示「图像包未到达」（IMAGE_PACKAGE_PENDING），无映射、无绑定、状态不推进；
- 图像包到达后按 accession 再绑定，只补跑未判定条目，确认记录仍为一条；
- 同一图像包重复到达幂等跳过（tool_calls / bindings / confirmations 不重复写）；
- UID 不属于同一 accession 拒绝 REBIND_MISMATCH，不静默合并。

测试库走 conftest 的 db fixture（tmp_path），编号全为 <EXAMPLE_*> 占位。
"""

import json
from pathlib import Path

from src import errors
from src.listener import rebind
from src.state import models

SAMPLE_PATH = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"


def _sample() -> dict:
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


def _count(conn, table: str) -> int:
    return models.query(conn, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


def _seed_report_only(db) -> dict:
    """只落报告侧实体，图像包刻意不落（模拟报告先完成、图像包未归档）。"""
    sample = _sample()
    models.insert_exam(db, sample["exam"])
    models.insert_report_version(db, sample["report_version"])
    for item in sample["profile_items"]:
        models.insert_profile_item(db, item)
    report_len = len(sample["report_version"]["report_text"])
    for raw in sample["entries"]:
        models.insert_report_entry(db, dict(raw), report_len)
    return sample


def _add_package(db, sample: dict) -> None:
    models.insert_image_package(db, sample["image_package"])
    for raw in sample["instances"]:
        models.insert_image_instance(db, raw)


def test_report_before_package_shows_pending_without_mapping(db):
    sample = _seed_report_only(db)
    accession = sample["exam"]["accession"]
    rv = sample["report_version"]["report_version_id"]

    notice = rebind.pending_notice(db, accession, rv)
    assert notice["display"] == rebind.PENDING_DISPLAY == "图像包未到达"
    assert notice["error_code"] == errors.IMAGE_PACKAGE_PENDING
    assert notice["mapping_count"] == 0 and notice["confirmations"] == 0
    assert _count(db, "tool_calls") == 0 and _count(db, "bindings") == 0
    assert all(e["status"] == "待对照" for e in models.query(db, "SELECT status FROM report_entries"))

    rejected = rebind.rebind(db, accession, rv, "")
    assert rejected["status"] == "rejected" and rejected["error_code"] == errors.IMAGE_PACKAGE_PENDING
    assert _count(db, "tool_calls") == 0
    assert all(e["status"] == "待对照" for e in models.query(db, "SELECT status FROM report_entries"))


def test_late_package_rebind_fills_mapping_and_keeps_one_confirmation(db):
    sample = _seed_report_only(db)
    accession = sample["exam"]["accession"]
    rv = sample["report_version"]["report_version_id"]
    study = sample["image_package"]["study_uid"]

    _add_package(db, sample)
    result = rebind.rebind(db, accession, rv, study)
    assert result["status"] == "rebound" and result["error_code"] is None
    assert result["mapping_count"] == 3 and len(result["rebound_entry_ids"]) == 3
    assert _count(db, "tool_calls") == 3 and _count(db, "bindings") == 1
    assert all(e["status"] == "待确认" for e in models.query(db, "SELECT status FROM report_entries"))
    assert _count(db, "confirmations") == 0  # 映射不推进状态、不写确认

    entry_id = sample["entries"][0]["entry_id"]
    status, _key = models.insert_confirmation(db, {
        "entry_id": entry_id, "decision_source": "rule", "confidence": 0.6,
        "confirmer": "<CONFIRMER>",
    })
    assert status == "inserted" and _count(db, "confirmations") == 1

    # 同一图像包重复到达：幂等跳过，不产生第二条映射/绑定/确认记录
    again = rebind.rebind(db, accession, rv, study)
    assert again["status"] == "duplicate" and again["error_code"] == errors.EVENT_DUPLICATE
    assert _count(db, "tool_calls") == 3 and _count(db, "bindings") == 1
    assert _count(db, "confirmations") == 1


def test_rebind_rejects_study_uid_from_other_accession(db):
    sample = _seed_report_only(db)
    accession = sample["exam"]["accession"]
    rv = sample["report_version"]["report_version_id"]

    models.insert_exam(db, {"accession": "<EXAMPLE_ACCESSION_2>", "exam_type": "超声",
                            "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_image_package(db, {"study_uid": "<EXAMPLE_STUDY_UID_2>",
                                     "accession": "<EXAMPLE_ACCESSION_2>", "instance_count": 1})
    models.insert_image_instance(db, {"instance_uid": "<EXAMPLE_INSTANCE_UID_2>",
                                      "study_uid": "<EXAMPLE_STUDY_UID_2>",
                                      "series_uid": "<EXAMPLE_SERIES_UID_2>"})

    result = rebind.rebind(db, accession, rv, "<EXAMPLE_STUDY_UID_2>")
    assert result["status"] == "rejected" and result["error_code"] == errors.REBIND_MISMATCH
    assert _count(db, "bindings") == 0 and _count(db, "tool_calls") == 0
    assert all(e["status"] == "待对照" for e in models.query(db, "SELECT status FROM report_entries"))


def test_rebind_only_fills_undetermined_entries(db):
    sample = _seed_report_only(db)
    accession = sample["exam"]["accession"]
    rv = sample["report_version"]["report_version_id"]
    study = sample["image_package"]["study_uid"]

    # 第一条条目已由报告医师确认并已有映射记录；再绑定不得覆盖它
    confirmed_id = sample["entries"][0]["entry_id"]
    key = models.idempotency_key(accession, rv, confirmed_id)
    db.execute(
        "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
        "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, accession, rv, confirmed_id, "entry_instance_mapping", "{}", "预置记录",
         "<EXAMPLE_INSTANCE_UID_1>", "rule", 0.9, "人工确认过的既有映射", models.now_iso()),
    )
    db.commit()
    db.execute("UPDATE report_entries SET status = '已确认' WHERE entry_id = ?", (confirmed_id,))
    db.commit()

    _add_package(db, sample)
    result = rebind.rebind(db, accession, rv, study)
    assert result["status"] == "rebound"
    assert result["rebound_entry_ids"] == [e["entry_id"] for e in sample["entries"][1:]]
    assert _count(db, "tool_calls") == 3
    old = models.query(db, "SELECT basis FROM tool_calls WHERE entry_id = ?", (confirmed_id,))[0]
    assert old["basis"] == "人工确认过的既有映射"
