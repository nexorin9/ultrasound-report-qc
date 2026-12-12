"""Task 9 · 确认状态机与非法转换拒绝。

验收点：四态迁移逐条断言；非法迁移（已回写 → 待确认）返回显式错误码且审计行可查；
只有报告医师的确认动作推进「已确认」；模型/规则输出只写 decision_source，不改状态字段；
二次确认被拒且不覆盖首次记录。
"""

import helpers
import pytest

from src import errors
from src.state import machine, models, roles, transitions

CONFIRMER = "<EXAMPLE_CONFIRMER>"
MAPPED = "<EXAMPLE_INSTANCE_1>"


def seed_confirmable(db, status="待确认"):
    ctx = helpers.seed_minimal(db)
    entry_id = ctx["entry_ids"][0]
    db.execute("UPDATE report_entries SET status = ? WHERE entry_id = ?", (status, entry_id))
    key = models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id)
    db.execute(
        "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
        "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, ctx["accession"], ctx["report_version_id"], entry_id, "entry_instance_mapping",
         "{}", "对照记录", MAPPED, "rule", 0.8, "同名匹配", models.now_iso()),
    )
    db.commit()
    return ctx, entry_id, key


def status_of(db, entry_id):
    return db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]


def test_all_legal_transitions_pass(db):
    ctx, entry_id, key = seed_confirmable(db, status="待对照")
    at = ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z",
          "2026-01-04T00:00:00Z"]
    steps = [
        ("待对照", "待确认", machine.ROLE_SYSTEM),
        ("待确认", "已确认", machine.ROLE_REPORTER),
        ("已确认", "已回写", machine.ROLE_SYSTEM),
        ("已回写", None, None),  # 已回写为终态，下一步单独测驳回
    ]
    for (frm, to, role), ts in zip(steps[:3], at[:3]):
        assert machine.is_allowed(frm, to, role)
        result = machine.apply_transition(
            db, entry_id, frm, to, actor="<EXAMPLE_ACTOR>", actor_role=role,
            reason="验收：合法迁移", idempotency_key=key, created_at=ts,
        )
        assert result["ok"] is True
        assert status_of(db, entry_id) == to
    assert len(transitions.chain(db, entry_id)) == 3


def test_illegal_transition_written_back_to_pending_is_rejected_and_audited(db):
    ctx, entry_id, key = seed_confirmable(db, status="已回写")
    with pytest.raises(errors.StoreError) as exc:
        machine.apply_transition(
            db, entry_id, "已回写", "待确认", actor="<EXAMPLE_QC>", actor_role=machine.ROLE_QC,
            reason="企图撤回", idempotency_key=key,
        )
    assert exc.value.code == errors.INVALID_STATE_TRANSITION
    assert status_of(db, entry_id) == "已回写"  # 状态未变
    rows = models.query(db, "SELECT * FROM state_transitions WHERE entry_id = ?", (entry_id,))
    assert len(rows) == 1
    assert rows[0]["from_status"] == "已回写" and rows[0]["to_status"] == "待确认"
    assert errors.INVALID_STATE_TRANSITION in rows[0]["reason"]
    assert rows[0]["reason"].startswith(machine.REJECTED_PREFIX)


def test_only_reporter_confirm_advances_state(db):
    ctx, entry_id, key = seed_confirmable(db)
    # 其他角色确认 → ROLE_DENIED 且不推进状态、不落确认记录
    result = roles.confirm_entry(db, entry_id, CONFIRMER, role=machine.ROLE_VIEWER)
    assert result["ok"] is False and result["error_code"] == errors.ROLE_DENIED
    assert status_of(db, entry_id) == "待确认"
    assert models.query(db, "SELECT * FROM confirmations") == []

    # 报告医师确认 → 已确认
    ok = roles.confirm_entry(db, entry_id, CONFIRMER, role=machine.ROLE_REPORTER)
    assert ok["ok"] is True and ok["status"] == "已确认"
    assert status_of(db, entry_id) == "已确认"


def test_model_and_rule_output_do_not_advance_state(db):
    ctx, entry_id, key = seed_confirmable(db, status="待对照")
    # 模型/规则输出路径只返回状态字段原值（调用方拿 decision_source 写运行记录）
    assert machine.model_or_rule_does_not_advance("待对照", "model") == "待对照"
    assert machine.model_or_rule_does_not_advance("待确认", "rule") == "待确认"
    assert machine.model_or_rule_does_not_advance("已确认", "rule") == "已确认"
    assert status_of(db, entry_id) == "待对照"
    assert models.query(db, "SELECT * FROM confirmations") == []
    with pytest.raises(errors.StoreError) as exc:
        machine.model_or_rule_does_not_advance("待确认", "guess")
    assert exc.value.code == errors.SCHEMA_INVALID


def test_second_confirm_is_rejected_without_overwriting_first(db):
    ctx, entry_id, key = seed_confirmable(db)
    first = roles.confirm_entry(db, entry_id, CONFIRMER)
    assert first["ok"] is True
    second = roles.confirm_entry(db, entry_id, "<EXAMPLE_OTHER_CONFIRMER>")
    assert second["ok"] is False and second["error_code"] == errors.INVALID_STATE_TRANSITION
    # 并发式二次确认（调用方持有旧状态快照）返回冲突提示且不覆盖首次记录
    concurrent = roles.confirm_entry(db, entry_id, "<EXAMPLE_OTHER_CONFIRMER>",
                                     status_snapshot="待确认")
    assert concurrent["ok"] is False and concurrent["error_code"] == errors.CONCURRENT_CONFLICT
    assert "不覆盖首次记录" in concurrent["detail"]

    rows = models.query(db, "SELECT * FROM confirmations WHERE idempotency_key = ?", (key,))
    assert len(rows) == 1
    assert rows[0]["confirmer"] == CONFIRMER  # 首次记录未被覆盖
    assert rows[0]["confirmed_at"] == first["confirmation"]["confirmed_at"]


def test_written_back_is_terminal(db):
    ctx, entry_id, key = seed_confirmable(db, status="已回写")
    assert machine.ALLOWED_TRANSITIONS.get(("已回写", "待确认")) is None
    assert machine.is_allowed("已回写", "待确认", machine.ROLE_QC) is False
    assert machine.allowed_roles("已回写", "待确认") == ()
