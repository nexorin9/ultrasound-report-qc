"""Task 19 · 凭据与鉴权错误语义（不静默回退替身）。

验收点：
1. 401 / 403 → AUTH_FAILED；其他非 2xx → HTTP_ERROR；超时 → TIMEOUT；连接不可达 → RECONNECT_FAILED。
2. 缺 PACS_BASE_URL / PACS_CLIENT_ID 即显式失败，不降级到样例投递（本地替身零请求）。
3. 状态保持「待对照」；同一错误码在日志与 gate_warnings（页面告警同源表）两处可见。
4. 超时按退避重试 3 次后显式失败；业务性错误（401/403/5xx）不重试。

401/403/5xx/连接不可达走真实 httpx 出站到本地 HTTP 替身；超时用注入的 transport
模拟（避免真等 10 秒），产品代码没有「只适配替身」的分支。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from src import errors
from src.pacs import client as pacs
from src.state import models

STUDY_UID = "EXAMPLE_STUDY_UID"
TOKEN = "<EXAMPLE_PACS_CLIENT_ID>"
ACCESSION = "<EXAMPLE_ACCESSION>"
ENTRY_ID = "<EXAMPLE_ENTRY_ID>"


class AuthHandler(BaseHTTPRequestHandler):
    routes: dict = {}
    hits: list = []

    def do_GET(self):  # noqa: N802
        type(self).hits.append((self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
        status, ctype, body = self.routes.get(self.path, (404, "text/plain", b"not found"))
        if status == 0:
            self.close_connection = True  # 模拟连接拿不到响应
            return
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


@pytest.fixture()
def server():
    AuthHandler.routes = {}
    AuthHandler.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), AuthHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join()


def base_url(srv):
    return f"http://127.0.0.1:{srv.server_port}"


def seed_entry(db):
    models.insert_exam(db, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(db, {"report_version_id": "<EXAMPLE_REPORT_VERSION>",
                                      "accession": ACCESSION, "report_text": "肝回声均匀。",
                                      "report_done_at": "<EXAMPLE_TIME>"})
    models.insert_report_entry(db, {"entry_id": ENTRY_ID, "accession": ACCESSION,
                                    "report_version_id": "<EXAMPLE_REPORT_VERSION>",
                                    "entry_kind": "organ", "entry_text": "肝", "text_offset": 0},
                               report_text_len=6)


def entry_status(db):
    return models.query(db, "SELECT status FROM report_entries WHERE entry_id = ?", (ENTRY_ID,))[0]["status"]


def test_401_and_403_are_auth_failed_and_not_retried(server, monkeypatch, db):
    seed_entry(db)
    monkeypatch.setenv("PACS_BASE_URL", base_url(server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    path = f"/studies/{STUDY_UID}"
    AuthHandler.routes[path] = (401, "text/plain", b"unauthorized")
    with pacs.build_client(sleeper=lambda s: None) as c:
        with pytest.raises(errors.StoreError) as exc401:
            c.fetch_study(STUDY_UID)
        assert exc401.value.code == errors.AUTH_FAILED
        AuthHandler.routes[path] = (403, "text/plain", b"forbidden")
        with pytest.raises(errors.StoreError) as exc403:
            c.fetch_study(STUDY_UID)
        assert exc403.value.code == errors.AUTH_FAILED
    assert len(AuthHandler.hits) == 2  # 业务性失败不重试
    assert entry_status(db) == "待对照"


def test_other_http_error_is_classified(server, monkeypatch, db):
    seed_entry(db)
    monkeypatch.setenv("PACS_BASE_URL", base_url(server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    AuthHandler.routes[f"/studies/{STUDY_UID}"] = (500, "text/plain", b"boom")
    with pacs.build_client(sleeper=lambda s: None) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_study(STUDY_UID)
    assert exc.value.code == errors.HTTP_ERROR
    assert len(AuthHandler.hits) == 1
    assert entry_status(db) == "待对照"


def test_timeout_retries_three_times_then_explicit_error(monkeypatch, db):
    seed_entry(db)
    monkeypatch.setenv("PACS_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    calls = []

    def raising(_request):
        calls.append(1)
        raise httpx.ReadTimeout("模拟单次请求超时")

    sleeps = []
    with pacs.build_client(transport=httpx.MockTransport(raising),
                           sleeper=lambda s: sleeps.append(s)) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_study(STUDY_UID)
    assert exc.value.code == errors.TIMEOUT
    assert len(calls) == 3
    assert sleeps == [4.0, 4.0]
    assert entry_status(db) == "待对照"


def test_unreachable_is_reconnect_failed(server, monkeypatch, db):
    seed_entry(db)
    monkeypatch.setenv("PACS_BASE_URL", base_url(server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    AuthHandler.routes[f"/studies/{STUDY_UID}"] = (0, "text/plain", b"")
    sleeps = []
    with pacs.build_client(transport=httpx.HTTPTransport(),
                           sleeper=lambda s: sleeps.append(s)) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_study(STUDY_UID)
    assert exc.value.code == errors.RECONNECT_FAILED
    assert sleeps == [4.0, 4.0]
    assert entry_status(db) == "待对照"


def test_missing_credentials_do_not_use_standin(server, monkeypatch, db):
    """server fixture 重置 hits：本次不得产生任何出站请求。"""
    seed_entry(db)
    AuthHandler.routes[f"/studies/{STUDY_UID}"] = (
        200, "application/json", json.dumps([{"metadata": {}, "instances": []}]).encode())
    monkeypatch.delenv("PACS_BASE_URL", raising=False)
    monkeypatch.delenv("PACS_CLIENT_ID", raising=False)
    with pytest.raises(errors.StoreError) as exc:
        pacs.build_client()
    assert exc.value.code == errors.AUTH_FAILED
    assert AuthHandler.hits == []  # 未走替身、未发任何请求
    assert entry_status(db) == "待对照"


def test_error_code_visible_in_log_and_gate_warnings(server, monkeypatch, db, caplog):
    """同一错误码在日志与页面告警源（gate_warnings）两处出现。"""
    seed_entry(db)
    monkeypatch.setenv("PACS_BASE_URL", base_url(server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    AuthHandler.routes[f"/studies/{STUDY_UID}"] = (403, "text/plain", b"forbidden")

    def sink(code, detail, path):
        pacs.record_service_error(db, ACCESSION, code, detail, path=path)

    with pacs.build_client(sleeper=lambda s: None, error_sink=sink) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_study(STUDY_UID)
    assert exc.value.code == errors.AUTH_FAILED
    assert errors.AUTH_FAILED in caplog.text
    rows = models.query(db, "SELECT * FROM gate_warnings WHERE accession = ? AND warning_code = ?",
                        (ACCESSION, errors.AUTH_FAILED))
    assert len(rows) == 1
    assert entry_status(db) == "待对照"
