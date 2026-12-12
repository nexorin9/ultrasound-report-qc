"""Task 37 · 三处一致性核对（状态 / 确认记录 / 出站请求日志）。

- 一致样例差异为零；
- 「已确认但无出站日志」「出站成功但状态未推进」都能检出；
- 差异行导出 CSV 到 tmp_path。
"""

import csv

import helpers

from src import errors
from src.state import consistency, idempotency, models, roles


def seed_confirmed(db, status="已确认"):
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
    if status != "已确认":
        db.execute("UPDATE report_entries SET status = ? WHERE entry_id = ?", (status, entry_id))
        db.commit()
    return ctx, entry_id, result["idempotency_key"]


def add_outbound(db, key, entry_id, accession, result="success", status=200):
    db.execute(
        "INSERT INTO outbound_log (idempotency_key, entry_id, accession, direction, protocol, "
        "endpoint, payload, response, http_status, result, error_code, created_at) "
        "VALUES (?, ?, ?, 'writeback', 'hl7v2', ?, ?, ?, ?, ?, ?, ?)",
        (key, entry_id, accession, "http://ris.example/draft", "{}", "ok", status, result, None,
         models.now_iso()),
    )
    db.commit()


def test_consistent_sample_has_zero_diffs(db):
    ctx, entry_id, key = seed_confirmed(db, status="已回写")
    db.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
               (idempotency.SUCCESS_RESULT, key))
    add_outbound(db, key, entry_id, ctx["accession"])
    assert consistency.compare(db) == []
    result = consistency.check(db)
    assert result["ok"] is True and result["error_code"] is None and result["diffs"] == []


def test_confirmed_without_outbound_log_is_detected(db, tmp_path):
    ctx, entry_id, key = seed_confirmed(db)  # 已确认、无出站日志
    diffs = consistency.compare(db)
    assert len(diffs) == 1
    assert diffs[0]["diff_kind"] == "已确认但无出站日志"
    assert diffs[0]["entry_id"] == entry_id

    result = consistency.check(db, export_path=tmp_path / "consistency_diff.csv")
    assert result["ok"] is False and result["error_code"] == errors.CONSISTENCY_DIFF
    with open(result["exported"], encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1 and rows[0]["diff_kind"] == "已确认但无出站日志"


def test_outbound_success_without_state_advance_is_detected(db):
    ctx = helpers.seed_minimal(db)
    entry_id = ctx["entry_ids"][1]  # 保持 待确认，没有确认记录
    key = models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id)
    add_outbound(db, key, entry_id, ctx["accession"], result="success")
    diffs = consistency.compare(db)
    assert len(diffs) == 1
    assert diffs[0]["diff_kind"] == "出站成功但状态未推进"


def test_both_scenarios_export_matching_row_count(db, tmp_path):
    ctx, entry_id_1, key_1 = seed_confirmed(db)  # 已确认但无出站
    entry_id_2 = ctx["entry_ids"][2]              # 出站成功但状态未推进
    key_2 = models.idempotency_key(ctx["accession"], ctx["report_version_id"], entry_id_2)
    add_outbound(db, key_2, entry_id_2, ctx["accession"], result="success")

    diffs = consistency.compare(db)
    kinds = [d["diff_kind"] for d in diffs]
    assert "已确认但无出站日志" in kinds and "出站成功但状态未推进" in kinds
    assert len(diffs) == 2
    path = consistency.export_diff(db, tmp_path / "consistency_diff.csv", diffs)
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2


def test_failed_outbound_on_confirmed_is_not_a_diff(db):
    ctx, entry_id, key = seed_confirmed(db)
    add_outbound(db, key, entry_id, ctx["accession"], result="failed", status=500)
    assert consistency.compare(db) == []  # 失败写回是合法态，状态保持已确认
