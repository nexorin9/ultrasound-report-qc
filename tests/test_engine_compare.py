"""引擎 ↔ 纯关键词基线对照验收（Task 7）。

口径写在 `src/engine/compare.py` 模块 docstring 里；本文件只断言「多出来的那部分值多少」：
- 真值独立于引擎：样例集由生成器写死，引擎不参与生成；
- 引擎映射命中率 / 缺项归因命中率显著高于逐字匹配的关键词基线；
- 脏行不进分母，且不丢条目；
- 报告可复现：`reports/compare.md` 落盘且含两张指标表。

只用 conftest 的 `db` fixture（DB_PATH → tmp_path），不连真实生产库。
"""

import json
from pathlib import Path

import helpers
import pytest

from src import errors
from src.engine import baseline, compare, mapping
from src.state import models


@pytest.fixture()
def result(db):
    fixture = helpers.load_fixture()
    helpers.setup_from_fixture(db, fixture)
    return compare.run(db, fixture)


def _engine(result):
    return result["results"][compare.ENGINE_LABEL]


def _base(result):
    return result["results"][compare.BASELINE_LABEL]


def test_scored_segments_match_fixture_counts(result):
    """计分段数与样例集口径一致：脏行不进分母，且一个段都没丢。"""
    fixture = result["fixture"]
    engine, base = _engine(result), _base(result)
    assert engine["scored"] == fixture["counts"]["scored"]
    assert base["scored"] == engine["scored"]
    assert engine["totals"]["丢条目"] == 0, engine["divergences"][:3]
    assert engine["mapped_expected"] == base["mapped_expected"]
    assert engine["missing_expected"] == fixture["counts"]["expected_missing"]


def test_engine_beats_keyword_baseline_on_mapping(result):
    """映射命中率：配置驱动归一 + 量词后缀回退明显高于逐字匹配。"""
    engine, base = _engine(result), _base(result)
    assert engine["mapping_hit_rate"] > base["mapping_hit_rate"]
    assert engine["mapping_hit_rate"] >= 0.9, engine["mapping_hit_rate"]
    assert base["mapping_hit_rate"] < 0.6, base["mapping_hit_rate"]
    assert engine["totals"]["漏映"] == 0 and engine["totals"]["错映"] == 0


def test_missing_attribution_only_engine_can_do(result):
    """缺项归因：基线不查院内必查项配置 → 归因命中率必须为 0，引擎为满。"""
    engine, base = _engine(result), _base(result)
    assert base["missing_hit_rate"] == 0.0
    assert engine["missing_hits"] == engine["missing_expected"]
    assert engine["missing_hit_rate"] == 1.0
    assert engine["overall_accuracy"] > base["overall_accuracy"]


def test_baseline_never_attributes_missing(db):
    """基线的 NO_MATCH 不带缺项依据：不允许被误读成「沉默的缺项」。"""
    fixture = helpers.load_fixture()
    instances = list(fixture["instances"])
    decisions = compare.decide_all(db, fixture, baseline.keyword_decider, instances)
    assert decisions
    assert not any(d["missing"] for d in decisions.values())
    assert all(d["mapped"] != errors.NO_MATCH
               or not mapping.is_missing_attribution(d["mapped"], d["basis"])
               for d in decisions.values())


def test_ground_truth_is_independent_of_engine():
    """真值来自生成器写死的标注，不含引擎任何判定字段（对照不是自证）。"""
    fixture = helpers.load_fixture()
    segment = fixture["segments"][0]
    assert set(segment) >= {"segment", "category", "dirty", "expected_instance", "expected_missing", "offset"}
    assert not any(k.startswith("actual") or k in ("mapped", "confidence") for k in segment)
    assert fixture["counts"]["expected_engine_hits"] == sum(
        1 for s in fixture["segments"] if not s["dirty"] and s["expected_instance"] != errors.NO_MATCH)


def test_report_is_written_and_reproducible(db, tmp_path):
    """对照报告落盘，含总体指标与分类别两张表，重复运行结果一致。"""
    fixture = helpers.load_fixture()
    helpers.setup_from_fixture(db, fixture)
    target = compare.write_report(db, fixture, str(tmp_path / "compare.md"))
    assert target.exists()

    text = target.read_text(encoding="utf-8")
    assert "映射命中率" in text and "缺项归因命中率" in text
    assert "分类别命中段数" in text
    assert compare.ENGINE_LABEL in text and compare.BASELINE_LABEL in text
    assert "python -m ultrasound_report_qc --compare" in text

    again = compare.write_report(db, fixture, str(tmp_path / "compare2.md"))
    assert again.read_text(encoding="utf-8") == text


def test_report_uses_placeholder_ids_only(db, tmp_path):
    """报告里出现的编号一律 <EXAMPLE_*> 占位，不冒充真实检查号 / 患者标识。"""
    fixture = helpers.load_fixture()
    helpers.setup_from_fixture(db, fixture)
    text = compare.write_report(db, fixture, str(tmp_path / "compare.md")).read_text(encoding="utf-8")

    assert all(str(i["instance_uid"]).startswith("<EXAMPLE_") for i in fixture["instances"])
    assert str(fixture["accession"]).startswith("<EXAMPLE_")
    assert "<EXAMPLE_" in text
    assert str(fixture["accession"]) not in text or str(fixture["accession"]).startswith("<EXAMPLE_")


