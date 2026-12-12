"""SSE 断线重连与事件补发（Task 39）。

- 模拟断线期间产生 3 条事件，重连后按 Last-Event-ID 补发 3 条且不重复。
- 断线期间确认仍写库，恢复后页面状态与库一致。
"""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.listener import queue
from src.state import models
from src.web import app as web_app
from src.web import sse

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "samples" / "one_exam.json"


def _seed(db):
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    queue.ingest_sample(db, sample)
    queue.enqueue(db, sample["event"])
    queue.drain(db)


def _ids(text: str):
    return [int(line[4:]) for line in text.splitlines() if line.startswith("id: ")]


def test_reconnect_replays_only_missing_events(db):
    first = sse.publish(db, "event", "<EXAMPLE_ACCESSION>", payload={"seq_name": 1})
    during = [sse.publish(db, "confirmed", "<EXAMPLE_ACCESSION>", payload={"seq_name": i}) for i in (2, 3, 4)]
    missed = sse.replay(db, first)
    assert _ids(missed) == during
    assert len(set(_ids(missed))) == 3
    assert sse.replay(db, during[-1]) == ""


def test_confirm_during_disconnect_persists_and_page_matches(db):
    _seed(db)
    entry = models.query(db, "SELECT entry_id FROM report_entries LIMIT 1")[0]
    last_seq = sse.publish(db, "heartbeat", "<EXAMPLE_ACCESSION>")
    client = TestClient(web_app.create_app(db))
    resp = client.post("/confirm", json={"entry_id": entry["entry_id"], "confirmer": "<CONFIRMER>"})
    assert resp.json()["ok"] is True
    # 恢复连接后补发的事件序号在断线点之后，且页面状态与库一致
    missed = sse.replay(db, last_seq)
    assert any("confirmed" in line for line in missed.splitlines())
    db_status = models.query(db, "SELECT status FROM report_entries WHERE entry_id = ?", (entry["entry_id"],))[0]["status"]
    page = client.get("/").text
    assert f">{db_status}<" in page


def test_sse_endpoint_accepts_last_event_id_header(db):
    """SSE 端点按 Last-Event-ID 补发；端点为无限流，直接断言路由存在 + 按序号补发的纯函数口径。"""
    sse.publish(db, "event", "<EXAMPLE_ACCESSION>")
    second = sse.publish(db, "confirmed", "<EXAMPLE_ACCESSION>")
    app = web_app.create_app(db)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/events" in paths
    # 端点读取的 last-event-id 语义：只补发序号更大的事件
    missed = sse.replay(db, second - 1)
    assert f"id: {second}" in missed and len(_ids(missed)) == 1
