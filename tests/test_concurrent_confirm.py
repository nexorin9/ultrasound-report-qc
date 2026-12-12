"""Task 34 · 并发确认冲突：同一条目只有一条落库，另一条返回冲突提示。

用 status_snapshot 模拟两个请求同时读到「待确认」后各自提交：
确认记录 idempotency_key 的 UNIQUE 约束是最终裁决点，第二次撞车返回 CONCURRENT_CONFLICT，
不覆盖首次记录。
"""

import helpers

from src import errors
from src.state import idempotency, models, roles


def seed(db):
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
    return ctx, entry_id


def test_concurrent_confirm_only_one_record_wins(db):
    ctx, entry_id = seed(db)
    # 两个请求都在对方提交前读到「待确认」（用快照模拟并发读）
    first = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_1>", status_snapshot="待确认")
    second = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_2>", status_snapshot="待确认")

    assert first["ok"] is True
    assert second["ok"] is False and second["error_code"] == errors.CONCURRENT_CONFLICT
    assert "已被确认" in second["detail"] or "不覆盖" in second["detail"]

    rows = models.query(db, "SELECT * FROM confirmations WHERE entry_id = ?", (entry_id,))
    assert len(rows) == 1
    assert rows[0]["confirmer"] == "<EXAMPLE_CONFIRMER_1>"  # 首次记录未被覆盖
    assert idempotency.confirmation_count(db) == 1


def test_sequential_second_confirm_reports_invalid_transition(db):
    ctx, entry_id = seed(db)
    first = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_1>")
    second = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_2>")
    assert first["ok"] is True
    assert second["error_code"] == errors.INVALID_STATE_TRANSITION
    assert idempotency.confirmation_count(db) == 1


def test_conflict_detail_is_queryable(db):
    ctx, entry_id = seed(db)
    roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_1>", status_snapshot="待确认")
    conflict = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER_2>", status_snapshot="待确认")
    assert conflict["error_code"] == errors.CONCURRENT_CONFLICT
    assert conflict["detail"]
    key = models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id)
    assert conflict["detail"].find(key) >= 0
