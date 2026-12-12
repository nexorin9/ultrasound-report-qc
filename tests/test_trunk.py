"""主干验收（Task 3）：事件 → 一条检查 → 页面一行 + 一条可核对记录。

验收点（对应 task.json 步骤）：
- 跑通一条命令：`python -m ultrasound_report_qc --sample data/samples/one_exam.json`，
  终端输出条目数、映射数、NO_MATCH 行数与落库记录数。
- 条目数 = 工具调用数 = 确认记录数（三处一致）。
- 页面行状态与库中状态一致。
- 幂等重放不重复写；事件缺字段显式拒绝；非法状态转换显式报错且不推进状态。

测试用本地临时库（conftest 的 db fixture），不连真实生产库；样例投递只是测试数据层。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from src import errors
from src.engine import mapping
from src.listener import queue
from src.state import models
from src.web import app as web_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PATH = PROJECT_ROOT / "data" / "samples" / "one_exam.json"
CONFIRMER = "<CONFIRMER>"


def _sample() -> dict:
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


def _esc(text: str) -> str:
    """页面 autoescape：占位标识里的 < > 在 HTML 中是转义形式，比对时按转义后取值。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _run_trunk(conn) -> dict:
    """主干端到端一次：入库 → 事件入队 → 处理 → 逐条目映射。"""
    sample = _sample()
    queue.ingest_sample(conn, sample)
    queue.enqueue(conn, sample["event"])
    results = queue.drain(conn)
    return {"sample": sample, "results": results}


def test_command_line_trunk_prints_counts(tmp_path):
    """跑通一条命令：终端输出条目数、映射数、NO_MATCH 行数与落库记录数。"""
    env = dict(os.environ, DB_PATH=str(tmp_path / "cli_trunk.db"))
    proc = subprocess.run(
        [sys.executable, "-m", "ultrasound_report_qc", "--sample", "data/samples/one_exam.json"],
        cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True,
    )
    out = proc.stdout
    assert proc.returncode == 0, proc.stderr
    assert "条目数: 3" in out
    assert "映射数: 2" in out
    assert "NO_MATCH 行数: 1" in out
    assert "events=1" in out and "tool_calls=3" in out
    assert "confirmations=0" in out


def test_one_event_produces_one_verifiable_record(db):
    """处理一条事件即产生一条可核对记录（事件台账一行 + 逐条目映射记录）。"""
    run = _run_trunk(db)
    assert len(run["results"]) == 1
    result = run["results"][0]
    assert result["status"] == "processed" and result["error_code"] is None

    events = models.query(db, "SELECT * FROM events")
    assert len(events) == 1
    row = events[0]
    assert row["event_id"] == _sample()["event"]["event_id"]
    assert row["accession"] == _sample()["event"]["accession"]
    assert row["processed_at"]

    calls = models.query(db, "SELECT * FROM tool_calls ORDER BY entry_id")
    assert len(calls) == 3
    for call in calls:
        assert call["name"] == mapping.TOOL_NAME
        assert call["timestamp"] and call["args"] and call["content"]
        assert call["decision_source"] == "rule"
        assert call["tool_call_id"] == models.idempotency_key(
            call["accession"], call["report_version_id"], call["entry_id"]
        )
    assert sum(1 for c in calls if c["mapped_instance_uid"] == "NO_MATCH") == 1


def test_entry_count_equals_tool_calls_equals_confirmations(db):
    """三处一致：条目数 = 工具调用数 = 确认记录数。"""
    _run_trunk(db)
    entries = models.query(
        db, "SELECT entry_id, accession, report_version_id FROM report_entries ORDER BY text_offset"
    )
    calls = models.query(db, "SELECT entry_id FROM tool_calls")
    assert len(entries) == len(calls) == 3

    client = TestClient(web_app.create_app(db))
    for entry in entries:
        resp = client.post("/confirm", json={"entry_id": entry["entry_id"], "confirmer": CONFIRMER})
        assert resp.json()["ok"] is True, resp.json()

    confirmations = models.query(db, "SELECT * FROM confirmations ORDER BY entry_id")
    assert len(confirmations) == len(entries) == len(calls)
    for entry, conf in zip(entries, confirmations):
        assert conf["confirmer"] == CONFIRMER and conf["confirmed_at"]
        assert 0.0 <= conf["confidence"] <= 1.0
        assert conf["mapped_instance_uid"]
        assert conf["idempotency_key"] == models.idempotency_key(
            entry["accession"], entry["report_version_id"], entry["entry_id"]
        )


