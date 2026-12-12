"""Task 6 · 单一 ModelGateway（只走 OpenAI-compatible 一种协议）。

验收点：
1. 真实出站 POST 打到本地 OpenAI-compatible 协议替身；请求体与响应解析按规范逐字段断言
   （model / messages[role,content] / choices[0].message.content），产品代码没有「只适配替身」的分支。
2. 凭据从环境变量读（MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME / MODEL_TIMEOUT）并随请求发出；
   缺凭据在发出请求之前即显式失败 AUTH_FAILED。
3. 每次调用落审计元数据：请求 id、模型名、耗时、返回是否可解析、是否走降级。
4. 失败逐类显式：不可达 / 超时 / 非 2xx / 返回不可解析 / 结构化校验失败；连接类按退避重试 3 次
   （4 秒 / 4 秒），业务性失败不重试。
5. 模型输出不推进业务状态：成功路径状态保持「待对照」；失败只把条目标成「未判定」标记并交给
   确定性规则守门，不写确认记录，也不覆盖已确认 / 已回写。

替身说明：本地 HTTP 服务与注入 transport 只是测试数据层，不是最终对接方式。
真实模型端点本轮未实连 —— 条件为院内给出 MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME；
产品代码走真实 httpx 客户端，测试只是把 transport 换成注入项，产品代码本身没有替身分支。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from src import errors
from src.engine import mapping
from src.gateway import gateway
from src.state import models

# 占位标识（不是真实编号）：尖括号在 Windows 路径与 URL 里会被转义，故用无尖括号写法。
ENTRY_ID = "EXAMPLE_ENTRY_ID"
ACCESSION = "EXAMPLE_ACCESSION"
REPORT_VERSION_ID = "EXAMPLE_REPORT_VERSION_ID"
INSTANCE_UID = "EXAMPLE_INSTANCE_UID"
API_KEY = "EXAMPLE_MODEL_API_KEY"
MODEL_NAME = "EXAMPLE_MODEL_NAME"

CHAT_ROUTE = "/v1/chat/completions"


class StandInHandler(BaseHTTPRequestHandler):
    """OpenAI-compatible 协议替身：按规范收请求体、按规范回响应。"""

    routes: dict = {}
    hits: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        type(self).hits.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "content_type": self.headers.get("Content-Type"),
            "body": json.loads(raw.decode("utf-8")),
        })
        status, body = self.routes.get(self.path, (404, b'{"error": "not found"}'))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


@pytest.fixture()
def chat_server():
    StandInHandler.routes = {}
    StandInHandler.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), StandInHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join()


def base_url(srv) -> str:
    return f"http://127.0.0.1:{srv.server_port}"


def openai_reply(decision: dict, status: int = 200) -> bytes:
    """OpenAI-compatible 响应形状：choices[0].message.content 为 JSON 字符串。"""
    payload = {
        "model": MODEL_NAME,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(decision, ensure_ascii=False)}}],
    }
    return json.dumps(payload).encode("utf-8")


def seed_entry(conn, status: str = "待对照") -> str:
    models.insert_exam(conn, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<REPORTER>"})
    models.insert_report_version(conn, {"report_version_id": REPORT_VERSION_ID, "accession": ACCESSION,
                                        "report_text": "肝回声均匀，肝径 12.0 cm。",
                                        "report_done_at": "<EXAMPLE_REPORT_DONE_AT>"})
    models.insert_report_entry(conn, {"entry_id": ENTRY_ID, "accession": ACCESSION,
                                      "report_version_id": REPORT_VERSION_ID, "entry_kind": "organ",
                                      "entry_text": "肝", "text_offset": 0}, report_text_len=14)
    if status != "待对照":
        conn.execute("UPDATE report_entries SET status = ? WHERE entry_id = ?", (status, ENTRY_ID))
        conn.commit()
    return ENTRY_ID


def entry_status(conn, entry_id: str = ENTRY_ID) -> str:
    return models.query(conn, "SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,))[0]["status"]


def confirmations(conn) -> list:
    return models.query(conn, "SELECT * FROM confirmations")


def candidates() -> list:
    return [{"instance_uid": INSTANCE_UID, "series_uid": "EXAMPLE_SERIES_UID", "series_description": "肝"}]


def mapping_input() -> gateway.EntryMappingInput:
    return gateway.EntryMappingInput(entry_id=ENTRY_ID, entry_kind="organ", entry_text="肝",
                                     accession=ACCESSION, report_version_id=REPORT_VERSION_ID,
                                     candidates=candidates())


def env_for(monkeypatch, srv=None, timeout=None):
    monkeypatch.setenv("MODEL_BASE_URL", base_url(srv) if srv else "http://127.0.0.1:1")
    monkeypatch.setenv("MODEL_API_KEY", API_KEY)
    monkeypatch.setenv("MODEL_NAME", MODEL_NAME)
    if timeout:
        monkeypatch.setenv("MODEL_TIMEOUT", str(timeout))
    else:
        monkeypatch.delenv("MODEL_TIMEOUT", raising=False)


def raising_transport(exc: BaseException) -> httpx.BaseTransport:
    """测试注入项：只用于验证失败分类与退避口径，产品代码没有替身分支。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.MockTransport(handler)


