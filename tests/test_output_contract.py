"""Task 22 结构化输出契约验收：字段齐全才落库，失败一律未判定、不写库、不推进状态。

三类失败样例：缺字段、confidence=1.5、text_offset 越界；回核失败进导出清单。
只用 conftest 的 db fixture（DB_PATH → tmp_path）。
"""

import csv
import json

import pytest

import helpers
from src import errors
from src.engine import schema
from src.state import models

REPORT_TEXT = "肝：外形正常；脾厚 3.5 cm"


@pytest.fixture()
def ctx(db):
    return helpers.seed_minimal(db)


def _entry(db, ctx):
    return helpers.entry_by_id(db, ctx["entry_ids"][0])


def _valid_payload(entry, **overrides):
    payload = {
        "entry_id": entry["entry_id"],
        "mapped_instance_uid": "<EXAMPLE_INSTANCE_1>",
        "decision_source": "model",
        "confidence": 0.92,
        "evidence": f"段首词「{entry['entry_text']}」与序列口径逐字一致",
        "text_offset": entry["text_offset"],
    }
    payload.update(overrides)
    return payload


def test_valid_decision_persists_all_contract_fields(db, ctx):
    """正常样例：六字段齐全落运行记录，状态不推进、无确认记录、无自动写回。"""
    entry = _entry(db, ctx)
    check = schema.decide(db, entry, _valid_payload(entry), report_text=REPORT_TEXT)
    assert check.ok and check.decision is not None

    status, tool_call_id = schema.persist_decision(db, entry, check.decision)
    assert status == "inserted"
    row = models.query(db, "SELECT * FROM tool_calls WHERE tool_call_id = ?", (tool_call_id,))[0]
    assert row["entry_id"] == entry["entry_id"]
    assert row["mapped_instance_uid"] == "<EXAMPLE_INSTANCE_1>"
    assert row["decision_source"] == "model"
    assert row["confidence"] == 0.92
    assert row["basis"] == check.decision.evidence
    args = json.loads(row["args"])
    assert set(args) >= {"entry_id", "entry_text", "evidence", "text_offset"}
    assert args["text_offset"] == entry["text_offset"] and args["evidence"] == check.decision.evidence

    assert helpers.entry_by_id(db, entry["entry_id"])["status"] == "待对照"
    assert models.query(db, "SELECT * FROM confirmations") == []
    assert models.query(db, "SELECT * FROM rejected_rows") == []


@pytest.mark.parametrize("case,override,expected_code", [
    ("缺字段", {"evidence": None}, errors.SCHEMA_INVALID),
    ("置信越界", {"confidence": 1.5}, errors.SCHEMA_INVALID),
    ("偏移越界", {"text_offset": 99999}, errors.TEXT_OFFSET_MISMATCH),
])
def test_failed_decision_writes_nothing_and_stays_undetermined(db, ctx, case, override, expected_code):
    """三类失败样例：标未判定、不写库、状态不推进；原因进 rejected 表可导出。"""
    entry = _entry(db, ctx)
    payload = _valid_payload(entry, **override)
    if "evidence" in override and override["evidence"] is None:
        payload.pop("evidence")

    check = schema.decide(db, entry, payload, report_text=REPORT_TEXT)
    assert not check.ok and check.error_code == expected_code, case
    marker = check.undetermined()
    assert marker["status"] == "未判定" and marker["persisted"] is False

    assert models.query(db, "SELECT * FROM tool_calls") == []
    assert models.query(db, "SELECT * FROM confirmations") == []
    assert helpers.entry_by_id(db, entry["entry_id"])["status"] == "待对照"
    stored = models.query(db, "SELECT * FROM rejected_rows")
    assert len(stored) == 1 and stored[0]["reason_code"] == expected_code
    assert stored[0]["raw_text"] == entry["entry_text"]


def test_text_offset_slice_mismatch_is_exported(db, ctx, tmp_path):
    """回核失败：text_offset 指向别的字 → TEXT_OFFSET_MISMATCH 且导出中可见。"""
    entry = _entry(db, ctx)
    payload = _valid_payload(entry, text_offset=3)  # 原文第 3 字是「外」，不是「肝」
    check = schema.decide(db, entry, payload, report_text=REPORT_TEXT)
    assert check.error_code == errors.TEXT_OFFSET_MISMATCH

    target = schema.write_failed_decisions_csv(db, str(tmp_path / "failed.csv"))
    with target.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["reason_code"] == errors.TEXT_OFFSET_MISMATCH
    assert rows[0]["raw_text"] == entry["entry_text"]
    assert models.query(db, "SELECT * FROM tool_calls") == []
    assert helpers.entry_by_id(db, entry["entry_id"])["status"] == "待对照"


def test_hallucinated_uid_rejected_by_contract(db, ctx):
    """候选外的 UID 不是合法的 mapped_instance_uid（具体错误码由 Task 24 守门）。"""
    entry = _entry(db, ctx)
    payload = _valid_payload(entry, mapped_instance_uid="<EXAMPLE_UID_NOT_IN_PACKAGE>")
    check = schema.validate(payload, entry, report_text=REPORT_TEXT,
                            allowed_uids=["<EXAMPLE_INSTANCE_1>", "<EXAMPLE_INSTANCE_2>"])
    assert not check.ok and check.error_code == errors.HALLUCINATED_UID
