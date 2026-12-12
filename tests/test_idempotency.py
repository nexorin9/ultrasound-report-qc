"""Task 10 · 幂等键、重放与断点续跑。

重复投递 5 次后只有一条确认记录；已确认但未回写成功按幂等键重放，
确认记录数不变、writeback_result 更新为成功；重启（换连接指向同一库）后状态保持。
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


def success_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "draft_ok"})
    return httpx.MockTransport(handler)


def writer(conn, entry_row, conf_row, *, max_attempts=1, sleeper=None):
    return writeback.writeback_confirmed_entry(
        conn, entry_row["entry_id"], env=ENV, transport=success_transport(),
        max_attempts=max_attempts, sleeper=sleeper,
    )


def test_five_deliveries_leave_one_confirmation(db):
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
    key = models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id)
    seen = []
    for _i in range(5):
        result = idempotency.deliver(
            db, key, on_first=lambda: roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>")
        )
        seen.append(result)
    assert seen[0]["status"] == "new"
    assert all(r["status"] == "duplicate" and r["error_code"] == errors.REPLAY_SKIPPED for r in seen[1:])
    assert idempotency.confirmation_count(db) == 1
    assert models.query(db, "SELECT * FROM confirmations WHERE idempotency_key = ?", (key,))[0]["confirmer"] \
        == "<EXAMPLE_CONFIRMER>"


def test_key_is_accession_plus_version_plus_entry(db):
    ctx, entry_id, key = seed_confirmed(db)
    assert key == f"{ctx['accession']}|{ctx['report_version_id']}|{entry_id}"
    assert idempotency.key_for_entry(db, entry_id) == key


def test_replay_updates_writeback_result_without_second_confirmation(db):
    ctx, entry_id, key = seed_confirmed(db)
    # 模拟一次失败：结果落库、状态保持已确认
    db.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
               (errors.WRITEBACK_FAILED, key))
    idempotency.record_attempt(db, key, entry_id, 1,
                               {"ok": False, "error_code": errors.WRITEBACK_FAILED})
    db.commit()
    assert len(idempotency.pending_writebacks(db)) == 1

    replayed = idempotency.replay_pending(db, writer=writer, sleeper=lambda _s: None)
    assert replayed["replayed"] == 1 and replayed["results"][0]["ok"] is True
    assert idempotency.confirmation_count(db) == 1
    conf = idempotency.confirmation_for(db, key)
    assert conf["writeback_result"] == idempotency.SUCCESS_RESULT
    status = db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]
    assert status == "已回写"
    # 出站日志与库记录一致（一条成功写回）
    outbound = writeback.outbound_rows(db, key)
    assert len(outbound) == 1 and outbound[0]["result"] == "success"
    assert idempotency.pending_writebacks(db) == []


def test_restart_keeps_state_and_pending_entries(db):
    ctx, entry_id, key = seed_confirmed(db)
    before = db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]
    db.close()

    # 重启：按同一 DB_PATH 新建连接，状态保持、未完成条目仍可查
    fresh = models.connect()
    models.init_schema(fresh)
    after = fresh.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]
    assert before == after == "已确认"
    pending = idempotency.unfinished_entries(fresh)
    assert any(r["entry_id"] == entry_id for r in pending)
    resumed = idempotency.resume(fresh)
    assert resumed["resumed"] == len(pending)
    assert idempotency.confirmation_count(fresh) == 1
    fresh.close()


def test_already_successful_entry_is_not_replayed(db):
    ctx, entry_id, key = seed_confirmed(db)
    db.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
               (idempotency.SUCCESS_RESULT, key))
    db.commit()
    assert idempotency.pending_writebacks(db) == []
    result = idempotency.replay_pending(db, writer=writer)
    assert result["replayed"] == 0