def test_request_body_and_response_follow_openai_compatible_spec(chat_server, monkeypatch, db):
    """真实出站调用：请求体与响应解析符合 OpenAI-compatible 规范（凭据来自环境变量）。"""
    seed_entry(db)
    env_for(monkeypatch, chat_server)
    StandInHandler.routes[CHAT_ROUTE] = (200, openai_reply({
        "entry_id": ENTRY_ID, "mapped_instance_uid": INSTANCE_UID, "confidence": 0.85,
        "basis": "条目器官与序列描述同名",
    }))
    with gateway.ModelGateway(gateway.resolve_config(), db) as gw:
        outcome = gw.call(mapping_input())

    hit = StandInHandler.hits[0]
    assert hit["path"] == CHAT_ROUTE                      # 端点由 base_url + /v1/chat/completions 拼出
    assert hit["auth"] == f"Bearer {API_KEY}"             # 凭据随请求发出，不是硬编码
    assert hit["content_type"] == "application/json"
    body = hit["body"]
    assert body["model"] == MODEL_NAME
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert INSTANCE_UID in body["messages"][1]["content"]  # 候选编号进入结构化输入
    assert body["temperature"] == 0.0
    assert body["response_format"] == {"type": "json_object"}

    assert outcome.parseable is True and outcome.degraded is False
    assert outcome.decision.mapped_instance_uid == INSTANCE_UID
    assert outcome.decision.confidence == 0.85
    # 模型输出不推进业务状态：状态仍「待对照」，确认记录为空
    assert entry_status(db) == "待对照"
    assert confirmations(db) == []


def test_audit_metadata_persisted_per_call(chat_server, monkeypatch, db):
    """审计表逐条可查：请求 id、模型名、耗时、是否可解析、是否降级。"""
    env_for(monkeypatch, chat_server)
    StandInHandler.routes[CHAT_ROUTE] = (200, openai_reply({
        "entry_id": ENTRY_ID, "mapped_instance_uid": INSTANCE_UID, "confidence": 0.9, "basis": "同名匹配",
    }))
    with gateway.ModelGateway(gateway.resolve_config(), db) as gw:
        outcome = gw.call(mapping_input())

    rows = gateway.audit_rows(db, ENTRY_ID)
    assert len(rows) == 1
    row = rows[0]
    assert row["request_id"] == outcome.request_id and row["request_id"]
    assert row["model_name"] == MODEL_NAME
    assert row["started_at"] and row["elapsed_ms"] >= 0
    assert row["http_status"] == 200
    assert row["parseable"] == 1 and row["degraded"] == 0
    assert row["attempt_count"] == 1
    assert row["tool_call_id"] == models.idempotency_key(ACCESSION, REPORT_VERSION_ID, ENTRY_ID)


