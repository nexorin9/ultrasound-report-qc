"""Task 11 · HL7 v2 ORU/RAD 段编解码与真实 httpx 出站。

- PID/OBR/OBX 最小字段集编解码，字段规范逐字段断言；
- 本地 HTTP 替身看到真实出站 POST 请求体与 Bearer <RIS_WRITE_TOKEN> 凭据位
  （产品代码没有只适配替身的分支）；
- 无凭据显式 AUTH_FAILED 且状态保持「已确认」；
- 失败保留已确认状态与草稿原文，结果落 writeback_result / outbound_log。
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import helpers
import httpx
import pytest

from src import errors
from src.state import idempotency, models, roles, writeback

DRAFT_ROUTE = "/draft"
TOKEN = "<EXAMPLE_RIS_TOKEN>"


class DraftHandler(BaseHTTPRequestHandler):
    hits = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        type(self).hits.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "content_type": self.headers.get("Content-Type"),
            "body": json.loads(raw.decode("utf-8")),
        })
        body = b'{"result": "draft_ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


@pytest.fixture()
def ris_server():
    DraftHandler.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), DraftHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join()


def env_for(srv):
    return {"RIS_WRITE_URL": f"http://127.0.0.1:{srv.server_port}{DRAFT_ROUTE}",
            "RIS_WRITE_TOKEN": TOKEN}


def seed_confirmed(db):
    ctx = helpers.seed_minimal(db)
    entry_id = ctx["entry_ids"][0]
    db.execute("UPDATE report_entries SET status = '待确认' WHERE entry_id = ?", (entry_id,))
    db.execute(
        "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
        "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id),
         ctx["accession"], ctx["report_version_id"], entry_id, "m", "{}", "c",
         "<EXAMPLE_INSTANCE_1>", "rule", 0.8, "b", models.now_iso()),
    )
    db.commit()
    result = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>")
    assert result["ok"] is True
    return ctx, entry_id, result["idempotency_key"]


def status_and_text(db, entry_id):
    row = db.execute("SELECT status, entry_text FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()
    return row["status"], row["entry_text"]


def test_hl7_segment_codec_roundtrip(db):
    ctx, entry_id, key = seed_confirmed(db)
    conf = idempotency.confirmation_for(db, key)
    entry = models.query(db, "SELECT * FROM report_entries WHERE entry_id = ?", (entry_id,))[0]
    fields = writeback.draft_fields(entry, conf)
    message = writeback.encode_oru_rad(fields, message_id=key)
    segments = writeback.parse_segments(message)
    names = [parts[0] for parts in segments]
    assert names[0] == "MSH" and "PID" in names and "OBR" in names
    assert sum(1 for n in names if n == "OBX") == len(writeback.OBX_FIELD_ORDER)
    # 最小字段集逐字段回解码一致
    assert writeback.decode_oru_rad(message) == fields
    # PID 只放脱敏检查号占位，不放患者姓名
    pid = [p for p in segments if p[0] == "PID"][0]
    assert ctx["accession"] in pid[3]
    assert "患者姓名" not in message


def test_real_httpx_outbound_body_and_credentials(ris_server, db):
    ctx, entry_id, key = seed_confirmed(db)
    result = writeback.writeback_confirmed_entry(db, entry_id, env=env_for(ris_server))
    assert result["ok"] is True and result["status"] == "已回写"

    assert len(DraftHandler.hits) == 1
    hit = DraftHandler.hits[0]
    assert hit["path"] == DRAFT_ROUTE
    assert hit["auth"] == f"Bearer {TOKEN}"
    body = hit["body"]
    assert body["target"] == "draft" and body["message_id"] == key
    message = body["message"]
    decoded = writeback.decode_oru_rad(message)
    assert decoded["entry_id"] == entry_id
    assert decoded["accession"] == ctx["accession"]
    assert decoded["report_version_id"] == ctx["report_version_id"]
    assert decoded["decision_source"] == "rule"
    assert decoded["confirmer"] == "<EXAMPLE_CONFIRMER>"
    assert decoded["mapped_instance_uid"] == "<EXAMPLE_INSTANCE_1>"
    assert decoded["target"] == "draft"
    outbound = writeback.outbound_rows(db, key)
    assert len(outbound) == 1 and outbound[0]["result"] == "success"
    assert outbound[0]["direction"] == "writeback" and outbound[0]["protocol"] == "hl7v2"


def test_missing_credentials_fail_explicitly_without_advancing_state(db):
    ctx, entry_id, key = seed_confirmed(db)
    before_status, before_text = status_and_text(db, entry_id)
    result = writeback.writeback_confirmed_entry(db, entry_id, env={})
    assert result["ok"] is False and result["error_code"] == errors.AUTH_FAILED
    assert status_and_text(db, entry_id) == (before_status, before_text)
    assert status_and_text(db, entry_id)[0] == "已确认"
    assert writeback.outbound_rows(db, key) == []  # 没有发出请求，不记出站日志


def test_failure_keeps_confirmed_state_and_original_draft(db):
    ctx, entry_id, key = seed_confirmed(db)
    before_status, before_text = status_and_text(db, entry_id)

    def raise_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    sleeps = []
    result = writeback.writeback_confirmed_entry(
        db, entry_id,
        env={"RIS_WRITE_URL": "http://127.0.0.1:9/draft", "RIS_WRITE_TOKEN": TOKEN},
        transport=httpx.MockTransport(raise_error), sleeper=lambda s: sleeps.append(s),
    )
    assert result["ok"] is False and result["error_code"] == errors.WRITEBACK_RETRY_EXHAUSTED
    assert result["attempts"] == 3 and sleeps == [4.0, 4.0]
    assert status_and_text(db, entry_id) == (before_status, before_text)
    conf = idempotency.confirmation_for(db, key)
    assert conf["writeback_result"] == errors.WRITEBACK_RETRY_EXHAUSTED
    outbound = writeback.outbound_rows(db, key)
    assert len(outbound) == 1 and outbound[0]["result"] == "failed"


def test_encoding_escapes_delimiters(db):
    ctx, entry_id, key = seed_confirmed(db)
    db.execute("UPDATE report_entries SET entry_text = ? WHERE entry_id = ?",
               ("肝|回声^均匀~测试\\值", entry_id))
    db.commit()
    entry = models.query(db, "SELECT * FROM report_entries WHERE entry_id = ?", (entry_id,))[0]
    fields = writeback.draft_fields(entry, idempotency.confirmation_for(db, key))
    decoded = writeback.decode_oru_rad(writeback.encode_oru_rad(fields, message_id=key))
    assert decoded["draft_text"] == "肝|回声^均匀~测试\\值"
