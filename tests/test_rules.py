"""Task 8 · 规则守门层：数量校验、字段校验、只告警不判定、告警两处可见。

所有编号用 <EXAMPLE_*> 占位；测试库走 conftest 的 db fixture（DB_PATH → tmp_path），不连生产库。
"""

import logging

from src import errors
from src.rules import gate
from src.state import models

ACCESSION = "<EXAMPLE_ACCESSION>"
RV = "<EXAMPLE_REPORT_VERSION>"
STUDY = "<EXAMPLE_STUDY_UID>"
PROFILE = "超声腹部常规"


def seed(conn, instance_count=4, item_count=2):
    models.insert_exam(conn, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(conn, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": "肝：外形正常；脾厚 3.5 cm",
        "report_done_at": "<EXAMPLE_TIME>",
    })
    models.insert_image_package(conn, {"study_uid": STUDY, "accession": ACCESSION,
                                       "instance_count": instance_count})
    for i in range(item_count):
        models.insert_profile_item(conn, {
            "profile_name": PROFILE, "profile_item": f"<EXAMPLE_ITEM_{i}>",
            "organ": "肝", "required": 1,
        })


def test_count_mismatch_warns_without_missing_judgment(db):
    """图像包实例数与清单条目数不符 → 有告警行、无缺项判定行。"""
    seed(db, instance_count=4, item_count=2)
    result = gate.run_gate(db, ACCESSION)

    assert result["count_basis_ok"] is False
    assert [w["warning_code"] for w in result["warnings"]] == [errors.PROFILE_COUNT_MISMATCH]
    rows = gate.warning_rows(db, ACCESSION)
    assert len(rows) == 1 and rows[0]["warning_code"] == errors.PROFILE_COUNT_MISMATCH
    # 口径不符 → 缺项归因被抑制；不写确认记录、不推进任何条目状态。
    assert gate.missing_attribution_allowed(db, ACCESSION) is False
    assert models.query(db, "SELECT * FROM confirmations") == []
    statuses = [r["status"] for r in models.query(db, "SELECT status FROM report_entries")]
    assert all(s == "待对照" for s in statuses), statuses


def test_warning_visible_in_log_and_page(db, caplog):
    """同一条告警同时出现在结构化日志与页面读取的 gate_warnings。"""
    seed(db, instance_count=4, item_count=2)
    with caplog.at_level(logging.WARNING, logger="ultrasound_qc.rules"):
        gate.run_gate(db, ACCESSION)

    assert errors.PROFILE_COUNT_MISMATCH in caplog.text
    page_rows = gate.warning_rows(db, ACCESSION)  # web/app.py 读的就是这张表
    assert any(r["warning_code"] == errors.PROFILE_COUNT_MISMATCH for r in page_rows)


def test_count_basis_comes_from_config_not_hardcoded(db):
    """期望条目数随清单变化，证明代码里没有写死「标准切面共 N 个」。"""
    seed(db, instance_count=2, item_count=2)
    assert gate.run_gate(db, ACCESSION)["count_basis_ok"] is True  # 2 == 2
    # 科室往清单里加一条 → 期望数变 3，同一图像包立刻变告警。
    models.insert_profile_item(db, {"profile_name": PROFILE, "profile_item": "<EXAMPLE_ITEM_2>",
                                    "organ": "肝", "required": 1})
    result = gate.run_gate(db, ACCESSION)
    assert result["count_basis_ok"] is False
    assert "条目数 3" in result["warnings"][0]["detail"]


def test_illegal_measure_values_rejected(db):
    """负数与单位缺失被显式拒绝，不静默落库。"""
    cases = [
        ("<EXAMPLE_ENTRY_NEG>", -3.5, "cm", errors.MEASURE_NEGATIVE),
        ("<EXAMPLE_ENTRY_NOUNIT>", 3.5, None, errors.MEASURE_UNIT_MISSING),
    ]
    for entry_id, value, unit, code in cases:
        status, reason = models.insert_report_entry(db, {
            "entry_id": entry_id, "accession": ACCESSION, "report_version_id": RV,
            "entry_kind": "measure", "entry_text": "脾厚 3.5 cm",
            "measure_value": value, "unit": unit, "text_offset": 0,
        })
        assert (status, reason) == ("rejected", code)
    assert models.query(db, "SELECT * FROM report_entries") == []
    rejected = models.rejected_rows(db)
    assert [r["reason_code"] for r in rejected] == [errors.MEASURE_NEGATIVE, errors.MEASURE_UNIT_MISSING]


def test_validate_measure_pure_function():
    assert gate.validate_measure(3.5, "cm") is None
    assert gate.validate_measure(-1, "cm") == errors.MEASURE_NEGATIVE
    assert gate.validate_measure(3.5) == errors.MEASURE_UNIT_MISSING
    assert gate.validate_measure("abc", "cm") == errors.INVALID_MEASURE
