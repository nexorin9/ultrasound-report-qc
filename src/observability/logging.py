"""按日轮转日志、结构化错误码与每日运行摘要（Task 43，M7 可观测性）。

对应源侧 build_logger + TimedRotatingFileHandler(when='D', utc=True)：
- 日志按 UTC 日切分，含事件、出站请求结果与降级事件；
- 错误码表与 src/errors.py 抛出点同源（本模块只做枚举，不改码值）；
- 运行摘要落 run_summaries 表：处理条数、缺项数、写回成功/失败、未判定数。
长命令输出由 runner 写 round 根 logs/taskN-*.log，与本模块无关。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from src import errors
from src.state import models

# 错误码表：与代码抛出点一致（Task 43 proof 会核对）
ERROR_CODES = (
    errors.AMBIGUOUS_REPORT_VERSION, errors.NO_MATCH, errors.MODEL_UNREACHABLE,
    errors.WRITEBACK_FAILED, errors.EVENT_MISSING_FIELD, errors.DECODE_FAILED,
    errors.INVALID_MEASURE, errors.REDACTION_UNAVAILABLE, errors.AUTH_FAILED,
    errors.TIMEOUT, errors.HTTP_ERROR, errors.HALLUCINATED_UID, errors.ROLE_DENIED,
)

SUMMARY_METRICS = ("processed", "missing", "writeback_ok", "writeback_failed", "undecided")


def build_logger(log_dir: Optional[str | Path] = None, *, level: int = logging.INFO) -> logging.Logger:
    """按日轮转 logger（when='D', utc=True），目录来自环境变量 QC_LOG_DIR 或显式参数。"""
    directory = Path(log_dir or os.environ.get("QC_LOG_DIR") or "logs")
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("ultrasound_qc.daily")
    logger.setLevel(level)
    if not any(isinstance(h, logging.handlers.TimedRotatingFileHandler) for h in logger.handlers):
        handler = logging.handlers.TimedRotatingFileHandler(
            str(directory / "qc.log"), when="D", interval=1, utc=True, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    return logger


def record_summary(conn, summary_date: Optional[str] = None, **metrics: int) -> Dict[str, int]:
    """落运行摘要（按日 + 指标 UPSERT）：只接受 SUMMARY_METRICS 内的四类计数。"""
    day = summary_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out: Dict[str, int] = {}
    for metric in SUMMARY_METRICS:
        value = int(metrics.get(metric, 0))
        conn.execute(
            "INSERT INTO run_summaries (summary_date, metric, value, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(summary_date, metric) DO UPDATE SET value = excluded.value",
            (day, metric, value, models.now_iso()),
        )
        out[metric] = value
    conn.commit()
    return out


def summary_rows(conn, day: Optional[str] = None) -> List[Dict[str, object]]:
    if day:
        return models.query(conn, "SELECT * FROM run_summaries WHERE summary_date = ? ORDER BY metric", (day,))
    return models.query(conn, "SELECT * FROM run_summaries ORDER BY summary_date, metric")


def summarize_conn(conn, summary_date: Optional[str] = None) -> Dict[str, int]:
    """从库里现算四类计数并落库：处理 = 已处理事件，缺项 = 缺项归因行，
    写回成功/失败 = outbound_log 结果，未判定 = 条目状态「未判定」。"""
    day = summary_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    processed = int(models.query(conn, "SELECT COUNT(*) AS n FROM events WHERE status = 'processed'")[0]["n"])
    missing = int(models.query(
        conn, "SELECT COUNT(*) AS n FROM tool_calls WHERE mapped_instance_uid = ? AND basis LIKE '%缺项%'",
        (errors.NO_MATCH,),
    )[0]["n"])
    ok = int(models.query(conn, "SELECT COUNT(*) AS n FROM outbound_log WHERE result = 'success'")[0]["n"])
    failed = int(models.query(conn, "SELECT COUNT(*) AS n FROM outbound_log WHERE result = 'failed'")[0]["n"])
    undecided = int(models.query(conn, "SELECT COUNT(*) AS n FROM report_entries WHERE status = '未判定'")[0]["n"])
    return record_summary(conn, day, processed=processed, missing=missing,
                          writeback_ok=ok, writeback_failed=failed, undecided=undecided)
