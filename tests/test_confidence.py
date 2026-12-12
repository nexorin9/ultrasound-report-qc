"""Task 25 置信阈值验收：只标待确认与排序，绝不自动写回、绝不推进状态。

只用 conftest 的 db fixture（DB_PATH → tmp_path），不连生产库。
"""

import pytest

import helpers
from src import errors
from src.engine import confidence, mapping
from src.state import models

RECORDS = [
    {"entry_id": "EXAMPLE_ENTRY_A", "confidence": 0.9},
    {"entry_id": "EXAMPLE_ENTRY_B", "confidence": 0.7},
    {"entry_id": "EXAMPLE_ENTRY_C", "confidence": 0.5},
]


@pytest.fixture()
def ctx(db):
    return helpers.seed_minimal(db)


def test_threshold_default_and_from_environment(monkeypatch):
    """默认 0.7，从环境变量读取；非法值显式报错。"""
    monkeypatch.delenv(confidence.CONFIDENCE_THRESHOLD_ENV, raising=False)
    assert confidence.confidence_threshold() == 0.7
    monkeypatch.setenv(confidence.CONFIDENCE_THRESHOLD_ENV, "0.85")
    assert confidence.confidence_threshold() == 0.85
    assert confidence.is_pending(0.8) is True and confidence.is_pending(0.9) is False
    monkeypatch.setenv(confidence.CONFIDENCE_THRESHOLD_ENV, "1.5")
    with pytest.raises(errors.StoreError) as exc:
        confidence.confidence_threshold()
    assert exc.value.code == errors.INVALID_MEASURE
    monkeypatch.setenv(confidence.CONFIDENCE_THRESHOLD_ENV, "abc")
    with pytest.raises(errors.StoreError):
        confidence.confidence_threshold()


def test_high_and_low_confidence_never_writeback_or_advance_status(db, ctx, monkeypatch):
    """高/低置信两条路径都不写回、不改状态；只有待确认标记与空 writeback_result。"""
    monkeypatch.delenv(confidence.CONFIDENCE_THRESHOLD_ENV, raising=False)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("置信标记路径不得调用确认写回")

    monkeypatch.setattr(models, "insert_confirmation", forbidden)
    results = mapping.run_exam(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"])
    marked = confidence.mark_review(results)  # 高置信 0.6 与低置信 0.0 两条路径都走

    assert marked and all(r["writeback_result"] == "" for r in marked)
    assert models.query(db, "SELECT * FROM confirmations") == []
    # 引擎只把「待对照」标为「待确认」，不推进到「已确认」/「已回写」
    assert {helpers.entry_by_id(db, eid)["status"] for eid in ctx["entry_ids"]} == {"待确认"}
    # 标记结果是副本，不回写原记录
    assert all("review_label" not in r for r in [x.to_dict() for x in results])


def test_rank_by_confidence_is_descending():
    """页面排序核对口径之一：纯置信降序可按断言复算。"""
    ranked = confidence.rank_by_confidence(RECORDS)
    assert [r["confidence"] for r in ranked] == [0.9, 0.7, 0.5]
    assert [r["entry_id"] for r in ranked] == ["EXAMPLE_ENTRY_A", "EXAMPLE_ENTRY_B", "EXAMPLE_ENTRY_C"]


def test_rank_for_review_puts_pending_first_and_reacts_to_threshold(monkeypatch):
    """待确认排前面；改阈值后顺序变化可核对。"""
    monkeypatch.setenv(confidence.CONFIDENCE_THRESHOLD_ENV, "0.7")
    first = confidence.rank_for_review(RECORDS)
    assert [r["entry_id"] for r in first] == ["EXAMPLE_ENTRY_C", "EXAMPLE_ENTRY_A", "EXAMPLE_ENTRY_B"]
    assert first[0]["review_label"] == confidence.PENDING_LABEL
    assert first[1]["review_label"] == confidence.READY_LABEL

    monkeypatch.setenv(confidence.CONFIDENCE_THRESHOLD_ENV, "0.8")
    second = confidence.rank_for_review(RECORDS)
    assert [r["entry_id"] for r in second] == ["EXAMPLE_ENTRY_B", "EXAMPLE_ENTRY_C", "EXAMPLE_ENTRY_A"]
    assert [r["entry_id"] for r in first] != [r["entry_id"] for r in second]
    assert all(r["writeback_result"] == "" for r in second)
