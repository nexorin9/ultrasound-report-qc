"""Task 23 条目切分边界验收：否定式 / 嵌套测量 / 多器官并列，结果均可回核原文。

只用 conftest 的 db fixture（DB_PATH → tmp_path），编号一律 <EXAMPLE_*>。
"""

import helpers
import pytest

from src.engine import extract, mapping
from src.state import models

ACCESSION = "<EXAMPLE_ACCESSION>"
REPORT_VERSION_ID = "<EXAMPLE_REPORT_VERSION>"


@pytest.fixture()
def ctx(db):
    context = helpers.seed_minimal(db)  # 已装载院内口径：肝 / 脾
    for item, organ in (("胆囊", "胆囊"), ("胰", "胰"), ("双肾", "肾")):
        models.insert_profile_item(db, {"profile_name": "超声腹部常规", "profile_item": item,
                                        "organ": organ, "required": 0})
    return context


def _split(db, ctx, text):
    return extract.split_with_boundaries(db, ctx["accession"], ctx["report_version_id"], text)


def _instances(db, ctx):
    return models.query(db, "SELECT * FROM image_instances WHERE study_uid = ?", (ctx["study_uid"],))


def test_negation_entries_flagged_and_never_become_missing(ctx, db):
    """「双肾未见异常」标 negation，不产生缺项判定（不把正常描述当缺项依据）。"""
    text = "双肾未见异常；肝：外形正常"
    entries, rejected = _split(db, ctx, text)
    assert rejected == []
    negated = [e for e in entries if e.get("negation")]
    assert negated, entries
    assert any("未见异常" in e["entry_text"] for e in negated)
    assert all(extract.is_negation(e["entry_text"]) for e in negated)
    assert all(not extract.can_be_missing_basis(e) for e in negated)

    instances = _instances(db, ctx)
    for entry in negated:
        mapped, _confidence, basis = mapping.validate_decision(
            mapping.rule_decider(db, entry, instances), entry, instances)
        assert not mapping.is_missing_attribution(mapped, basis)
    # 原文逐字未被改写
    assert all(text[e["text_offset"]:e["text_offset"] + len(e["entry_text"])] == e["entry_text"]
               for e in negated)


def test_nested_measures_split_into_multiple_entries_same_offset(ctx, db):
    """一句两组测量值 → 两条 measure 条目，共享 same text_offset 起点，可回核整句原文。"""
    text = "肝径 12.0 cm，脾厚 3.5 cm"
    entries, rejected = _split(db, ctx, text)
    assert rejected == []
    measures = [e for e in entries if e["entry_kind"] == "measure"]
    assert len(measures) == 2, entries
    assert sorted(e["measure_value"] for e in measures) == [3.5, 12.0]
    assert {e["text_offset"] for e in measures} == {0}
    assert {e["unit"] for e in measures} == {"cm"}
    assert len({e["entry_id"] for e in measures}) == 2
    for entry in measures:
        assert entry["entry_text"] == text
        assert text[entry["text_offset"]:entry["text_offset"] + len(entry["entry_text"])] == text


def test_multi_organ_parallel_split_matches_profile_organs(ctx, db):
    """多器官并列按器官拆条，organ 与院内切面清单一致，offset 可回核各器官词。"""
    text = "肝、胆囊、胰未见异常"
    entries, rejected = _split(db, ctx, text)
    assert rejected == []
    organs = [e for e in entries if e["entry_kind"] == "organ"]
    assert [e["entry_text"] for e in organs] == ["肝", "胆囊", "胰"], entries
    assert [e["organ"] for e in organs] == ["肝", "胆囊", "胰"]
    assert [e["text_offset"] for e in organs] == [0, 2, 5]
    for entry in organs:
        offset = entry["text_offset"]
        assert text[offset:offset + len(entry["entry_text"])] == entry["entry_text"]
    findings = [e for e in entries if e["entry_kind"] == "finding"]
    assert findings and all(e.get("negation") for e in findings)


def test_all_split_entries_roundtrip_to_source(ctx, db):
    """切分结果整体回核：每个条目的 text_offset 切片与 entry_text 逐字一致。"""
    text = "肝：外形正常；肝径 12.0 cm，脾厚 3.5 cm；双肾未见异常"
    entries, rejected = _split(db, ctx, text)
    assert rejected == []
    assert entries
    for entry in entries:
        offset = entry["text_offset"]
        assert 0 <= offset < len(text), entry
        assert text[offset:offset + len(entry["entry_text"])] == entry["entry_text"], entry
