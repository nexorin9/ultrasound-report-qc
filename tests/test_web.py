"""实时三栏页面与 SSE 验收（Task 12）。

- 三栏布局 + 顶部四态计数条，状态色与视觉目标卡一致（URL 的 /static/tokens.css 可读取）。
- SSE 端点返回 event 行；确认后面板状态与库一致。
- 页面只出缩略图、行标识用脱敏占位，无患者可识别字段。
"""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src import errors
from src.engine import mapping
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
    return sample


def test_page_has_three_columns_and_count_bar(db):
    _seed(db)
    html = TestClient(web_app.create_app(db)).get("/").text
    assert 'class="cols"' in html
    for state in ("待对照", "待确认", 'data-count="已确认"', 'data-count="已回写"'):
        assert state in html
    assert "/static/tokens.css" in html
    assert "EventSource('/events')" in html


def test_tokens_css_has_spec_status_colors(db):
    client = TestClient(web_app.create_app(db))
    css = client.get("/static/tokens.css").text
    for color in ("#F4F6F8", "#FFFFFF", "#1B2733", "#8A94A0", "#E8A33D", "#2E7D5B", "#1F5FBF", "#C0392B"):
        assert color in css


def test_sse_endpoint_returns_event_lines(db):
    _seed(db)
    sse.publish(db, "event", "<EXAMPLE_ACCESSION>", payload={"status": "processed"})
    with TestClient(web_app.create_app(db)) as client:
        # TestClient 会把流式响应一次收齐；用 max_idle=1 的生成器验证行格式
        text = "".join(sse.stream(db, 0, sleep=lambda _s: None, max_idle=1))
    assert "event: refresh" in text and "id: " in text and "data: " in text


def test_confirm_updates_panel_and_db_state(db):
    _seed(db)
    client = TestClient(web_app.create_app(db))
    entry = models.query(db, "SELECT entry_id, accession FROM report_entries LIMIT 1")[0]
    api = client.get("/api/entries?accession=" + entry["accession"]).json()
    assert len(api["entries"]) == 3
    resp = client.post("/api/confirm", json={"entry_id": entry["entry_id"], "confirmer": "<CONFIRMER>"})
    assert resp.json()["ok"] is True
    after = models.query(db, "SELECT status FROM report_entries WHERE entry_id = ?", (entry["entry_id"],))[0]
    assert after["status"] == "已确认"
    html = client.get("/").text
    assert ">已确认<" in html


def test_page_has_no_patient_identifiable_fields(db):
    _seed(db)
    html = TestClient(web_app.create_app(db)).get("/").text
    for banned in ("患者姓名", "住院号", "PatientName", "身份证"):
        assert banned not in html
    assert "<EXAMPLE_ACCESSION>" in html or "&lt;EXAMPLE_ACCESSION&gt;" in html
