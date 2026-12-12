"""Task 32 · 测量值与单位合法性、单位统一只展示不改写原文。

三类非法（负数 / 单位缺失 / 单位与条目类型不符）显式报错并走拒绝路径；
落库时统一记 INVALID_MEASURE，细分码保留在内存结构；导出原文列与统一单位列并存。
编号全为 <EXAMPLE_*> 占位，库走 db fixture。
"""

from src import errors
from src.rules import measure
from src.state import models

ACCESSION = "<EXAMPLE_ACCESSION>"
RV = "<EXAMPLE_REPORT_VERSION>"


def seed_entry(db, entry_id, text, value, unit):
    models.insert_exam(db, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": text,
        "report_done_at": "<EXAMPLE_TIME>",
    })
    status, reason = models.insert_report_entry(db, {
        "entry_id": entry_id, "accession": ACCESSION, "report_version_id": RV,
        "entry_kind": "measure", "entry_text": text, "measure_value": value,
        "unit": unit, "text_offset": 0,
    })
    assert status == "inserted", (status, reason)


def test_three_illegal_samples_return_codes_and_are_rejected(db):
    """负数 / 单位缺失 / 单位与条目类型不符：细分码正确，落库统一 INVALID_MEASURE。"""
    cases = [
        ("<EXAMPLE_NEG>", -3.5, "cm", None, errors.MEASURE_NEGATIVE),
        ("<EXAMPLE_NOUNIT>", 3.5, None, None, errors.MEASURE_UNIT_MISSING),
        ("<EXAMPLE_MISMATCH>", 3.5, "kg", "脾厚 3.5 cm", errors.MEASURE_UNIT_MISMATCH),
    ]
    for entry_id, value, unit, text, expected_code in cases:
        raw = {"measure_value": value, "unit": unit, "entry_text": text}
        code = measure.validate_entry(raw)
        assert code == expected_code
        assert measure.reject_reason(code) == errors.INVALID_MEASURE
        measure.reject_measure(db, ACCESSION, raw, code)

    rejected = models.rejected_rows(db)
    assert [r["reason_code"] for r in rejected] == [errors.INVALID_MEASURE] * 3
    assert models.query(db, "SELECT * FROM report_entries") == []


def test_invalid_measure_family_and_unknown_unit():
    assert measure.validate_measure(3.5, "cm") is None
    assert measure.validate_measure("abc", "cm") == errors.INVALID_MEASURE
    assert measure.validate_measure(-1, "mm") == errors.MEASURE_NEGATIVE
    assert measure.validate_measure(3.5) == errors.MEASURE_UNIT_MISSING
    assert measure.validate_measure(3.5, "furlong") == errors.MEASURE_UNIT_UNKNOWN
    # 单位量纲与条文类型不符。
    assert measure.validate_measure(3.5, "kg", expected_kind="length") == errors.MEASURE_UNIT_MISMATCH


def test_display_unit_does_not_rewrite_raw_text(db):
    """原文单位 ml 原样落库；展示单位 mL 只在内存结构与导出列，原文未被改写。"""
    entry_id = "<EXAMPLE_ENTRY_ML>"
    raw_text = "胆囊容积 30 ml"
    seed_entry(db, entry_id, raw_text, 30.0, "ml")

    db_row = models.query(db, "SELECT unit, entry_text FROM report_entries WHERE entry_id = ?", (entry_id,))[0]
    assert db_row["unit"] == "ml"          # 原文未被统一表改写
    assert db_row["entry_text"] == raw_text

    rows = measure.export_rows(db, ACCESSION)
    assert len(rows) == 1
    exported = rows[0]
    # 导出两列并存：原文列与统一单位列。
    assert "unit_raw" in exported and "unit_display" in exported
    assert exported["unit_raw"] == "ml"
    assert exported["unit_display"] == "mL"
    assert exported["entry_text"] == raw_text
    assert exported["code"] is None
    # 导出动作本身也不得回写原文。
    assert models.query(db, "SELECT unit FROM report_entries")[0]["unit"] == "ml"


def test_measure_view_keeps_both_columns_in_memory():
    view = measure.measure_view({
        "entry_id": "<EXAMPLE_ENTRY_VIEW>", "entry_text": "颈动脉内径 6 mm",
        "measure_value": 6.0, "unit": "mm",
    })
    data = view.to_dict()
    assert data["unit_raw"] == "mm" and data["unit_display"] == "mm"
    assert data["measure_value"] == 6.0 and data["code"] is None
