"""Task 35 · RIS 厂商 REST 草稿回写路径。

- 请求体逐字段断言（accession / report_version_id / entry_id / decision_source /
  confirmer / confirmed_at），且与 HL7 路径共用单一字段来源函数；
- 真实 httpx POST 到本地协议替身，Bearer <RIS_WRITE_TOKEN> 凭据位可见；
- 无凭据显式失败且状态保持「已确认」。
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import helpers
import pytest

from src import errors
from src.state import idempotency, models, roles, writeback, writeback_rest

REST_ROUTE = "/api/drafts"
TOKEN = "<EXAMPLE_RIS_TOKEN>"


class RestHandler(BaseHTTPRequestHandler):
    hits = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        type(self).hits.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "idempotency_key": self.headers.get(writeback_rest.IDEMPOTENCY_HEADER),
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
    RestHandler.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), RestHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join()


def env_for(srv, with_token=True):
    env = {"RIS_WRITE_URL": f"http://127.0.0.1:{srv.server_port}"}
    if with_token:
        env["RIS_WRITE_TOKEN"] = TOKEN
    return env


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


def test_rest_request_body_fields_and_credentials(ris_server, db):
    ctx, entry_id, key = seed_confirmed(db)
    result = writeback_rest.write_draft_rest(db, entry_id, env=env_for(ris_server))
    assert result["ok"] is True and result["status"] == "已回写"

    assert len(RestHandler.hits) == 1
    hit = RestHandler.hits[0]
    assert hit["path"] == REST_ROUTE
    assert hit["auth"] == f"Bearer {TOKEN}"
    assert hit["idempotency_key"] == key
    body = hit["body"]
    for field in ("accession", "report_version_id", "entry_id", "decision_source",
                  "confirmer", "confirmed_at"):
        assert body[field], f"REST 请求体缺字段 {field}"
    assert body["accession"] == ctx["accession"]
    assert body["report_version_id"] == ctx["report_version_id"]
    assert body["entry_id"] == entry_id
    assert body["decision_source"] == "rule"
    assert body["confirmer"] == "<EXAMPLE_CONFIRMER>"
    assert body["confirmed_at"]
    assert body["target"] == "draft"
    outbound = writeback.outbound_rows(db, key)
    assert len(outbound) == 1 and outbound[0]["protocol"] == writeback_rest.PROTOCOL_REST


def test_rest_and_hl7_share_single_field_source(db):
    ctx, entry_id, key = seed_confirmed(db)
    conf = idempotency.confirmation_for(db, key)
    entry = models.query(db, "SELECT * FROM report_entries WHERE entry_id = ?", (entry_id,))[0]
    fields = writeback.draft_fields(entry, conf)

    rest_body = writeback_rest.build_rest_body(entry, conf)
    assert rest_body == fields
    hl7_message = writeback.encode_oru_rad(fields, message_id=key)
    assert writeback.decode_oru_rad(hl7_message) == fields
    assert set(rest_body) == set(writeback.DRAFT_FIELD_NAMES)


def test_missing_credentials_fail_without_advancing_state(ris_server, db):
    ctx, entry_id, key = seed_confirmed(db)
    before = db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]
    result = writeback_rest.write_draft_rest(db, entry_id, env=env_for(ris_server, with_token=False))
    assert result["ok"] is False and result["error_code"] == errors.AUTH_FAILED
    after = db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]
    assert before == after == "已确认"
    assert RestHandler.hits == []