def test_timeout_retries_three_times_and_does_not_advance_state(monkeypatch, db):
    """超时按退避重试 3 次（4 秒 / 4 秒）后显式报错；状态不被推进。"""
    seed_entry(db)
    env_for(monkeypatch, None, timeout=0.5)
    sleeps = []
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=raising_transport(httpx.ReadTimeout("read timeout")),
                              sleeper=lambda s: sleeps.append(s)) as gw:
        outcome = gw.call(mapping_input())

    assert outcome.error_code == errors.TIMEOUT and outcome.degraded is True
    assert outcome.parseable is False
    assert outcome.attempts == 3 and outcome.sleeps == [4.0, 4.0]
    # 只记审计，不写业务状态：状态保持「待对照」，无确认记录
    assert entry_status(db) == "待对照"
    assert confirmations(db) == []
    row = gateway.audit_rows(db, ENTRY_ID)[0]
    assert row["error_code"] == errors.TIMEOUT and row["attempt_count"] == 3 and row["degraded"] == 1


def test_unreachable_classified_explicitly(monkeypatch, db):
    """连不上端点归入 MODEL_UNREACHABLE（与超时分开），同样按退避重试 3 次。"""
    seed_entry(db)
    env_for(monkeypatch, None)
    sleeps = []
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=raising_transport(httpx.ConnectError("connection refused")),
                              sleeper=lambda s: sleeps.append(s)) as gw:
        outcome = gw.call(mapping_input())
    assert outcome.error_code == errors.MODEL_UNREACHABLE
    assert sleeps == [4.0, 4.0]
    assert entry_status(db) == "待对照"


def test_non_2xx_is_business_failure_and_not_retried(chat_server, monkeypatch, db):
    """非 2xx 显式报错且不重试（一次请求即失败）。"""
    seed_entry(db)
    env_for(monkeypatch, chat_server)
    StandInHandler.routes[CHAT_ROUTE] = (500, b'{"error": "upstream"}')
    with gateway.ModelGateway(gateway.resolve_config(), db, sleeper=lambda s: None) as gw:
        outcome = gw.call(mapping_input())
    assert outcome.error_code == errors.HTTP_ERROR
    assert outcome.attempts == 1 and outcome.sleeps == []
    assert gateway.audit_rows(db, ENTRY_ID)[0]["http_status"] == 500
    assert entry_status(db) == "待对照"


def test_unparseable_response_hands_entry_to_rule_gate(chat_server, monkeypatch, db):
    """返回不是 JSON：显式报错并降级 —— 条目标「未判定」，原文保留，交给确定性规则守门。"""
    seed_entry(db)
    env_for(monkeypatch, chat_server)
    # content 不是 JSON（替身只是测试数据层，不是最终对接方式）
    bad = json.dumps({"model": MODEL_NAME, "choices": [{"message": {"role": "assistant", "content": "模型说：大概是肝"}}]})
    StandInHandler.routes[CHAT_ROUTE] = (200, bad.encode("utf-8"))
    with gateway.ModelGateway(gateway.resolve_config(), db, sleeper=lambda s: None) as gw:
        outcome = gw.process_entry(models.query(db, "SELECT * FROM report_entries WHERE entry_id = ?", (ENTRY_ID,))[0],
                                   candidates(), mapping.rule_decider)

    assert outcome.error_code == errors.UNPARSEABLE_RESPONSE and outcome.degraded is True
    assert entry_status(db) == "未判定"
    runs = models.query(db, "SELECT * FROM tool_calls WHERE tool_call_id = ?",
                        (models.idempotency_key(ACCESSION, REPORT_VERSION_ID, ENTRY_ID),))
    assert len(runs) == 1
    assert runs[0]["decision_source"] == "rule" and runs[0]["name"] == "rule_gate_fallback"
    assert "模型不可达" in runs[0]["basis"]
    assert confirmations(db) == []


