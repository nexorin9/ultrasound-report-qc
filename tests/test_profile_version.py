"""Task 31 · 切面清单版本与生效窗口：按 report_done_at 选版本，历史判定不被改写。

版本条目落 profile_items_history；编号全为 <EXAMPLE_*> 占位，库走 db fixture。
"""

from src import errors
from src.rules import gate, profile
from src.state import models

NAME = "<EXAMPLE_PROFILE>"
T1 = "2024-01-01T00:00:00+00:00"
T2 = "2025-01-01T00:00:00+00:00"
OLD_ACC, OLD_RV = "<EXAMPLE_ACC_OLD>", "<EXAMPLE_RV_OLD>"
NEW_ACC, NEW_RV = "<EXAMPLE_ACC_NEW>", "<EXAMPLE_RV_NEW>"

V1_ONLY = """\
profile_name: "<EXAMPLE_PROFILE>"
version: "v1"
effective_from: "2024-01-01T00:00:00+00:00"
items:
  - profile_item: "<EXAMPLE_ITEM_A>"
    organ: 肝
    required: true
  - profile_item: "<EXAMPLE_ITEM_B>"
    organ: 脾
    required: true
"""

V1_V2 = """\
profile_name: "<EXAMPLE_PROFILE>"
version: "v1"
effective_from: "2024-01-01T00:00:00+00:00"
items:
  - profile_item: "<EXAMPLE_ITEM_A>"
    organ: 肝
    required: true
  - profile_item: "<EXAMPLE_ITEM_B>"
    organ: 脾
    required: true
---
profile_name: "<EXAMPLE_PROFILE>"
version: "v2"
effective_from: "2025-01-01T00:00:00+00:00"
items:
  - profile_item: "<EXAMPLE_ITEM_A>"
    organ: 肝
    required: true
  - profile_item: "<EXAMPLE_ITEM_B>"
    organ: 脾
    required: true
  - profile_item: "<EXAMPLE_ITEM_C>"
    organ: 胰
    required: true
  - profile_item: "<EXAMPLE_ITEM_D>"
    organ: 胆囊
    required: true
"""


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def seed_report(conn, accession, rv_id, done_at, instance_count):
    models.insert_exam(conn, {"accession": accession, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(conn, {
        "report_version_id": rv_id, "accession": accession,
        "report_text": "示例报告", "report_done_at": done_at,
    })
    models.insert_image_package(conn, {
        "study_uid": f"<EXAMPLE_STUDY_{accession}>", "accession": accession,
        "instance_count": instance_count,
    })


def test_effective_version_selected_by_report_done_at(db, tmp_path):
    path = write(tmp_path, "v1v2.yaml", V1_V2)
    summary = profile.sync_history(db, path)
    assert summary["inserted"] == 6  # v1 两条 + v2 四条，来自配置而非写死

    old = profile.effective_profile(db, NAME, T1)
    assert old["found"] and old["version"] == "v1" and len(old["items"]) == 2
    new = profile.effective_profile(db, NAME, T2)
    assert new["found"] and new["version"] == "v2" and len(new["items"]) == 4
    assert profile.expected_count_for_report(db, NAME, T1) == 2
    assert profile.expected_count_for_report(db, NAME, T2) == 4


def test_historical_judgment_not_rewritten_by_new_version(db, tmp_path):
    """切换前按 v1 判定并落行；v2 生效后重跑历史报告，原判定行一字不改，新报告按 v2。"""
    # 阶段一：只有 v1 生效，历史报告按 v1（2 条）判定。
    profile.sync_history(db, write(tmp_path, "v1.yaml", V1_ONLY))
    seed_report(db, OLD_ACC, OLD_RV, T1, instance_count=3)
    first = gate.run_gate(db, OLD_ACC, report_done_at=T1)
    assert first["count_basis_ok"] is False
    assert "条目数 2" in first["warnings"][0]["detail"]

    before = gate.warning_rows(db, OLD_ACC)
    assert len(before) == 1
    detail_before = before[0]["detail"]

    # 阶段二：v2 生效（effective_from=T2）。历史报告仍读 v1。
    profile.sync_history(db, write(tmp_path, "v1v2.yaml", V1_V2))
    replay = gate.run_gate(db, OLD_ACC, report_done_at=T1)
    assert "条目数 2" in replay["warnings"][0]["detail"]
    after = gate.warning_rows(db, OLD_ACC)
    assert len(after) == 1 and after[0]["detail"] == detail_before  # 历史判定行未被改写

    # 阶段三：切换后的报告按 v2（4 条）判定。
    seed_report(db, NEW_ACC, NEW_RV, T2, instance_count=3)
    new_result = gate.run_gate(db, NEW_ACC, report_done_at=T2)
    assert "条目数 4" in new_result["warnings"][0]["detail"]
    assert new_result["warnings"][0]["warning_code"] == errors.PROFILE_COUNT_MISMATCH


def test_sync_history_is_idempotent(db, tmp_path):
    path = write(tmp_path, "v1v2.yaml", V1_V2)
    first = profile.sync_history(db, path)
    count1 = db.execute("SELECT COUNT(*) AS n FROM profile_items_history").fetchone()["n"]
    second = profile.sync_history(db, path)
    count2 = db.execute("SELECT COUNT(*) AS n FROM profile_items_history").fetchone()["n"]
    assert first["inserted"] == 6 and second["inserted"] == 0
    assert count1 == count2 == 6


def test_no_history_version_means_no_judgment(db, tmp_path):
    """给了 report_done_at 但历史表无对应版本 → 不猜口径、不告警、不判缺项。"""
    seed_report(db, OLD_ACC, OLD_RV, T1, instance_count=3)
    # 当前清单有两条（普通 profile_items），但历史表为空。
    models.insert_profile_item(db, {"profile_name": NAME, "profile_item": "<EXAMPLE_ITEM_A>",
                                    "organ": "肝", "required": 1})
    result = gate.run_gate(db, OLD_ACC, report_done_at=T1)
    assert result["warnings"] == []
    assert gate.warning_rows(db, OLD_ACC) == []