# ---------------------------------------------------------------- Task 26：人工标注集 ≥200 条

def _annotated():
    import json
    from pathlib import Path

    path = Path(__file__).resolve().parent / "fixtures" / "annotated_200.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _annotated_db(conn, fixture):
    for item in fixture["profile_items"]:
        models.insert_profile_item(conn, dict(item, profile_name=fixture["profile_name"]))
    return conn


@pytest.fixture()
def annotated_result(db):
    fixture = _annotated()
    _annotated_db(db, fixture)
    return compare.run_annotated(db, fixture)


def test_annotated_fixture_has_200_plus_entries_with_kind_distribution():
    """≥200 条人工标注，按器官 / 征象 / 测量值分布，编号全部脱敏占位。"""
    fixture = _annotated()
    assert fixture["counts"]["entries"] >= 200
    assert len(fixture["entries"]) == fixture["counts"]["entries"]
    assert fixture["counts"]["by_entry_kind"] == {"organ": 70, "finding": 70, "measure": 70}
    assert fixture["seed"] == 20261010
    for entry in fixture["entries"]:
        assert entry["entry_id"].startswith("<EXAMPLE_")
        assert entry["expected_instance"].startswith("<EXAMPLE_") or entry["expected_instance"] == errors.NO_MATCH


def test_annotated_truth_is_written_down_not_derived_from_engine():
    """真字段只有人工标注，不含引擎判定字段（对照不是自证）。"""
    entries = _annotated()["entries"]
    forbidden = {"mapped", "actual", "confidence", "basis", "decision_source"}
    assert all({"entry_id", "entry_kind", "entry_text", "text_offset", "expected_instance",
                "expected_missing", "expected_organ", "category"} <= set(e) for e in entries)
    assert all(not (set(e) & forbidden) for e in entries)
    # text_offset 与集内报告原文逐字回核
    fixture = _annotated()
    for entry in entries:
        offset = entry["text_offset"]
        assert fixture["report_text"][offset:offset + len(entry["entry_text"])] == entry["entry_text"]


def test_annotated_scores_match_truth_and_by_kind_breakdown(annotated_result):
    """命中率按固定真值计算：引擎全对，基线明显更低；分类别计数与分歧清单自洽。"""
    fixture = annotated_result["fixture"]
    engine = annotated_result["results"][compare.ENGINE_LABEL]
    base = annotated_result["results"][compare.BASELINE_LABEL]
    assert engine["scored"] == fixture["counts"]["entries"]
    assert engine["correct"] == fixture["counts"]["entries"]
    assert engine["divergences"] == []
    assert engine["mapping_hit_rate"] == 1.0 and engine["missing_hit_rate"] == 1.0
    assert base["overall_accuracy"] < engine["overall_accuracy"]
    assert base["mapping_hit_rate"] < engine["mapping_hit_rate"]
    assert len(base["divergences"]) == fixture["counts"]["entries"] - base["correct"]
    assert sum(b["count"] for b in engine["by_entry_kind"].values()) == fixture["counts"]["entries"]
    for kind, bucket in engine["by_entry_kind"].items():
        assert bucket["count"] == fixture["counts"]["by_entry_kind"][kind]
        assert bucket["correct"] == bucket["count"]
        assert bucket["divergences"] == 0


def test_annotated_report_reproducible_byte_for_byte(db, tmp_path):
    """固定种子 + 固定输入：两次运行输出字节一致。"""
    fixture = _annotated()
    _annotated_db(db, fixture)
    first = compare.write_annotated_report(db, fixture, str(tmp_path / "a.md"))
    second = compare.write_annotated_report(db, fixture, str(tmp_path / "b.md"))
    assert first.read_bytes() == second.read_bytes()
    text = first.read_text(encoding="utf-8")
    assert "按 entry_kind 分类命中率" in text
    assert "分歧条目清单" in text
    assert "人工标注" in text and str(fixture["seed"]) in text


def test_annotated_compare_report_contains_sections(db, tmp_path):
    """对照报告含分类命中率与分歧条目清单（Task 26 proof）。

    报告在 tmp_path 现场生成，测试自包含：发布前清理删除 reports/ 运行产物不影响验收；
    正式产物仍由 `python -m ultrasound_report_qc --compare --out reports/compare.md` 生成。
    """
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "annotated_200.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    for item in fixture["profile_items"]:
        models.insert_profile_item(db, dict(item, profile_name=fixture["profile_name"]))
    target = compare.write_annotated_report(db, fixture, str(tmp_path / "compare.md"))
    assert target.exists()
    text = target.read_text(encoding="utf-8")
    assert "按 entry_kind 分类命中率" in text
    assert "分歧条目清单" in text
    assert "measure" in text and "organ" in text and "finding" in text