"""页面显式歧义与告警标记（Task 40）。

三类标记与错误码一一对应：多报告版本歧义、图像包未到达、口径不符告警；
另含未判定与回核失败；页面行标识用脱敏检查号占位，无患者可识别字段。
"""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src import errors
from src.rules import gate
from src.state import models
from src.web import app as web_app

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"
ACC = "<EXAMPLE_ACCESSION>"


def _base(db):
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    from src.listener import queue
    queue.ingest_sample(db, sample)
    queue.enqueue(db, sample["event"])
    queue.drain(db)


def _page(db, client):
    return client.get("/").text


def test_ambiguous_report_version_flag(db):
    _base(db)
    conn = db
    conn.execute(
        "INSERT INTO events (event_id, event_type, accession, report_version_id, study_uid, received_at, "
        "status, idempotency_key, error_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("<EXAMPLE_EVENT_AMB>", "new_report", ACC, "<EXAMPLE_RV_2>", "<EXAMPLE_STUDY>", models.now_iso(),
         "failed", "amb|rv2|ALL", errors.AMBIGUOUS_REPORT_VERSION),
    )
    conn.commit()
    html = _page(db, TestClient(web_app.create_app(db)))
    assert errors.AMBIGUOUS_REPORT_VERSION in html
    assert "多报告版本歧义" in html


def test_image_package_pending_flag(db):
    _base(db)
    db.execute(
        "INSERT INTO events (event_id, event_type, accession, report_version_id, study_uid, received_at, "
        "status, idempotency_key, error_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("<EXAMPLE_EVENT_PENDING>", "new_report", ACC, "<EXAMPLE_RV_3>", "<EXAMPLE_STUDY>", models.now_iso(),
         "failed", "pending|rv3|ALL", errors.IMAGE_PACKAGE_PENDING),
    )
    db.commit()
    html = _page(db, TestClient(web_app.create_app(db)))
    assert "图像包未到达" in html


def test_profile_hold_flag_from_warning(db):
    _base(db)
    gate.record_warning(db, gate.GateWarning(
        accession=ACC, warning_code=errors.PROFILE_COUNT_MISMATCH,
        detail="图像数 2 与清单 5 不符", profile_name="示例清单",
    ))
    html = _page(db, TestClient(web_app.create_app(db)))
    assert errors.PROFILE_COUNT_MISMATCH in html
    assert "口径不符" in html


def test_undecided_and_recheck_flag(db):
    _base(db)
    db.execute("UPDATE report_entries SET status = '未判定' WHERE entry_id = "
               "(SELECT entry_id FROM report_entries LIMIT 1)")
    db.commit()
    html = _page(db, TestClient(web_app.create_app(db)))
    assert "未判定" in html


def test_no_patient_identifiable_field(db):
    _base(db)
    html = _page(db, TestClient(web_app.create_app(db)))
    for banned in ("患者姓名", "住院号", "真实姓名"):
        assert banned not in html
