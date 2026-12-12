"""Task 33 · 迁移事件追加式审计（append-only）。

两次事件产生两行且第一行未被覆盖；按条目查迁移链按时间排序；重复投递只跳过不 UPDATE。
"""

import helpers

from src import errors
from src.state import machine, models, transitions


def setup(db):
    ctx = helpers.seed_minimal(db)
    entry_id = ctx["entry_ids"][0]
    key = models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id)
    return entry_id, key


def test_two_events_produce_two_rows_first_not_overwritten(db):
    entry_id, key = setup(db)
    first = transitions.append(
        db, entry_id, "待对照", "待确认", actor="<EXAMPLE_SYSTEM>", actor_role=machine.ROLE_SYSTEM,
        reason="映射标记", idempotency_key=key, created_at="2026-01-01T00:00:00Z",
    )
    second = transitions.append(
        db, entry_id, "待确认", "已确认", actor="<EXAMPLE_CONFIRMER>", actor_role=machine.ROLE_REPORTER,
        reason="报告医师确认", idempotency_key=key, created_at="2026-01-02T00:00:00Z",
    )
    assert first["ok"] is True and second["ok"] is True
    rows = transitions.chain(db, entry_id)
    assert len(rows) == 2
    assert rows[0]["to_status"] == "待确认" and rows[0]["reason"] == "映射标记"
    assert rows[1]["to_status"] == "已确认" and rows[1]["reason"] == "报告医师确认"
    # 第一行完全未被第二次事件覆盖
    assert rows[0]["actor"] == "<EXAMPLE_SYSTEM>"
    assert rows[0]["created_at"] == "2026-01-01T00:00:00Z"


def test_duplicate_event_is_skipped_not_updated(db):
    entry_id, key = setup(db)
    first = transitions.append(
        db, entry_id, "待对照", "待确认", actor="<EXAMPLE_SYSTEM>", actor_role=machine.ROLE_SYSTEM,
        reason="原始事件", idempotency_key=key, created_at="2026-01-01T00:00:00Z",
    )
    duplicate = transitions.append(
        db, entry_id, "待对照", "待确认", actor="<EXAMPLE_SYSTEM>", actor_role=machine.ROLE_SYSTEM,
        reason="篡改理由（不应生效）", idempotency_key=key, created_at="2026-02-01T00:00:00Z",
    )
    assert duplicate["ok"] is False and duplicate["skipped"] is True
    assert duplicate["error_code"] == errors.REPLAY_SKIPPED
    rows = transitions.chain(db, entry_id)
    assert len(rows) == 1
    assert rows[0]["reason"] == "原始事件"
    assert rows[0]["created_at"] == first["created_at"]


def test_chain_query_ordered_by_time_and_matches_confirmations(db):
    entry_id, key = setup(db)
    transitions.append(db, entry_id, "待对照", "待确认", actor="<EXAMPLE_SYSTEM>",
                       actor_role=machine.ROLE_SYSTEM, idempotency_key=key,
                       created_at="2026-03-03T00:00:00Z")
    transitions.append(db, entry_id, "待确认", "已确认", actor="<EXAMPLE_MANUAL_CONFIRMER>",
                       actor_role=machine.ROLE_REPORTER, idempotency_key=key,
                       created_at="2026-01-01T00:00:00Z")  # 故意乱序写入
    chain = transitions.chain(db, entry_id)
    assert [r["to_status"] for r in chain] == ["已确认", "待确认"]  # 按时间升序
    assert machine.transition_chain(db, entry_id) == chain

    # 确认记录与「→已确认」事件一一对应
    from src.state import roles
    db.execute("UPDATE report_entries SET status = '待确认' WHERE entry_id = ?", (entry_id,))
    db.execute(
        "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
        "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, "<EXAMPLE_ACCESSION>", "<EXAMPLE_REPORT_VERSION>", entry_id, "m", "{}", "c",
         "<EXAMPLE_INSTANCE_1>", "rule", 0.8, "b", models.now_iso()),
    )
    db.commit()
    result = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>")
    assert result["ok"] is True
    confirmed_events = [r for r in transitions.chain(db, entry_id) if r["to_status"] == "已确认"]
    assert len(confirmed_events) == 2  # 手工写的一条 + confirm_entry 追加的一条
    assert len(models.query(db, "SELECT * FROM confirmations WHERE entry_id = ?", (entry_id,))) == 1
