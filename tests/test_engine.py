"""条目抽取与映射引擎验收（Task 7 · M3 核心差异化模块）。

验收点（对应 task.json 步骤）：
- 条目切分：三类 entry_kind（organ / finding / measure）齐出，每条带 text_offset 可回核原文；
- 真实规模：脱敏样例集约 200–500 条样例条目跑完，给出可度量命中率；
- 结构化输出不合规 → **不写库、不推进状态**；注入规则守门时另落一条 rule 记录并只标「未判定」；
- 低置信 → 只标「待确认」，不写确认记录、不自动写回；
- 脏数据（生僻字 / GBK 与 UTF-8 混编 / 超长字段 / 空值脏行）不导致条目丢失，错误码显式。

真值来自 `tests/fixtures/build_compare_samples.py` 写死的人工标注（不调用引擎 → 不是自证）。
测试库走 conftest 的 `db` fixture（DB_PATH → tmp_path），不连任何真实生产库。
"""

import helpers
import pytest

from src import errors
from src.engine import compare, extract, mapping
from src.state import models

LONG_TAIL = "致密" * 2050   # 4100 字符 > 4000：超长字段不截断
RARE_TERMS = ("骶前", "膈上", "腘窝", "胼胝")


@pytest.fixture()
def sample(db):
    """脱敏样例集落库后的连接：检查 / 报告版本 / 图像包 / 序列 / 院内口径配置。"""
    fixture = helpers.load_fixture()
    helpers.setup_from_fixture(db, fixture)
    return fixture


def _split(conn, fixture, raw=None):
    text = compare.report_text(fixture) if raw is None else raw
    return extract.split_report(conn, fixture["accession"], fixture["report_version_id"], text)


def test_three_entry_kinds_with_offsets(db, sample):
    """三类 entry_kind 齐出，且每条的 text_offset 能回核到报告原文对应位置。"""
    entries, _rejected = _split(db, sample)
    kinds = {e["entry_kind"] for e in entries}
    assert kinds == {"organ", "finding", "measure"}

    text = compare.report_text(sample)
    for entry in entries[:50]:
        offset = entry["text_offset"]
        assert 0 <= offset < len(text), entry
        assert entry["entry_text"][0] == text[offset], entry

    organ = next(e for e in entries if e["entry_kind"] == "organ")
    measure = next(e for e in entries if e["entry_kind"] == "measure")
    assert organ["entry_id"].endswith(f"{organ['text_offset']:06d}")
    assert measure["measure_value"] is not None and measure["unit"] in extract.MEASURE_UNITS


def test_real_scale_entries_and_hit_rate(db, sample):
    """真实规模输入：样例条目落在 200–500 条落库，并给出可度量映射命中率。"""
    entries, rejected = _split(db, sample)
    assert 200 <= len(entries) <= 500, len(entries)

    summary = extract.persist(db, sample["accession"], sample["report_version_id"], entries, rejected,
                              report_text_len=len(compare.report_text(sample)))
    assert summary["entries"] == len(entries)
    assert models.query(db, "SELECT COUNT(*) AS n FROM report_entries")[0]["n"] == len(entries)

    instances = models.query(db, "SELECT * FROM image_instances WHERE study_uid = ? ORDER BY instance_uid",
                             (sample["study_uid"],))
    hit = miss = 0
    for entry in entries:
        if entry["entry_kind"] != "organ":
            continue
        mapped, _conf, _basis = mapping.validate_decision(
            mapping.rule_decider(db, entry, instances), entry, instances)
        if mapped == errors.NO_MATCH:
            miss += 1
        else:
            hit += 1
    # 分母只算 organ 条目（段首词已归入院内口径的那些）；段级命中率口径见 tests/test_engine_compare.py
    assert 0 < hit <= sample["counts"]["expected_engine_hits"]
    assert hit / (hit + miss) >= 0.8


def test_dirty_rows_explicit_codes_keep_good_entries(db, sample):
    """空段与不可解析测量值进 rejected（错误码显式），其余条目一条不少。"""
    entries, rejected = _split(db, sample)
    codes = {r["reason_code"] for r in rejected}
    assert codes == {errors.EMPTY_FIELD, errors.INVALID_MEASURE}
    assert len(rejected) == sample["counts"]["dirty"]

    good = [s for s in sample["segments"] if not s["dirty"]]
    assert len(entries) >= len(good)


def test_rare_terms_are_kept_not_dropped(db, sample):
    """生僻段首词（骶前 / 膈上 等）不被丢弃：原样保留为 finding 条目，不改写。"""
    entries, _rejected = _split(db, sample)
    texts = {e["entry_text"] for e in entries}
    rare = [s for s in sample["segments"] if s["category"] == "J"]
    assert rare
    for segment in rare:
        assert segment["segment"] in texts, segment
    assert any(term in text for text in texts for term in RARE_TERMS)


