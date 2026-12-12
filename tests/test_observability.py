"""按日轮转日志、错误码与每日摘要（Task 43）。

- 日志按 UTC 日切分、含出站结果；错误码表与代码抛出点一致；
- 运行摘要打印处理条数、缺项、写回成功/失败、未判定四类计数。
"""

from datetime import datetime, timezone

from src import errors
from src.observability import logging as obs_logging
from src.state import models


def test_error_code_table_matches_module(db):
    table = set(obs_logging.ERROR_CODES)
    for code in ("MODEL_UNREACHABLE", "WRITEBACK_FAILED", "EVENT_MISSING_FIELD", "DECODE_FAILED",
                 "INVALID_MEASURE", "REDACTION_UNAVAILABLE", "AUTH_FAILED", "TIMEOUT", "HTTP_ERROR",
                 "HALLUCINATED_UID", "ROLE_DENIED", "NO_MATCH", "AMBIGUOUS_REPORT_VERSION"):
        assert getattr(errors, code) in table


def test_build_logger_rotates_daily(db, tmp_path):
    logger = obs_logging.build_logger(tmp_path / "logs")
    handler = next(h for h in logger.handlers if hasattr(h, "when"))
    assert handler.when == "D" and handler.utc is True
    logger.info("出站请求结果：draft_ok")
    for h in logger.handlers:
        h.flush()
    files = list((tmp_path / "logs").glob("qc.log*"))
    assert files and "出站请求结果" in files[0].read_text(encoding="utf-8")


def test_daily_summary_four_metrics(db):
    db.execute("INSERT INTO events (event_id, event_type, accession, report_version_id, study_uid, received_at, "
               "status, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               ("<EXAMPLE_E>", "new_report", "<EXAMPLE_ACCESSION>", "<EXAMPLE_RV>", "<EXAMPLE_STUDY>",
                models.now_iso(), "processed", "k|rv|ALL"))
    db.execute("INSERT INTO outbound_log (idempotency_key, accession, direction, protocol, endpoint, payload, "
               "result, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               ("k|rv|e", "<EXAMPLE_ACCESSION>", "writeback", "hl7v2", "http://ris.example/draft", "{}",
                "success", models.now_iso()))
    db.commit()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    summary = obs_logging.summarize_conn(db, day)
    assert set(obs_logging.SUMMARY_METRICS) <= set(summary)
    assert summary["processed"] >= 1 and summary["writeback_ok"] >= 1
    rows = obs_logging.summary_rows(db, day)
    assert len(rows) >= len(obs_logging.SUMMARY_METRICS)
