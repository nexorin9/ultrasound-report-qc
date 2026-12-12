"""Task 36 · 回写失败、重放与不静默改数据。

失败后状态保持「已确认」、草稿原文保留；重放不产生第二条确认记录且
writeback_result 更新为成功；连续失败 3 次停止自动重放并显式报 WRITEBACK_RETRY_EXHAUSTED。
"""

import helpers
import httpx

from src import errors
from src.state import idempotency, models, roles, writeback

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
         "<EXAMPLE_INSTANCE_1>", "rule", 0.8, "b", models.now_iso()),
    )
    db.commit()
    result = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>")
    assert result["ok"] is True
    return ctx, entry_id, result["idempotency_key"]


def state_of(db, entry_id):
    row = db.execute("SELECT status, entry_text FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()
    return row["status"], row["entry_text"]


def failing_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")
    return httpx.MockTransport(handler)


def success_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "draft_ok"})
    return httpx.MockTransport(handler)


def test_failure_keeps_state_and_draft_original(db):
    ctx, entry_id, key = seed_confirmed(db)
    before = state_of(db, entry_id)
    out = writeback.writeback_confirmed_entry(
        db, entry_id, env=ENV, transport=failing_transport(), max_attempts=1, sleeper=lambda _s: None,
    )
    assert out["ok"] is False and out["error_code"] == errors.WRITEBACK_FAILED
    assert state_of(db, entry_id) == before
    assert state_of(db, entry_id)[0] == "已确认"
    conf = idempotency.confirmation_for(db, key)
    assert conf["writeback_result"] == errors.WRITEBACK_FAILED
    assert len(models.query(db, "SELECT * FROM writeback_attempts WHERE idempotency_key = ?", (key,))) == 1


def test_replay_after_failure_updates_result_without_second_confirmation(db):
    ctx, entry_id, key = seed_confirmed(db)
    writeback.writeback_confirmed_entry(
        db, entry_id, env=ENV, transport=failing_transport(), max_attempts=1, sleeper=lambda _s: None,
    )
    assert idempotency.confirmation_count(db) == 1

    def writer(conn, entry_row, conf_row, *, max_attempts=1, sleeper=None):
        return writeback.writeback_confirmed_entry(
            conn, entry_row["entry_id"], env=ENV, transport=success_transport(),
            max_attempts=max_attempts, sleeper=sleeper,
        )

    replayed = idempotency.replay_pending(db, writer=writer, sleeper=lambda _s: None)
    assert replayed["replayed"] == 1 and replayed["results"][0]["ok"] is True
    assert idempotency.confirmation_count(db) == 1
    assert idempotency.confirmation_for(db, key)["writeback_result"] == writeback.SUCCESS_RESULT
    assert state_of(db, entry_id)[0] == "已回写"


def test_three_consecutive_failures_stop_auto_replay(db):
    ctx, entry_id, key = seed_confirmed(db)
    sleeps = []
    out = writeback.writeback_confirmed_entry(
        db, entry_id, env=ENV, transport=failing_transport(), max_attempts=3,
        sleeper=lambda s: sleeps.append(s),
    )
    assert out["ok"] is False and out["error_code"] == errors.WRITEBACK_RETRY_EXHAUSTED
    assert out["attempts"] == 3 and sleeps == [4.0, 4.0]
    assert idempotency.consecutive_failures(db, key) == 3
    assert state_of(db, entry_id)[0] == "已确认"

    # 再次触发自动重放：已达上限，不再调用 writer（用会失败的 spy 计数）
    calls = []

    def spy(conn, entry_row, conf_row, *, max_attempts=1, sleeper=None):
        calls.append(entry_row["entry_id"])
        return {"ok": False, "error_code": errors.WRITEBACK_FAILED}

    replayed = idempotency.replay_pending(db, writer=spy, sleeper=lambda _s: None)
    assert calls == []
    assert replayed["results"][0]["error_code"] == errors.WRITEBACK_RETRY_EXHAUSTED
    assert idempotency.confirmation_for(db, key)["writeback_result"] == errors.WRITEBACK_RETRY_EXHAUSTED
    assert len(models.query(db, "SELECT * FROM writeback_attempts WHERE idempotency_key = ?", (key,))) == 3


def test_replay_does_not_touch_other_entries(db):
    ctx, entry_id, key = seed_confirmed(db)
    success = writeback.writeback_confirmed_entry(
        db, entry_id, env=ENV, transport=success_transport(), max_attempts=1, sleeper=lambda _s: None,
    )
    assert success["ok"] is True
    replayed = idempotency.replay_pending(db, writer=lambda *a, **k: {"ok": False})
    assert replayed["replayed"] == 0  # 已成功的条目不在重放列表
