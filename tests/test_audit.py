"""逐条确认记录与按检查号导出（Task 13）。

- 按检查号导出行数与库中确认记录一致，含 NO_MATCH 行与未判定行。
- 导出列与 spec.md「确认记录」字段逐字段对齐。
- 同一检查号确认记录 / 状态 / 幂等键三处行数可核对。
"""

import json
from pathlib import Path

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
    return sample


def test_export_rows_include_confirmed_no_match_and_undecided(db):
    _seed(db)
    entries = models.query(db, "SELECT entry_id FROM report_entries ORDER BY text_offset")
    # 确认前两条（含 NO_MATCH），留一条未判定
    calls = {c["entry_id"]: c for c in models.query(db, "SELECT * FROM tool_calls")}
    for entry in entries[:2]:
        call = calls[entry["entry_id"]]
        models.insert_confirmation(db, {
            "entry_id": entry["entry_id"], "accession": ACC,
            "mapped_instance_uid": call["mapped_instance_uid"], "decision_source": call["decision_source"],
            "confidence": call["confidence"], "confirmer": "<CONFIRMER>", "writeback_result": "draft_ok",
        })
    rows = records.export_rows(db, ACC)
    assert len(rows) == len(entries)
    mapped = {r["mapped_instance_uid"] for r in rows}
    assert "NO_MATCH" in mapped
    assert any(r["confirmer"] == "" and r["status"] in ("待确认", "未判定", "待对照") for r in rows)


def test_export_csv_columns_match_spec(db, tmp_path):
    _seed(db)
    target = records.export_csv(db, ACC, tmp_path / "confirmations.csv")
    header = target.read_text(encoding="utf-8-sig").splitlines()[0]
    for column in ("entry_id", "mapped_instance_uid", "decision_source", "confidence",
                   "confirmer", "confirmed_at", "writeback_result"):
        assert column in header


def test_three_way_consistency_counts(db):
    _seed(db)
    result = records.consistency(db, ACC)
    assert set(result) == {"confirmations", "status_advanced", "idempotency_keys"}
    assert result["confirmations"] == result["idempotency_keys"]