def test_schema_invalid_confidence_out_of_range(chat_server, monkeypatch, db):
    """结构化输出字段校验失败即显式报错（置信超出 0–1），不猜半成品、不写业务状态。"""
    seed_entry(db)
    env_for(monkeypatch, chat_server)
    StandInHandler.routes[CHAT_ROUTE] = (200, openai_reply({
        "entry_id": ENTRY_ID, "mapped_instance_uid": INSTANCE_UID, "confidence": 1.5, "basis": "越界置信",
    }))
    with gateway.ModelGateway(gateway.resolve_config(), db, sleeper=lambda s: None) as gw:
        outcome = gw.call(mapping_input())
    assert outcome.error_code == errors.SCHEMA_INVALID
    assert outcome.parseable is False
    assert entry_status(db) == "待对照" and confirmations(db) == []


def test_missing_credentials_fail_before_any_request(monkeypatch, db):
    """缺凭据在发出请求前即显式失败，不降级到匿名访问，状态保持「待对照」。"""
    seed_entry(db)
    monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_API_KEY", API_KEY)
    monkeypatch.setenv("MODEL_NAME", MODEL_NAME)
    with pytest.raises(errors.StoreError) as exc:
        gateway.resolve_config()
    assert exc.value.code == errors.AUTH_FAILED

    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    with pytest.raises(errors.StoreError) as exc:
        gateway.resolve_config()
    assert exc.value.code == errors.AUTH_FAILED

    monkeypatch.setenv("MODEL_API_KEY", API_KEY)
    monkeypatch.setenv("MODEL_TIMEOUT", "abc")
    with pytest.raises(errors.StoreError) as exc:
        gateway.resolve_config()
    assert exc.value.code == errors.INVALID_MEASURE
    assert entry_status(db) == "待对照"
    assert gateway.audit_rows(db) == []


def test_degrade_does_not_overwrite_confirmed_state_and_is_idempotent(chat_server, monkeypatch, db):
    """已确认的行不被降级覆盖；同一幂等键重复降级不重复写运行记录。"""
    seed_entry(db, status="已确认")
    env_for(monkeypatch, chat_server)
    StandInHandler.routes[CHAT_ROUTE] = (200, b'{"model": "x", "choices": [{"message": {"content": "not json"}}]}')
    entry_row = models.query(db, "SELECT * FROM report_entries WHERE entry_id = ?", (ENTRY_ID,))[0]
    with gateway.ModelGateway(gateway.resolve_config(), db, sleeper=lambda s: None) as gw:
        outcome = gw.process_entry(entry_row, candidates(), mapping.rule_decider)
        outcome2 = gw.process_entry(entry_row, candidates(), mapping.rule_decider)

    assert entry_status(db) == "已确认"          # 降级只标「未判定」，不覆盖已确认
    runs = models.query(db, "SELECT * FROM tool_calls WHERE tool_call_id = ?",
                        (models.idempotency_key(ACCESSION, REPORT_VERSION_ID, ENTRY_ID),))
    assert len(runs) == 1                        # 幂等：第二次降级不重复写
    assert outcome.rule_fallback and outcome2.rule_fallback
    assert len(gateway.audit_rows(db, ENTRY_ID)) == 2   # 审计仍逐条记录（两次调用各一条）


def test_single_protocol_only(monkeypatch):
    """本轮只允许 OpenAI-compatible 一种协议：端点由配置面拼出，换模型只换配置。"""
    monkeypatch.setenv("MODEL_BASE_URL", "https://model.example.internal")
    monkeypatch.setenv("MODEL_API_KEY", API_KEY)
    monkeypatch.setenv("MODEL_NAME", MODEL_NAME)
    monkeypatch.setenv("MODEL_TIMEOUT", "8")
    cfg = gateway.resolve_config()
    assert cfg.protocol == gateway.PROTOCOL == "openai-compatible"
    assert cfg.endpoint() == "https://model.example.internal/v1/chat/completions"
    assert cfg.timeout == 8.0
    body = gateway.ModelGateway(cfg).build_request_body(mapping_input())
    assert set(body) == {"model", "messages", "temperature", "response_format"}
