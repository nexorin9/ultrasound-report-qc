"""Task 28 调用审计元数据与按检查号导出验收。

只用 conftest 的 db fixture（DB_PATH → tmp_path）；ModelGateway 用注入 transport（测试数据层），
产品代码走真实 httpx 客户端，没有替身分支。
"""

import csv
import json

import httpx
import pytest

import helpers
from src import errors
from src.engine import mapping
from src.gateway import audit, gateway
from src.state import models


@pytest.fixture()
def ctx(db):
    return helpers.seed_minimal(db)


def _env(monkeypatch):
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("MODEL_API_KEY", "<EXAMPLE_MODEL_API_KEY>")
    monkeypatch.setenv("MODEL_NAME", "<EXAMPLE_MODEL_NAME>")
    monkeypatch.delenv("MODEL_TIMEOUT", raising=False)


def _ok_transport(uid):
    def handler(_request):
        decision = {"entry_id": "<EXAMPLE_REPLY_ENTRY>", "mapped_instance_uid": uid,
                    "confidence": 0.9, "basis": "原文与元数据序列口径一致"}
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": json.dumps(decision, ensure_ascii=False)}}]})
    return httpx.MockTransport(handler)


def _unreachable_transport():
    def handler(_request):
        raise httpx.ConnectError("connection refused")
    return httpx.MockTransport(handler)


def _entries(db):
    return models.query(db, "SELECT * FROM report_entries ORDER BY entry_id")


def _instances(db, ctx):
    return models.query(db, "SELECT * FROM image_instances WHERE study_uid = ?", (ctx["study_uid"],))


def test_audit_rows_equal_entry_count_after_one_exam(db, ctx, monkeypatch, tmp_path):
    """跑一条检查：调用元数据条数 = 条目数，按检查号可导出 CSV。"""
    _env(monkeypatch)
    entries, instances = _entries(db), _instances(db, ctx)
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=_ok_transport("<EXAMPLE_INSTANCE_1>")) as gw:
        for entry in entries:
            gw.process_entry(entry, instances, mapping.rule_decider)

    rows = audit.query_by_accession(db, ctx["accession"])
    assert len(rows) == len(entries)
    assert audit.summary(db, ctx["accession"])["calls"] == len(entries)
    assert audit.summary(db, ctx["accession"])["entries"] == len(entries)
    assert all(r["request_id"] and r["model_name"] and r["elapsed_ms"] >= 0 for r in rows)
    assert all(int(r["parseable"]) == 1 and int(r["degraded"]) == 0 for r in rows)
    assert {r["entry_id"] for r in rows} == {e["entry_id"] for e in entries}

    target = audit.export_csv(db, ctx["accession"], str(tmp_path / "audit.csv"))
    with target.open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == len(entries)
    assert set(csv_rows[0]) >= {"entry_id", "request_id", "model_name", "elapsed_ms",
                                "parseable", "degraded"}
    assert all(r["degraded"] == "0" for r in csv_rows)


def test_degraded_flag_visible_in_export_and_no_business_write(db, ctx, monkeypatch, tmp_path):
    """不可达样例：降级标志为真、错误码可见、无确认记录。"""
    _env(monkeypatch)
    entry, instances = _entries(db)[0], _instances(db, ctx)
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=_unreachable_transport(),
                              sleeper=lambda _s: None) as gw:
        outcome = gw.process_entry(entry, instances, mapping.rule_decider)

    assert outcome.degraded is True and outcome.error_code == errors.MODEL_UNREACHABLE
    rows = audit.query_by_accession(db, ctx["accession"], entry_ids=[entry["entry_id"]])
    assert len(rows) == 1
    assert rows[0]["error_code"] == errors.MODEL_UNREACHABLE and int(rows[0]["degraded"]) == 1
    assert int(rows[0]["parseable"]) == 0

    target = audit.export_csv(db, ctx["accession"], str(tmp_path / "degraded.csv"))
    with target.open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == 1
    assert csv_rows[0]["degraded"] == "1"
    assert csv_rows[0]["error_code"] == errors.MODEL_UNREACHABLE
    assert models.query(db, "SELECT * FROM confirmations") == []
    assert helpers.entry_by_id(db, entry["entry_id"])["status"] == "未判定"


def test_other_accession_has_no_audit_rows(db, ctx, monkeypatch):
    """审计按检查号隔离：另一个 accession 查不到本次调用的轨迹。"""
    _env(monkeypatch)
    entry, instances = _entries(db)[0], _instances(db, ctx)
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=_ok_transport("<EXAMPLE_INSTANCE_1>")) as gw:
        gw.process_entry(entry, instances, mapping.rule_decider)
    assert audit.query_by_accession(db, "<EXAMPLE_OTHER_ACCESSION>") == []
    assert audit.summary(db, ctx["accession"])["failed"] == 0
