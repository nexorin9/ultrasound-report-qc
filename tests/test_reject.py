"""Task 38 · 驳回与确认撤回路径。

质控员驳回：已确认 → 待确认，原确认记录与判定依据保留，只新增 append-only 事件；
已回写 → 待确认 被拒（INVALID_STATE_TRANSITION），状态不变。
"""

import helpers
import httpx

from src import errors
from src.state import idempotency, machine, models, roles, transitions, writeback

ENV = {"RIS_WRITE_URL": "http://127.0.0.1:9/draft", "RIS_WRITE_TOKEN": "<EXAMPLE_RIS_TOKEN>"}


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
         "<EXAMPLE_INSTANCE_1>", "rule", 0.8, "判定依据原文", models.now_iso()),
    )
    db.commit()
    result = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>")
    assert result["ok"] is True
    return ctx, entry_id, result["idempotency_key"]


def status_of(db, entry_id):
    return db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]


def test_qc_reject_keeps_original_confirmation_and_basis(db):
    ctx, entry_id, key = seed_confirmed(db)
    before = idempotency.confirmation_for(db, key).copy()
    before_chain = transitions.snapshot(db, entry_id)

    result = roles.reject_entry(db, entry_id, "<EXAMPLE_QC>", role="qc", reason="抽查发现依据不足")
    assert result["ok"] is True and result["status"] == "待确认"
    assert status_of(db, entry_id) == "待确认"

    after = idempotency.confirmation_for(db, key)
    assert after == before  # 原确认记录未被删除、未被改写
    assert idempotency.confirmation_count(db) == 1
    tool_call = models.query(db, "SELECT basis FROM tool_calls WHERE entry_id = ?", (entry_id,))[0]
    assert tool_call["basis"] == "判定依据原文"  # 判定依据保留

    chain = transitions.snapshot(db, entry_id)
    assert len(chain) == len(before_chain) + 1
    assert chain[:len(before_chain)] == before_chain  # 旧事件未被覆盖
    assert chain[-1]["from_status"] == "已确认" and chain[-1]["to_status"] == "待确认"
    assert chain[-1]["actor_role"] == "qc" and "依据不足" in chain[-1]["reason"]


def test_written_back_cannot_be_rejected(db):
    ctx, entry_id, key = seed_confirmed(db)
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"result": "draft_ok"}))
    out = writeback.writeback_confirmed_entry(db, entry_id, env=ENV, transport=transport,
                                              max_attempts=1, sleeper=lambda _s: None)
    assert out["ok"] is True and status_of(db, entry_id) == "已回写"

    result = roles.reject_entry(db, entry_id, "<EXAMPLE_QC>", role="qc")
    assert result["ok"] is False and result["error_code"] == errors.INVALID_STATE_TRANSITION
    assert status_of(db, entry_id) == "已回写"

    with_error = None
    try:
        machine.apply_transition(db, entry_id, "已回写", "待确认", actor="<EXAMPLE_QC>",
                                 actor_role=machine.ROLE_QC, idempotency_key=key)
    except errors.StoreError as exc:
        with_error = exc
    assert with_error is not None and with_error.code == errors.INVALID_STATE_TRANSITION
    assert status_of(db, entry_id) == "已回写"


def test_non_qc_reject_is_denied_without_event(db):
    ctx, entry_id, key = seed_confirmed(db)
    before_chain = transitions.snapshot(db, entry_id)
    result = roles.reject_entry(db, entry_id, "<EXAMPLE_REPORTER>", role="reporter")
    assert result["ok"] is False and result["error_code"] == errors.ROLE_DENIED
    assert status_of(db, entry_id) == "已确认"
    assert transitions.snapshot(db, entry_id) == before_chain


def test_reject_then_reconfirm_keeps_one_confirmation(db):
    ctx, entry_id, key = seed_confirmed(db)
    assert roles.reject_entry(db, entry_id, "<EXAMPLE_QC>", role="qc")["ok"] is True
    again = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_2>")
    # 幂等键仍唯一：原确认记录保留，二次确认被识别为重复（不产生第二条）
    assert again["ok"] is False and again["error_code"] in (
        errors.INVALID_STATE_TRANSITION, errors.CONCURRENT_CONFLICT
    )
    assert idempotency.confirmation_count(db) == 1
