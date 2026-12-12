"""Task 34 · 角色权限表与越权拒绝。

报告医师可确认、质控员可驳回、其他只读；越权 ROLE_DENIED 且不落记录。
"""

import helpers
import pytest

from src import errors
from src.state import machine, models, roles


def seed_confirmable(db, status="待确认"):
    ctx = helpers.seed_minimal(db)
    entry_id = ctx["entry_ids"][0]
    db.execute("UPDATE report_entries SET status = ? WHERE entry_id = ?", (status, entry_id))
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


def status_of(db, entry_id):
    return db.execute("SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,)).fetchone()["status"]


def test_permission_matrix(db):
    assert roles.can("reporter", "confirm") is True
    assert roles.can("qc", "reject") is True
    assert roles.can("qc", "confirm") is False
    assert roles.can("reporter", "reject") is False
    assert roles.can("viewer", "read") is True
    assert roles.can("viewer", "confirm") is False
    with pytest.raises(errors.StoreError) as exc:
        roles.require("viewer", "confirm")
    assert exc.value.code == errors.ROLE_DENIED


def test_unauthorized_confirm_returns_role_denied_without_records(db):
    ctx, entry_id = seed_confirmable(db)
    result = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>", role="qc")
    assert result["ok"] is False and result["error_code"] == errors.ROLE_DENIED
    assert status_of(db, entry_id) == "待确认"
    assert models.query(db, "SELECT * FROM confirmations") == []
    assert models.query(db, "SELECT * FROM state_transitions") == []


def test_only_qc_can_reject(db):
    ctx, entry_id = seed_confirmable(db)
    ok = roles.confirm_entry(db, entry_id, "<EXAMPLE_CONFIRMER>")
    assert ok["ok"] is True
    bad = roles.reject_entry(db, entry_id, "<EXAMPLE_REPORTER>", role="reporter")
    assert bad["ok"] is False and bad["error_code"] == errors.ROLE_DENIED
    assert status_of(db, entry_id) == "已确认"
    assert len(models.query(db, "SELECT * FROM state_transitions WHERE entry_id = ?", (entry_id,))) == 1
    good = roles.reject_entry(db, entry_id, "<EXAMPLE_QC>", role="qc")
    assert good["ok"] is True and good["status"] == "待确认"
    assert status_of(db, entry_id) == "待确认"


def test_confirmer_is_mandatory(db):
    ctx, entry_id = seed_confirmable(db)
    result = roles.confirm_entry(db, entry_id, "", role="reporter")
    assert result["ok"] is False and result["error_code"] == errors.EMPTY_FIELD
    assert models.query(db, "SELECT * FROM confirmations") == []
