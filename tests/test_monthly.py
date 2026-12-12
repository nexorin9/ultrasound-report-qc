"""月度台账与确认记录一致性（Task 42）。

- 月度行数与确认记录数一致；构造不一致时显式报错（CONSISTENCY_DIFF）。
- reports/<month>-ledger.csv 生成，按岗位与缺项归因分组。
"""

import json
from pathlib import Path

import pytest

from src import errors
from src.listener import queue
from src.report import monthly
from src.state import models

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"
ACC = "<EXAMPLE_ACCESSION>"
MONTH = "2026-11"


def _seed(db):
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    queue.ingest_sample(db, sample)
    queue.enqueue(db, sample["event"])
    queue.drain(db)
    calls = models.query(db, "SELECT * FROM tool_calls")
    for call in calls:
        models.insert_confirmation(db, {
            "entry_id": call["entry_id"], "accession": ACC,
            "mapped_instance_uid": call["mapped_instance_uid"], "decision_source": call["decision_source"],
            "confidence": call["confidence"], "confirmer": "<CONFIRMER>",
            "confirmed_at": f"{MONTH}-15T10:12:03Z", "writeback_result": "draft_ok",
        })


def test_ledger_count_matches_confirmations(db):
    _seed(db)
    result = monthly.reconcile(db, MONTH)
    assert result["diff"] == 0 and result["actual"] == 3


def test_ledger_export_written(db, tmp_path):
    _seed(db)
    target = monthly.export_csv(db, MONTH, tmp_path / f"{MONTH}-ledger.csv")
    lines = target.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0].startswith("month,confirmer,attribution")
    assert len(lines) >= 2


def test_inconsistency_raises_explicit_error(db, monkeypatch):
    """台账行数与确认记录不一致时显式报错（CONSISTENCY_DIFF），不静默出报表。"""
    _seed(db)
    assert sum(int(r["confirmations"]) for r in monthly.ledger_rows(db, MONTH)) == 3
    # 注入差异：台账汇总漏掉一行（如分页丢行），交叉校验必须检出
    truth = monthly.ledger_rows
    def fewer_rows(conn, month, accession=None):
        rows = truth(conn, month, accession)
        rows[0] = dict(rows[0], confirmations=int(rows[0]["confirmations"]) - 1)
        return rows
    monkeypatch.setattr(monthly, "ledger_rows", fewer_rows)
    with pytest.raises(Exception) as exc:
        monthly.reconcile(db, MONTH)
    assert errors.CONSISTENCY_DIFF in str(exc.value)
