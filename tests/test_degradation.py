"""Task 27 模型不可达 / 超时降级验收：退避 3 次显式失败，恢复后按幂等键重跑不重复。

只用 conftest 的 db fixture（DB_PATH → tmp_path）；transport / sleeper 是测试注入项，
产品代码没有只适配替身的分支。
"""

import json

import httpx
import pytest

import helpers
from src import errors
from src.engine import mapping
from src.gateway import gateway
from src.state import models


@pytest.fixture()
def ctx(db):
    return helpers.seed_minimal(db)


def _env(monkeypatch):
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("MODEL_API_KEY", "<EXAMPLE_MODEL_API_KEY>")
    monkeypatch.setenv("MODEL_NAME", "<EXAMPLE_MODEL_NAME>")
    monkeypatch.delenv("MODEL_TIMEOUT", raising=False)


def _raising_transport(exc):
    def handler(_request):
        raise exc
    return httpx.MockTransport(handler)


def _ok_transport(uid):
    def handler(_request):
        decision = {"entry_id": "<EXAMPLE_REPLY_ENTRY>", "mapped_instance_uid": uid,
                    "confidence": 0.9, "basis": "原文与元数据序列口径一致"}
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": json.dumps(decision, ensure_ascii=False)}}]})
    return httpx.MockTransport(handler)


def _entries(db):
    return models.query(db, "SELECT * FROM report_entries ORDER BY entry_id")


def _instances(db, ctx):
    return models.query(db, "SELECT * FROM image_instances WHERE study_uid = ?", (ctx["study_uid"],))


def _status(db, entry_id):
    return helpers.entry_by_id(db, entry_id)["status"]


@pytest.mark.parametrize("exc,code", [
    (httpx.ConnectError("connection refused"), errors.MODEL_UNREACHABLE),
    (httpx.ReadTimeout("read timeout"), errors.TIMEOUT),
])
def test_backoff_three_times_then_explicit_failure_with_degradation(db, ctx, monkeypatch, exc, code):
    """不可达/超时退避 3 次后显式失败；条目标未判定、走规则守门，原文保留，不写确认。"""
    _env(monkeypatch)
    sleeps = []
    entry = _entries(db)[0]
    original_text = entry["entry_text"]
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=_raising_transport(exc), sleeper=sleeps.append) as gw:
        with pytest.raises(gateway.CallFailure) as raised:
            gw.process_entry_strict(entry, _instances(db, ctx), mapping.rule_decider)

    assert raised.value.code == code
    assert raised.value.attempts == 3 and raised.value.sleeps == [4.0, 4.0]
    assert sleeps == [4.0, 4.0]
    assert _status(db, entry["entry_id"]) == "未判定"
    assert helpers.entry_by_id(db, entry["entry_id"])["entry_text"] == original_text
    assert models.query(db, "SELECT * FROM confirmations") == []

    runs = models.query(db, "SELECT * FROM tool_calls WHERE entry_id = ?", (entry["entry_id"],))
    assert len(runs) == 1
    assert runs[0]["name"] == "rule_gate_fallback" and runs[0]["decision_source"] == "rule"
    audit = models.query(db, "SELECT * FROM model_calls WHERE entry_id = ?", (entry["entry_id"],))
    assert len(audit) == 1
    assert audit[0]["error_code"] == code and audit[0]["degraded"] == 1
    assert audit[0]["attempt_count"] == 3 and audit[0]["parseable"] == 0


def test_recovery_replay_skips_decided_and_keeps_one_record_per_entry(db, ctx, monkeypatch):
    """恢复后重跑：已判定跳过、未判定补跑，运行记录数不变，状态不重复推进。"""
    _env(monkeypatch)
    entries, instances = _entries(db), _instances(db, ctx)
    for entry in entries:
        with gateway.ModelGateway(gateway.resolve_config(), db,
                                  transport=_raising_transport(httpx.ConnectError("down")),
                                  sleeper=lambda _s: None) as gw:
            with pytest.raises(gateway.CallFailure):
                gw.process_entry_strict(entry, instances, mapping.rule_decider)
    assert models.query(db, "SELECT COUNT(*) AS n FROM tool_calls")[0]["n"] == len(entries)
    assert {_status(db, e["entry_id"]) for e in entries} == {"未判定"}

    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=_ok_transport("<EXAMPLE_INSTANCE_1>")) as recovered:
        outcomes = recovered.replay_undetermined(entries, instances, mapping.rule_decider)
    assert len(outcomes) == len(entries)
    assert all(o.decision is not None and not o.degraded for o in outcomes)

    rows = models.query(db, "SELECT * FROM tool_calls ORDER BY entry_id")
    assert len(rows) == len(entries)                      # 无重复记录
    assert all(r["name"] == "entry_instance_mapping" and r["decision_source"] == "model" for r in rows)
    assert {_status(db, e["entry_id"]) for e in entries} == {"待确认"}
    assert models.query(db, "SELECT * FROM confirmations") == []

    audit_before = models.query(db, "SELECT COUNT(*) AS n FROM model_calls")[0]["n"]
    with gateway.ModelGateway(gateway.resolve_config(), db,
                              transport=_raising_transport(httpx.ConnectError("down")),
                              sleeper=lambda _s: None) as gw:
        assert gw.replay_undetermined(entries, instances, mapping.rule_decider) == []
    assert models.query(db, "SELECT COUNT(*) AS n FROM model_calls")[0]["n"] == audit_before
    assert models.query(db, "SELECT COUNT(*) AS n FROM tool_calls")[0]["n"] == len(entries)