def test_overlong_field_not_truncated(db, sample):
    """超长字段（>4000 字符）不截断：条目原文与原文字数一致。"""
    entries, _rejected = _split(db, sample)
    long_segments = [s for s in sample["segments"] if s["category"] == "I"]
    assert long_segments and len(long_segments[0]["segment"]) > 4000
    assert LONG_TAIL in {e["entry_text"] for e in entries}
    assert max(len(e["entry_text"]) for e in entries) > 4000


def test_gbk_utf8_mixed_bytes_keep_decodable_segments(db, sample):
    """GBK 与 UTF-8 混编：整体不可判定 → 按字节逐段回退，能解的段仍出条目。"""
    raw = "肝：外形正常".encode("utf-8") + "；".encode("gbk") + "脾厚 3.5 cm".encode("gbk")
    _text, _enc, lossy = models.decode_text(raw)
    assert lossy, "混编样例应判为整体不可判定"

    entries, rejected = _split(db, sample, raw=raw)
    assert [e["entry_text"] for e in entries] == ["肝", "外形正常", "脾厚 3.5 cm"]
    assert rejected == []


def test_undecodable_bytes_explicit_code(db, sample):
    """两码都解不出的字节：不猜、不静默丢字段，显式记 DECODE_FAILED。"""
    entries, rejected = _split(db, sample, raw=b"\xff\xfe\xfa " + "肝".encode("utf-8") + b" \xff\xff")
    assert entries == []
    assert {r["reason_code"] for r in rejected} == {errors.DECODE_FAILED}
    assert models.entity_counts(db)["rejected_rows"] == 0


def _bad_decider(db, entry, instances):
    """结构不合规：编号不在候选内（模型幻觉到候选之外的典型形态）。"""
    return {"entry_id": entry["entry_id"], "mapped_instance_uid": "<EXAMPLE_INSTANCE_NOT_IN_PACKAGE>",
            "confidence": 0.9, "basis": "编造编号"}


def _gate(db, entry, instances, code):
    """规则守门：照常给一个判定，来源标 rule。"""
    return errors.NO_MATCH, 0.0, f"守门降级：{code}"


def test_invalid_schema_writes_nothing_and_keeps_status(db):
    """结构化输出校验失败：不写库、不推进状态（源侧显式 failed 的本地等价）。"""
    ctx = helpers.seed_minimal(db)
    before = models.entity_counts(db)["tool_calls"]
    results = mapping.run_exam(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"],
                               decider=_bad_decider)
    assert [r.error_code for r in results] == [errors.SCHEMA_INVALID] * len(ctx["entry_ids"])
    assert all(not r.persisted for r in results)
    assert models.entity_counts(db)["tool_calls"] == before
    for entry_id in ctx["entry_ids"]:
        assert helpers.entry_by_id(db, entry_id)["status"] == "待对照"


def test_rule_gate_writes_separate_rule_record(db):
    """注入规则守门时：守门结果单独落一条 decision_source='rule' 记录，条目只标「未判定」。"""
    ctx = helpers.seed_minimal(db)
    results = mapping.run_exam(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"],
                               decider=_bad_decider, rule_gate=_gate)
    rows = models.query(db, "SELECT * FROM tool_calls ORDER BY entry_id")
    assert len(rows) == len(ctx["entry_ids"])
    assert {r["name"] for r in rows} == {mapping.GATE_NAME}
    assert {r["decision_source"] for r in rows} == {"rule"}
    assert {helpers.entry_by_id(db, eid)["status"] for eid in ctx["entry_ids"]} == {"未判定"}
    assert all(r.error_code == errors.SCHEMA_INVALID and r.persisted for r in results)


def _low_confidence_decider(db, entry, instances):
    return errors.NO_MATCH, 0.4, "把握不大，等报告医师复核"


def test_low_confidence_marks_pending_without_confirmation(db):
    """低置信（<0.5）只标「待确认」，不写确认记录、不自动写回。"""
    ctx = helpers.seed_minimal(db)
    results = mapping.run_exam(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"],
                               decider=_low_confidence_decider, decision_source="model")
    assert all(r.needs_confirm and not mapping.can_writeback(r) for r in results)
    assert models.entity_counts(db)["confirmations"] == 0
    assert {helpers.entry_by_id(db, eid)["status"] for eid in ctx["entry_ids"]} == {"待确认"}


def test_idempotent_replay_does_not_duplicate(db):
    """重放同一批条目：幂等键命中不重复写、不重复推进状态。"""
    ctx = helpers.seed_minimal(db)
    first = mapping.run_exam(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"])
    count = models.entity_counts(db)["tool_calls"]
    second = mapping.run_exam(db, ctx["accession"], ctx["report_version_id"], ctx["study_uid"])
    assert models.entity_counts(db)["tool_calls"] == count
    assert [r.mapped_instance_uid for r in first] == [r.mapped_instance_uid for r in second]