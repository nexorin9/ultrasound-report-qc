"""Task 21 真实数据形态验收：混编 / 生僻字全半角 / 超长字段 / 空值脏行。

只用 conftest 的 db fixture（DB_PATH → tmp_path），编号一律 <EXAMPLE_*>，不连生产库。
断言重点：脏行数 = rejected 行数、原文逐字未被格式统一改写、超长字段不截断。
"""

import csv

import pytest

from src import errors
from src.engine import normalize
from src.state import models

ACCESSION = "<EXAMPLE_ACCESSION>"
REPORT_VERSION_ID = "<EXAMPLE_REPORT_VERSION>"


def _seed(db, report_text):
    models.insert_exam(db, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(db, {"report_version_id": REPORT_VERSION_ID, "accession": ACCESSION,
                                      "report_text": report_text, "report_done_at": "<EXAMPLE_TIME>"})
    return report_text


def _row(entry_id, text, offset=0, kind="finding", **extra):
    row = {"entry_id": entry_id, "accession": ACCESSION, "report_version_id": REPORT_VERSION_ID,
           "entry_kind": kind, "entry_text": text, "text_offset": offset,
           "measure_value": None, "unit": None}
    row.update(extra)
    return row


def test_mixed_encoding_detect_and_explicit_decode_failure(db, tmp_path):
    """GBK/UTF-8 混编：逐段探测可读，整体不可判定显式报错，原文不猜不改。"""
    utf8_part = "肝：外形正常".encode("utf-8")
    gbk_part = "；脾厚 3.5 cm".encode("gbk")
    raw = utf8_part + gbk_part

    text, encoding, lossy = normalize.detect_encoding(raw)
    assert lossy is True and encoding == "mixed"
    assert text  # 明细保留供人工复核，不静默丢弃

    with pytest.raises(errors.StoreError) as exc:
        normalize.decode_or_raise(raw)
    assert exc.value.code == errors.DECODE_FAILED

    first, enc1, lossy1 = normalize.detect_encoding(utf8_part)
    second, enc2, lossy2 = normalize.detect_encoding(gbk_part)
    assert (first, enc1, lossy1) == ("肝：外形正常", "utf-8", False)
    assert (second, enc2, lossy2) == ("；脾厚 3.5 cm", "gbk", False)
    assert (first + second).encode("gbk", errors="replace")  # 两段仍可被逐段解释，不被整体归一

    _seed(db, first + second)
    summary = normalize.persist_shaped(db, ACCESSION, REPORT_VERSION_ID,
                                       [_row("<EXAMPLE_ENTRY_1>", raw)],
                                       report_text_len=len(first + second), report_text=first + second)
    assert summary["rejected"] == 1
    stored_rejected = normalize.rejected_rows(db)
    assert len(stored_rejected) == 1
    assert stored_rejected[0]["reason_code"] == errors.DECODE_FAILED
    # rejected 表保留原始字节（十六进制），可逐字节回核，未被格式统一改写
    assert bytes.fromhex(stored_rejected[0]["raw_text"]) == raw


def test_rare_chars_and_fullwidth_display_only_original_untouched(db):
    """生僻字 + 全半角混用：原文原样落库，全角转半角只用于展示。"""
    original = "骶前：２０１０年，左肾 ＨＪ １２.０.cm"
    _seed(db, original)
    summary = normalize.persist_shaped(db, ACCESSION, REPORT_VERSION_ID,
                                       [_row("<EXAMPLE_ENTRY_1>", original)],
                                       report_text_len=len(original), report_text=original)
    assert summary["entries"] == 1
    stored = models.query(db, "SELECT entry_text FROM report_entries")[0]["entry_text"]
    assert stored == original, "库内原文被改写"
    assert "骶前" in stored and "２０１０" in stored

    shown = normalize.for_display(original)
    assert shown != original and "2010" in shown and "HJ" in shown
    assert normalize.preserves_original(original, original) is True
    assert normalize.preserves_original(original, shown) is False
    # 展示转换不落库
    assert models.query(db, "SELECT entry_text FROM report_entries")[0]["entry_text"] == original


def test_overlong_field_not_truncated_in_db_and_csv(db, tmp_path):
    """>4000 字符字段：落库与导出均保留全文，不截断、不切片。"""
    long_text = "肝：" + "致密" * 2100  # 4202 字符
    assert len(long_text) > 4000
    _seed(db, long_text)
    summary = normalize.persist_shaped(db, ACCESSION, REPORT_VERSION_ID,
                                       [_row("<EXAMPLE_ENTRY_1>", long_text)],
                                       report_text_len=len(long_text), report_text=long_text)
    assert summary["entries"] == 1 and summary["max_entry_text_len"] == len(long_text)
    stored = models.query(db, "SELECT entry_text FROM report_entries")[0]["entry_text"]
    assert stored == long_text and len(stored) > 4000

    target = normalize.write_rejected_csv(db, str(tmp_path / "rejected.csv"))
    assert target.exists()  # 无脏行也导出表头
    # 逐字回核未因导出而截断
    assert models.query(db, "SELECT LENGTH(entry_text) AS n FROM report_entries")[0]["n"] == len(long_text)


def test_dirty_rows_count_matches_rejected_table_and_csv(db, tmp_path):
    """空值 / 非数字测量值 / text_offset 越界三类脏行：行数一致且不吞好条目。"""
    report_text = "肝：外形正常；脾厚 三点五 cm"
    _seed(db, report_text)
    good = _row("<EXAMPLE_ENTRY_1>", "肝：外形正常", offset=0)
    dirty = [
        _row("<EXAMPLE_ENTRY_2>", ""),
        _row("<EXAMPLE_ENTRY_3>", "脾厚 三点五 cm", offset=8, kind="measure",
             measure_value="三点五", unit="cm"),
        _row("<EXAMPLE_ENTRY_4>", "越界条目", offset=99999),
    ]
    summary = normalize.persist_shaped(db, ACCESSION, REPORT_VERSION_ID, [good] + dirty,
                                       report_text_len=len(report_text), report_text=report_text)
    assert summary["entries"] == 1
    assert summary["rejected"] == len(dirty)
    assert set(summary["rejected_codes"]) == {
        errors.EMPTY_FIELD, errors.INVALID_MEASURE, errors.TEXT_OFFSET_OUT_OF_RANGE}

    rows = normalize.rejected_rows(db)
    assert len(rows) == len(dirty)
    assert models.query(db, "SELECT COUNT(*) AS n FROM report_entries")[0]["n"] == 1
    assert models.query(db, "SELECT entry_text FROM report_entries")[0]["entry_text"] == good["entry_text"]

    target = normalize.write_rejected_csv(db, str(tmp_path / "rejected.csv"), accession=ACCESSION)
    with target.open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == len(dirty)
    assert {r["reason_code"] for r in csv_rows} == set(summary["rejected_codes"])

    filtered = normalize.rejected_rows(db, accession=ACCESSION, reason_codes=[errors.EMPTY_FIELD])
    assert len(filtered) == 1 and filtered[0]["reason_code"] == errors.EMPTY_FIELD
