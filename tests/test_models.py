"""数据层测试：五类实体逐字段落库、DB_PATH 连接工厂、混编与脏行不抛未捕获异常。

标识一律用占位符（见 data/samples/README.md），不写易被误认为真实数据的编号。
"""

from src import errors
from src.state import models

ACCESSION = "<EXAMPLE_ACCESSION>"
STUDY = "<EXAMPLE_STUDY_UID>"
SERIES = "<EXAMPLE_SERIES_UID>"
RV = "<EXAMPLE_REPORT_VERSION>"
ENTRY = "<EXAMPLE_ENTRY_ID>"
INSTANCE = "<EXAMPLE_INSTANCE_UID>"
CONFIRMER = "<CONFIRMER>"
PROFILE = "<EXAMPLE_PROFILE>"


def seed_exam(db):
    assert models.insert_exam(db, {"accession": ACCESSION, "exam_type": "腹部超声", "reporter": CONFIRMER})[0] == "inserted"


def test_five_entity_families_queryable(db):
    seed_exam(db)
    assert models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION,
        "report_text": "肝胆胰脾回声均匀，胆囊壁薄，测量值 6.2 mm。", "report_done_at": "2026-01-01T00:00:00+00:00",
    })[0] == "inserted"
    assert models.insert_image_package(db, {
        "accession": ACCESSION, "study_uid": STUDY, "instance_count": 2,
        "device_model": "<EXAMPLE_DEVICE>", "window_center": 40, "window_width": 380,
    })[0] == "inserted"
    assert models.insert_image_instance(db, {"instance_uid": INSTANCE, "study_uid": STUDY, "series_uid": SERIES})[0] == "inserted"
    assert models.insert_report_entry(db, {
        "entry_id": ENTRY, "accession": ACCESSION, "report_version_id": RV,
        "entry_kind": "measure", "entry_text": "6.2 mm", "measure_value": 6.2, "unit": "mm", "text_offset": 12,
    })[0] == "inserted"
    assert models.insert_profile_item(db, {"profile_name": PROFILE, "profile_item": "胆囊壁", "required": 1, "organ": "胆囊"})[0] == "inserted"
    assert models.insert_confirmation(db, {
        "entry_id": ENTRY, "mapped_instance_uid": INSTANCE, "decision_source": "rule",
        "confidence": 0.9, "confirmer": CONFIRMER,
    })[0] == "inserted"

    counts = models.entity_counts(db)
    for table in ("exams", "report_versions", "image_packages", "image_instances",
                  "report_entries", "profile_items", "confirmations"):
        assert counts[table] == 1, f"{table} 应可查：{counts}"

    row = models.query(db, "SELECT * FROM confirmations")[0]
    assert row["decision_source"] == "rule" and row["confidence"] == 0.9 and row["writeback_result"] is None
    entry = models.query(db, "SELECT * FROM report_entries")[0]
    assert entry["text_offset"] == 12 and entry["measure_value"] == 6.2


def test_db_path_env_resolves_to_temp_file(db, tmp_path):
    """DB_PATH 环境变量优先；默认库路径为 data/qc.db。"""
    assert models.resolve_db_path() == str(tmp_path / "qc_test.db")
    assert models.resolve_db_path("explicit.db") == "explicit.db"
    assert models.DEFAULT_DB_PATH == "data/qc.db"
    assert (tmp_path / "qc_test.db").exists()


def test_long_report_text_stored_without_truncation(db):
    seed_exam(db)
    long_text = "报告正文" + "回声均匀" * 1200  # > 4000 字符
    assert len(long_text) > 4000
    assert models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": long_text,
        "report_done_at": "2026-01-01T00:00:00+00:00",
    })[0] == "inserted"
    stored = models.query(db, "SELECT report_text FROM report_versions")[0]["report_text"]
    assert len(stored) == len(long_text) and stored == long_text


def test_pure_utf8_and_pure_gbk_decode_cleanly(db):
    text, enc, lossy = models.decode_text("肝胆胰脾回声均匀".encode("utf-8"))
    assert (text, enc, lossy) == ("肝胆胰脾回声均匀", "utf-8", False)
    text, enc, lossy = models.decode_text("肝胆胰脾回声均匀".encode("gbk"))
    assert (text, enc, lossy) == ("肝胆胰脾回声均匀", "gbk", False)


def test_mixed_encoding_is_flagged_not_guessed(db):
    """GBK / UTF-8 混编：逐段回退只能猜字，会改写原文 —— 判为不可判定，原字节进 rejected 表供人工复核。"""
    raw = "肝胆胰脾".encode("gbk") + "回声均匀".encode("utf-8")
    text, enc, lossy = models.decode_text(raw)
    assert lossy is True and enc == "mixed"

    seed_exam(db)
    status, code = models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": raw,
        "report_done_at": "2026-01-01T00:00:00+00:00",
    })
    assert status == "rejected" and code == errors.DECODE_FAILED
    assert models.entity_counts(db)["report_versions"] == 0
    rows = models.rejected_rows(db)
    assert len(rows) == 1 and rows[0]["reason_code"] == errors.DECODE_FAILED
    assert rows[0]["raw_text"] == raw.hex()  # 原始内容原样保留，未被猜测改写


