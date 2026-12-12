"""CLI 运维与排障通道（Task 41）。

- status 输出计数与库一致；reprocess 不产生重复记录；export 行数与确认记录一致。
- 三个子命令共用同一状态库（DB_PATH），不是并列第二模式。
"""

import json
from pathlib import Path

from src import cli
from src.audit import records
from src.listener import queue
from src.state import models

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"
ACC = "<EXAMPLE_ACCESSION>"


def _seed(db):
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    queue.ingest_sample(db, sample)
    queue.enqueue(db, sample["event"])
    queue.drain(db)


def test_status_matches_db(db, capsys):
    _seed(db)
    assert cli.main(["status"], db) == 0
    out = capsys.readouterr().out
    assert "队列深度：0" in out
    assert "待确认: 3" in out


def test_reprocess_is_idempotent(db, capsys):
    _seed(db)
    before = models.entity_counts(db)["tool_calls"]
    assert cli.main(["reprocess"], db) == 0
    after = models.entity_counts(db)["tool_calls"]
    assert after == before  # 已有映射不重复写
    assert "补跑完成" in capsys.readouterr().out


def test_export_matches_confirmation_count(db, tmp_path, capsys):
    _seed(db)
    entry = models.query(db, "SELECT entry_id FROM report_entries LIMIT 1")[0]
    call = models.query(db, "SELECT * FROM tool_calls WHERE entry_id = ?", (entry["entry_id"],))[0]
    models.insert_confirmation(db, {
        "entry_id": entry["entry_id"], "accession": ACC,
        "mapped_instance_uid": call["mapped_instance_uid"], "decision_source": call["decision_source"],
        "confidence": call["confidence"], "confirmer": "<CONFIRMER>", "writeback_result": None,
    })
    target = tmp_path / "export.csv"
    assert cli.main(["export", "--accession", ACC, "--out", str(target)], db) == 0
    assert "导出 3 行" in capsys.readouterr().out
    assert len(records.export_rows(db, ACC)) == 3
