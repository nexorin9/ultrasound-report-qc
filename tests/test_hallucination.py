"""Task 24 映射依据与幻觉 UID 拒绝验收。

只用 conftest 的 db fixture（DB_PATH → tmp_path），不连生产库。
断言：越界 UID → HALLUCINATED_UID 且不写库/不推进状态；evidence 缺失 → 未判定且导出可见。
"""

import csv

import pytest

import helpers
from src import errors
from src.engine import mapping
from src.state import models

FOREIGN_UID = "<EXAMPLE_UID_FROM_OTHER_PACKAGE>"
OWN_UID = "<EXAMPLE_INSTANCE_1>"


@pytest.fixture()
def ctx(db):
    return helpers.seed_minimal(db)


def _payload(entry, uid, evidence, source="model"):
    return {"entry_id": entry["entry_id"], "mapped_instance_uid": uid,
            "decision_source": source, "confidence": 0.9, "evidence": evidence,
            "text_offset": entry["text_offset"]}


def _decider(uid, evidence):
    def decide(_conn, entry, _instances):
        return _payload(entry, uid, evidence)
    return decide


def _counts(db):
    counts = models.entity_counts(db)
    return counts["tool_calls"], counts["confirmations"]


def test_uid_outside_accession_package_is_hallucinated_and_writes_nothing(db, ctx):
    """越界 UID：按 accession 的图像包集合校验，返回 HALLUCINATED_UID，不写库、状态未推进。"""
    models.insert_exam(db, {"accession": "<EXAMPLE_OTHER_ACCESSION>", "exam_type": "超声",
                            "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_image_package(db, {"study_uid": "<EXAMPLE_OTHER_STUDY>",
                                     "accession": "<EXAMPLE_OTHER_ACCESSION>", "instance_count": 1})
    models.insert_image_instance(db, {"instance_uid": FOREIGN_UID, "study_uid": "<EXAMPLE_OTHER_STUDY>",
                                      "series_uid": "<EXAMPLE_OTHER_SERIES>", "series_description": "肝"})
    allowed = mapping.package_instance_uids(db, ctx["accession"])
    assert OWN_UID in allowed and FOREIGN_UID not in allowed

    results = mapping.run_exam_strict(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"],
                                      _decider(FOREIGN_UID, f"原文「肝」与序列口径「肝」一致"))
    assert results and all(r.error_code == errors.HALLUCINATED_UID and r.status == "未判定" for r in results)
    assert all(not r.persisted for r in results)
    assert _counts(db) == (0, 0)
    for entry_id in ctx["entry_ids"]:
        assert helpers.entry_by_id(db, entry_id)["status"] == "待对照"


def test_missing_evidence_marked_undetermined_and_exported(db, ctx, tmp_path):
    """evidence 缺失：未判定、不写库；导出中状态列显式可见。"""
    def no_evidence(_conn, entry, _instances):
        return _payload(entry, OWN_UID, "")

    results = mapping.run_exam_strict(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"],
                                      no_evidence)
    assert all(r.status == "未判定" and r.error_code == errors.SCHEMA_INVALID for r in results)
    assert _counts(db) == (0, 0)
    assert len(mapping.undetermined_decisions(results)) == len(results)

    target = mapping.export_strict_csv(results, str(tmp_path / "decisions.csv"))
    with target.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == len(results)
    assert {r["status"] for r in rows} == {"未判定"}
    assert all(r["error_code"] == errors.SCHEMA_INVALID for r in rows)


def test_evidence_must_reference_source_or_metadata(db, ctx):
    """空话依据不算 evidence：未引用原文片段或元数据字段即拒绝。"""
    def vague(_conn, entry, _instances):
        return _payload(entry, OWN_UID, "看起来差不多")

    results = mapping.run_exam_strict(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"], vague)
    assert all(r.error_code == errors.SCHEMA_INVALID and r.status == "未判定" for r in results)
    assert _counts(db) == (0, 0)


def test_valid_mapping_with_evidence_persists_fields(db, ctx):
    """依据引用原文 + UID 在包内：落库字段齐全，只标待确认，不写确认记录。"""
    def valid(_conn, entry, _instances):
        return _payload(entry, OWN_UID, f"原文「{entry['entry_text']}」与元数据序列口径一致")

    results = mapping.run_exam_strict(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"], valid)
    assert all(r.persisted and r.status == "待确认" for r in results)
    rows = models.query(db, "SELECT * FROM tool_calls ORDER BY entry_id")
    assert len(rows) == len(ctx["entry_ids"])
    assert all(row["mapped_instance_uid"] == OWN_UID for row in rows)
    assert all(row["decision_source"] == "model" and row["confidence"] == 0.9 for row in rows)
    assert all("原文" in row["basis"] for row in rows)
    assert _counts(db)[1] == 0
    assert {helpers.entry_by_id(db, eid)["status"] for eid in ctx["entry_ids"]} == {"待确认"}


def test_replay_skips_already_decided_entries_without_duplicates(db, ctx):
    """恢复/重放：按幂等键跳过已判定条目，换判定器也不重复写。"""
    def valid(_conn, entry, _instances):
        return _payload(entry, OWN_UID, f"原文「{entry['entry_text']}」一致")

    first = mapping.run_exam_strict(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"], valid)
    after_first = _counts(db)
    second = mapping.run_exam_strict(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"],
                                     _decider(FOREIGN_UID, "伪造依据"))
    assert _counts(db) == after_first
    assert [r.mapped_instance_uid for r in second] == [r.mapped_instance_uid for r in first]
    assert all(r.persisted for r in second)