def test_page_row_status_matches_db_status(db):
    """页面行状态与库中状态一致（确认前「待确认」，确认后「已确认」）。"""
    _run_trunk(db)
    client = TestClient(web_app.create_app(db))
    html = client.get("/").text
    db_entries = models.query(db, "SELECT entry_id, status FROM report_entries ORDER BY text_offset")
    for entry in db_entries:
        assert _esc(entry["entry_id"]) in html
        assert f">{entry['status']}<" in html
    assert all(e["status"] == "待确认" for e in db_entries)

    client.post("/confirm", json={"entry_id": db_entries[0]["entry_id"], "confirmer": CONFIRMER})
    html_after = client.get("/").text
    db_after = models.query(db, "SELECT entry_id, status FROM report_entries ORDER BY text_offset")
    for entry in db_after:
        assert f">{entry['status']}<" in html_after
    assert db_after[0]["status"] == "已确认"
    api = client.get("/api/queue").json()
    assert api["counts"]["events"] == 1 and api["counts"]["tool_calls"] == 3
    assert api["rows"][0]["status"] == "processed"


def test_idempotent_replay_does_not_double_write(db):
    """同一事件重复投递：不重复处理、不重复写记录、不重复推进状态。"""
    sample = _sample()
    queue.ingest_sample(db, sample)
    first = queue.enqueue(db, sample["event"])
    assert first["status"] == "queued"
    queue.drain(db)

    again = queue.enqueue(db, sample["event"])
    assert again["status"] == "duplicate"
    assert queue.drain(db) == []
    counts = models.entity_counts(db)
    assert counts["events"] == 1 and counts["tool_calls"] == 3

    client = TestClient(web_app.create_app(db))
    entry = models.query(db, "SELECT entry_id, status FROM report_entries ORDER BY text_offset")[0]
    assert client.post("/confirm", json={"entry_id": entry["entry_id"], "confirmer": CONFIRMER}).json()["ok"] is True
    second = client.post("/confirm", json={"entry_id": entry["entry_id"], "confirmer": CONFIRMER}).json()
    assert second["ok"] is False and second["error_code"] == errors.INVALID_STATE_TRANSITION
    assert models.entity_counts(db)["confirmations"] == 1


def test_event_missing_field_is_rejected_not_guessed(db):
    """事件缺字段：显式 EVENT_MISSING_FIELD 并进脏行表，不入队、不处理。"""
    bad = dict(_sample()["event"])
    bad["event_id"] = "<EXAMPLE_EVENT_ID_2>"
    bad["study_uid"] = ""
    result = queue.enqueue(db, bad)
    assert result["status"] == "rejected" and result["error_code"] == errors.EVENT_MISSING_FIELD
    assert models.entity_counts(db)["events"] == 0
    rejected = models.rejected_rows(db)
    assert len(rejected) == 1
    assert rejected[0]["reason_code"] == errors.EVENT_MISSING_FIELD and rejected[0]["source_table"] == "events"
    assert queue.drain(db) == []


def test_illegal_state_transition_does_not_advance(db):
    """未经映射的条目（仍为「待对照」）不能确认：显式报错且状态不变。"""
    sample = _sample()
    queue.ingest_sample(db, sample)
    entry = models.query(db, "SELECT entry_id, status FROM report_entries ORDER BY text_offset")[0]
    client = TestClient(web_app.create_app(db))
    resp = client.post("/confirm", json={"entry_id": entry["entry_id"], "confirmer": CONFIRMER}).json()
    assert resp["ok"] is False and resp["error_code"] == errors.INVALID_STATE_TRANSITION
    after = models.query(db, "SELECT status FROM report_entries WHERE entry_id = ?", (entry["entry_id"],))[0]
    assert after["status"] == "待对照"
    assert models.entity_counts(db)["confirmations"] == 0
    assert client.post("/confirm", json={"entry_id": entry["entry_id"]}).json()["error_code"] == errors.EMPTY_FIELD