def test_undecodable_bytes_rejected(db):
    seed_exam(db)
    raw = bytes([0x81])
    text, enc, lossy = models.decode_text(raw)
    assert enc == "undecodable" and lossy is True
    status, code = models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": raw,
        "report_done_at": "2026-01-01T00:00:00+00:00",
    })
    assert (status, code) == ("rejected", errors.DECODE_FAILED)
    assert models.rejected_rows(db)[0]["raw_text"] == "81"


def test_dirty_rows_go_to_rejected_table(db):
    seed_exam(db)
    models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": "肝胆胰脾回声均匀",
        "report_done_at": "2026-01-01T00:00:00+00:00",
    })
    dirty = [
        {"entry_id": "", "accession": ACCESSION, "report_version_id": RV, "entry_kind": "organ",
         "entry_text": "肝胆", "text_offset": 0},
        {"entry_id": "<EXAMPLE_ENTRY_ID>", "accession": ACCESSION, "report_version_id": RV, "entry_kind": "乱写",
         "entry_text": "肝胆", "text_offset": 0},
        {"entry_id": "<EXAMPLE_ENTRY_ID>", "accession": ACCESSION, "report_version_id": RV, "entry_kind": "measure",
         "entry_text": "6.2 mm", "measure_value": "六又二分之一", "text_offset": 0},
        {"entry_id": "<EXAMPLE_ENTRY_ID>", "accession": ACCESSION, "report_version_id": RV, "entry_kind": "organ",
         "entry_text": "  ", "text_offset": 0},
        {"entry_id": "<EXAMPLE_ENTRY_ID>", "accession": ACCESSION, "report_version_id": RV, "entry_kind": "organ",
         "entry_text": "肝胆", "text_offset": 9999},
    ]
    codes = [models.insert_report_entry(db, row, report_text_len=8)[1] for row in dirty]
    assert codes == [errors.EMPTY_FIELD, errors.INVALID_ENTRY_KIND, errors.INVALID_MEASURE,
                     errors.EMPTY_FIELD, errors.TEXT_OFFSET_OUT_OF_RANGE]
    assert models.entity_counts(db)["report_entries"] == 0
    rows = models.rejected_rows(db)
    assert len(rows) == 5 and {r["reason_code"] for r in rows} == {
        errors.EMPTY_FIELD, errors.INVALID_ENTRY_KIND, errors.INVALID_MEASURE, errors.TEXT_OFFSET_OUT_OF_RANGE
    }
    assert all(r["source_table"] == "report_entries" for r in rows)


def test_duplicate_row_rejected_and_original_unchanged(db):
    seed_exam(db)
    models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": "肝胆胰脾回声均匀",
        "report_done_at": "2026-01-01T00:00:00+00:00",
    })
    original = {"entry_id": ENTRY, "accession": ACCESSION, "report_version_id": RV, "entry_kind": "organ",
                "entry_text": "肝胆胰脾", "text_offset": 0}
    assert models.insert_report_entry(db, original, report_text_len=8)[0] == "inserted"
    status, code = models.insert_report_entry(db, dict(original, entry_text="肝胆胰脾（重写）"), report_text_len=8)
    assert (status, code) == ("rejected", errors.INTEGRITY_ERROR)
    assert models.query(db, "SELECT entry_text FROM report_entries")[0]["entry_text"] == "肝胆胰脾"


def test_confirmation_idempotency_key(db):
    seed_exam(db)
    models.insert_report_version(db, {
        "report_version_id": RV, "accession": ACCESSION, "report_text": "肝胆胰脾回声均匀",
        "report_done_at": "2026-01-01T00:00:00+00:00",
    })
    models.insert_report_entry(db, {"entry_id": ENTRY, "accession": ACCESSION, "report_version_id": RV,
                                    "entry_kind": "organ", "entry_text": "肝胆胰脾", "text_offset": 0}, report_text_len=8)
    key = models.idempotency_key(ACCESSION, RV, ENTRY)
    assert key == f"{ACCESSION}|{RV}|{ENTRY}"
    first = {"entry_id": ENTRY, "mapped_instance_uid": "NO_MATCH", "decision_source": "model",
             "confidence": 0.75, "confirmer": CONFIRMER}
    assert models.insert_confirmation(db, first)[0] == "inserted"
    status, code = models.insert_confirmation(db, dict(first, confidence=0.95))
    assert (status, code) == ("rejected", errors.INTEGRITY_ERROR)
    rows = models.query(db, "SELECT * FROM confirmations")
    assert len(rows) == 1 and rows[0]["idempotency_key"] == key and rows[0]["confidence"] == 0.75
    assert models.insert_confirmation(db, {"entry_id": "<NO_SUCH_ENTRY>", "decision_source": "rule",
                                           "confidence": 0.5, "confirmer": CONFIRMER})[1] == errors.UNKNOWN_ACCESSION
    assert models.insert_confirmation(db, {"entry_id": ENTRY, "decision_source": "猜", "confidence": 0.5,
                                           "confirmer": CONFIRMER})[1] == errors.INVALID_ENTRY_KIND
    assert models.insert_confirmation(db, {"entry_id": ENTRY, "decision_source": "rule", "confidence": 1.5,
                                           "confirmer": CONFIRMER})[1] == errors.INVALID_MEASURE
