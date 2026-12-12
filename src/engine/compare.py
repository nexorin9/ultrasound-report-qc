"""引擎 ↔ 规则基线对照（可复现命中率）。

回答一个问题：条目→图像映射这一段，**配置驱动的引擎**比院内现行的「拿段首词去序列口径里
逐字搜一遍」多做了什么，以及多出来的部分值多少命中率。

口径（写在这里，避免指标被后人口径漂移）：
- 真值来自 `tests/fixtures/build_compare_samples.py` 写死的人工标注（**不调用引擎**，所以不是自证）；
- 脏行（空白段、不可解析测量值）**不进命中率分母**，只验「不丢条目、错误码显式」；
- 四种判定结果：命中 / 漏映（该映射却 NO_MATCH）/ 错映（映到别的序列）/ 判不出且判对
  （真值就是 NO_MATCH，如复合段首词、未配置器官）；
- 映射命中率 = 命中 / 真值要求映射的段数；缺项归因命中率 = 归因到缺项的段数 / 真值缺项段数。

本轮无模型端点时，对照跑的是**规则引擎路径**（`mapping.rule_decider`）与**纯关键词基线**
（`baseline.keyword_decider`）；模型路径与规则路径共用同一份结构化输出契约
（`mapping.validate_decision`），其 schema 校验与降级由 `tests/test_engine.py` 覆盖，
不在此报告里假装测过模型命中率。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src import errors
from src.engine import baseline, extract, mapping

ENGINE_LABEL = "规则引擎（配置驱动归一 + 缺项归因）"
BASELINE_LABEL = "纯关键词基线（逐字匹配）"

CATEGORY_LABELS = {
    "A": "段首词与序列口径逐字一致",
    "B": "侧位前缀（左肾/双肾）",
    "C": "大小写与前置空白",
    "D": "测量值条目（量词后缀回退）",
    "E": "必查项但包内无对应序列（缺项）",
    "F": "段首词不在院内口径配置内",
    "G": "复合段首词（肝右叶/胆囊颈部）",
    "H": "脏行（空白段 / 不可解析测量值）",
    "I": "超长字段（>4000 字符）",
    "J": "生僻字段首词（骶前/膈上等）",
}


def _decide(conn, decider: Callable, entry: Dict[str, Any],
            instances: List[Dict[str, Any]]) -> Dict[str, Any]:
    """单条判定（不落库、不推进状态）：结构化输出不合规即抛错，由调用方记为分歧。"""
    mapped, confidence, reason = mapping.validate_decision(decider(conn, entry, instances), entry, instances)
    return {"mapped": mapped, "confidence": confidence, "basis": reason,
            "missing": mapping.is_missing_attribution(mapped, reason)}


def report_text(fixture: Dict[str, Any]) -> str:
    """样例集 → 报告原文（段间用「；」，与测试装配写库时同一口径）。"""
    return "；".join(s["segment"] for s in fixture["segments"])


def segment_entries(conn, fixture: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    """样例集 → 段起点 text_offset → 该段首条目（对照只判段首那条，征象条目随段归属）。

    条目切分走产品主路径 `extract.split_report`（段首 organ / measure / finding 都在段起点），
    脏行不产出条目，因此「丢条目」在本对照里只可能来自切分丢失，属可核对的缺陷而非口径差异。
    """
    entries, _rejected = extract.split_report(conn, fixture["accession"], fixture["report_version_id"],
                                             report_text(fixture))
    out: Dict[int, Dict[str, Any]] = {}
    for entry in sorted(entries, key=lambda e: e["text_offset"]):
        out.setdefault(entry["text_offset"], entry)
    return out


def decide_all(conn, fixture: Dict[str, Any], decider: Callable,
               instances: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """逐段首条目判定：键为段起点 text_offset（与 extract 落库的段起点一致）。"""
    out: Dict[int, Dict[str, Any]] = {}
    for offset, entry in segment_entries(conn, fixture).items():
        try:
            out[offset] = _decide(conn, decider, entry, instances)
        except errors.StoreError as exc:
            out[offset] = {"mapped": errors.NO_MATCH, "confidence": 0.0,
                           "basis": f"结构化输出校验失败：{exc.code}", "missing": False,
                           "error_code": exc.code}
    return out


def _verdict(segment: Dict[str, Any], decision: Optional[Dict[str, Any]]) -> str:
    expected = segment["expected_instance"]
    if decision is None:
        return "丢条目"
    mapped = decision["mapped"]
    if expected != errors.NO_MATCH:
        if mapped == expected:
            return "命中"
        return "漏映" if mapped == errors.NO_MATCH else "错映"
    return "判出且判对" if mapped == errors.NO_MATCH else "判出但判错"


def _rate(hit: int, total: int) -> float:
    return round(hit / total, 4) if total else 0.0


def score(fixture: Dict[str, Any], decisions: Dict[int, Dict[str, Any]]) -> Dict[str, Any]:
    """逐段计分 → 总体与分类别指标。"""
    buckets: Dict[str, Dict[str, int]] = {}
    totals = {"命中": 0, "漏映": 0, "错映": 0, "判出且判对": 0, "判出但判错": 0, "丢条目": 0}
    missing_expected = missing_hit = 0
    mapped_expected = 0
    divergences: List[Dict[str, Any]] = []

    for segment in fixture["segments"]:
        if segment.get("dirty"):
            continue
        decision = decisions.get(segment["offset"])
        verdict = _verdict(segment, decision)
        totals[verdict] += 1
        bucket = buckets.setdefault(segment["category"], dict.fromkeys(totals, 0))
        bucket[verdict] += 1
        if segment["expected_instance"] != errors.NO_MATCH:
            mapped_expected += 1
        if segment.get("expected_missing"):
            missing_expected += 1
            if decision and decision["missing"]:
                missing_hit += 1
        if verdict in ("漏映", "错映", "判出但判错", "丢条目"):
            divergences.append({
                "category": segment["category"], "segment": segment["segment"][:40],
                "expected": segment["expected_instance"], "actual": (decision or {}).get("mapped", "-"),
                "basis": (decision or {}).get("basis", "-"),
            })

    scored = sum(totals.values())
    correct = totals["命中"] + totals["判出且判对"]
    return {
        "scored": scored,
        "mapped_expected": mapped_expected,
        "missing_expected": missing_expected,
        "totals": totals,
        "mapping_hit_rate": _rate(totals["命中"], mapped_expected),
        "missing_hit_rate": _rate(missing_hit, missing_expected),
        "missing_hits": missing_hit,
        "overall_accuracy": _rate(correct, scored),
        "by_category": buckets,
        "divergences": divergences,
    }


def run(conn, fixture: Dict[str, Any], deciders: Optional[Dict[str, Tuple[str, Callable]]] = None
        ) -> Dict[str, Any]:
    """引擎 vs 基线在同一脱敏样例集上各跑一遍（只读对照，不写库）。"""
    instances = list(fixture["instances"])
    deciders = deciders or {ENGINE_LABEL: mapping.rule_decider, BASELINE_LABEL: baseline.keyword_decider}
    return {"fixture": fixture,
            "results": {label: score(fixture, decide_all(conn, fixture, decider, instances))
                        for label, decider in deciders.items()}}


def pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(result: Dict[str, Any]) -> str:
    """对照报告（Markdown）：指标表 + 分类别表 + 分歧清单 + 复现命令。"""
    fixture = result["fixture"]
    counts = fixture["counts"]
    engine = result["results"][ENGINE_LABEL]
    base = result["results"][BASELINE_LABEL]

    lines = [
        "# 条目映射命中率对照（引擎 vs 纯关键词基线）",
        "",
        "## 样例集与口径",
        "",
        f"- 脱敏样例集：{counts['segments']} 段（计分 {counts['scored']} 段，脏行 {counts['dirty']} 段不进分母）",
        f"- 真值来源：`tests/fixtures/build_compare_samples.py` 写死的人工标注（不调用引擎，对照不是自证）",
        "- 编号一律 `<EXAMPLE_*>` 占位，不冒充真实检查号 / 患者标识",
        f"- 图像包：{len(fixture['instances'])} 个序列；必查项但包内无序列的器官按缺项计入",
        "- **口径提醒**：本样例集是按机制构造的覆盖集（写法归一 / 缺项 / 复合段首词 / 脏行各成组），"
        "引擎在这些机制上接近满分**不等于**真实报告上的准确率；真实准确率需用院内真实报告（脱敏后）"
        "重跑同一条命令得出。",
        "",
        "两条判定路径：",
        "",
        f"- **{ENGINE_LABEL}**：段首词按院内可编辑口径 `profile_items` 归一 → 与序列口径对照；"
        "测量值按量词后缀回退器官；必查项无对应序列时按缺项归因。",
        f"- **{BASELINE_LABEL}**：段首词与 `series_description` 逐字相等匹配，不归一、不查配置、不做后缀回退，"
        "因此**无法归因缺项**。",
        "",
        "## 总体指标",
        "",
        "| 指标 | " + ENGINE_LABEL + " | " + BASELINE_LABEL + " |",
        "|---|---|---|",
        f"| 映射命中率（命中 / 真值要求映射 {engine['mapped_expected']} 段） | {pct(engine['mapping_hit_rate'])} "
        f"| {pct(base['mapping_hit_rate'])} |",
        f"| 缺项归因命中率（归因 / 真值缺项 {engine['missing_expected']} 段） | {pct(engine['missing_hit_rate'])} "
        f"| {pct(base['missing_hit_rate'])} |",
        f"| 整体正确率（含「该判不出就判不出」{engine['scored']} 段） | {pct(engine['overall_accuracy'])} "
        f"| {pct(base['overall_accuracy'])} |",
        f"| 命中段数 | {engine['totals']['命中']} | {base['totals']['命中']} |",
        f"| 漏映段数 | {engine['totals']['漏映']} | {base['totals']['漏映']} |",
        f"| 错映段数 | {engine['totals']['错映']} | {base['totals']['错映']} |",
        f"| 判出且判对段数 | {engine['totals']['判出且判对']} | {base['totals']['判出且判对']} |",
        f"| 判出但判错段数 | {engine['totals']['判出但判错']} | {base['totals']['判出但判错']} |",
        f"| 丢条目段数 | {engine['totals']['丢条目']} | {base['totals']['丢条目']} |",
        "",
        "## 分类别命中段数",
        "",
        "| 类别 | 段数 | " + ENGINE_LABEL + " | " + BASELINE_LABEL + " |",
        "|---|---|---|---|",
    ]
    for category in sorted(engine["by_category"]):
        segs = sum(engine["by_category"][category].values())
        label = CATEGORY_LABELS.get(category, category)
        lines.append(f"| {category} {label} | {segs} | {engine['by_category'][category]['命中']} "
                     f"| {base['by_category'][category]['命中']} |")

    lines += ["", "## 引擎侧分歧清单", "",
              "下列段是引擎判不到 / 判错的位置，**留给报告医师复核**，不做二次猜测：", ""]
    for item in engine["divergences"][:20]:
        lines.append(f"- `{item['category']}` 「{item['segment']}」→ 期望 {item['expected']}，"
                     f"实际 {item['actual']}（{item['basis']}）")
    if len(engine["divergences"]) > 20:
        lines.append(f"- …… 另有 {len(engine['divergences']) - 20} 条同类分歧")

    lines += ["", "## 复现", "",
              "```bash",
              "python -m ultrasound_report_qc --compare          # 生成 reports/compare.md",
              "python -m pytest tests/test_engine_compare.py -q  # 对照口径的断言",
              "```", ""]
    return "\n".join(lines)


def write_report(conn, fixture: Dict[str, Any], path: str = "reports/compare.md") -> Path:
    """跑对照并落 Markdown 报告；返回产物路径（目录不存在即创建）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_markdown(run(conn, fixture)), encoding="utf-8")
    return target


# ---------------------------------------------------------------- Task 26：人工标注集对照

KIND_LABELS = {"organ": "器官", "finding": "征象", "measure": "测量值"}


def decide_annotated(conn, fixture: Dict[str, Any], decider: Callable,
                     instances: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    """人工标注集逐条判定（只读，不落库）：键为 entry_id，真值来自 fixture 不来自引擎。"""
    instances = list(instances if instances is not None else fixture["instances"])
    out: Dict[str, Dict[str, Any]] = {}
    for entry in sorted(fixture["entries"], key=lambda e: e["entry_id"]):
        row = dict(entry)
        row.setdefault("accession", fixture["accession"])
        row.setdefault("report_version_id", fixture["report_version_id"])
        try:
            mapped, confidence, basis = mapping.validate_decision(decider(conn, row, instances), row, instances)
            out[entry["entry_id"]] = {"mapped": mapped, "confidence": confidence, "basis": basis,
                                      "missing": mapping.is_missing_attribution(mapped, basis)}
        except errors.StoreError as exc:
            out[entry["entry_id"]] = {"mapped": errors.NO_MATCH, "confidence": 0.0,
                                      "basis": f"结构化输出校验失败：{exc.code}", "missing": False,
                                      "error_code": exc.code}
    return out


def _annotated_verdict(entry: Dict[str, Any], decision: Optional[Dict[str, Any]]) -> str:
    if decision is None:
        return "丢条目"
    expected, mapped = entry["expected_instance"], decision["mapped"]
    if entry.get("expected_missing"):
        return "缺项命中" if decision["missing"] else "缺项漏判"
    if expected != errors.NO_MATCH:
        if mapped == expected:
            return "命中"
        return "漏映" if mapped == errors.NO_MATCH else "错映"
    return "判出且判对" if mapped == errors.NO_MATCH else "判出但判错"


def score_annotated(fixture: Dict[str, Any], decisions: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """逐条计分 → 总体、按 entry_kind 分类命中率与分歧条目清单。"""
    verdicts = ("命中", "漏映", "错映", "缺项命中", "缺项漏判", "判出且判对", "判出但判错", "丢条目")
    totals = dict.fromkeys(verdicts, 0)
    by_kind: Dict[str, Dict[str, Any]] = {}
    divergences: List[Dict[str, Any]] = []
    correct = mapped_expected = missing_expected = missing_hits = mapped_hits = 0

    for entry in sorted(fixture["entries"], key=lambda e: e["entry_id"]):
        decision = decisions.get(entry["entry_id"])
        verdict = _annotated_verdict(entry, decision)
        kind = entry["entry_kind"]
        bucket = by_kind.setdefault(kind, {"count": 0, "correct": 0, "hits": 0,
                                           "divergences": 0, "totals": dict.fromkeys(verdicts, 0)})
        bucket["count"] += 1
        bucket["totals"][verdict] += 1
        totals[verdict] += 1
        if entry["expected_instance"] != errors.NO_MATCH:
            mapped_expected += 1
            if verdict == "命中":
                mapped_hits += 1
                bucket["hits"] += 1
        if entry.get("expected_missing"):
            missing_expected += 1
            if verdict == "缺项命中":
                missing_hits += 1
        if verdict in ("命中", "判出且判对", "缺项命中"):
            correct += 1
            bucket["correct"] += 1
        if verdict not in ("命中", "判出且判对", "缺项命中"):
            bucket["divergences"] += 1
            divergences.append({
                "entry_id": entry["entry_id"], "entry_kind": kind, "segment": entry["entry_text"],
                "expected": entry["expected_instance"], "actual": (decision or {}).get("mapped", "-"),
                "verdict": verdict, "basis": (decision or {}).get("basis", "-"),
            })

    scored = sum(totals.values())
    for bucket in by_kind.values():
        bucket["accuracy"] = _rate(bucket["correct"], bucket["count"])
    return {
        "scored": scored,
        "correct": correct,
        "overall_accuracy": _rate(correct, scored),
        "mapping_hit_rate": _rate(mapped_hits, mapped_expected),
        "mapped_expected": mapped_expected,
        "missing_hit_rate": _rate(missing_hits, missing_expected),
        "missing_expected": missing_expected,
        "totals": totals,
        "by_entry_kind": by_kind,
        "divergences": divergences,
    }


def run_annotated(conn, fixture: Dict[str, Any]) -> Dict[str, Any]:
    """引擎 vs 纯关键词基线在同一人工标注集上各跑一遍（只读对照，不写库）。"""
    instances = list(fixture["instances"])
    return {"fixture": fixture,
            "results": {
                label: score_annotated(fixture, decide_annotated(conn, fixture, decider, instances))
                for label, decider in ((ENGINE_LABEL, mapping.rule_decider),
                                       (BASELINE_LABEL, baseline.keyword_decider))
            }}


def render_annotated_markdown(result: Dict[str, Any]) -> str:
    """人工标注集对照报告：总体指标 + 按 entry_kind 命中率 + 分歧清单（固定顺序，可复现）。"""
    fixture = result["fixture"]
    counts = fixture["counts"]
    engine = result["results"][ENGINE_LABEL]
    base = result["results"][BASELINE_LABEL]
    lines = [
        "# 条目映射命中率对照（人工标注集 ≥200 条）",
        "",
        "## 样例集与口径",
        "",
        f"- 人工标注 {counts['entries']} 条（器官 {counts['by_entry_kind']['organ']} / "
        f"征象 {counts['by_entry_kind']['finding']} / 测量值 {counts['by_entry_kind']['measure']}）",
        f"- 固定种子：{fixture['seed']}；真值写死在 `tests/fixtures/annotated_200.json`，不调用引擎（不是自证）",
        "- 编号一律 `<EXAMPLE_*>` 占位，不冒充真实检查号 / 患者标识",
        f"- 真值要求映射 {counts['expected_mapping']} 条、缺项 {counts['expected_missing']} 条、"
        f"应判不出 {counts['expected_abstain']} 条",
        "",
        "两条判定路径：",
        "",
        f"- **{ENGINE_LABEL}**：院内口径归一 + 测量值后缀回退 + 必查项缺项归因。",
        f"- **{BASELINE_LABEL}**：段首词与序列口径逐字相等匹配，不归一、不查配置、不做后缀回退。",
        "",
        "## 总体指标",
        "",
        "| 指标 | " + ENGINE_LABEL + " | " + BASELINE_LABEL + " |",
        "|---|---|---|",
        f"| 映射命中率（命中 / {engine['mapped_expected']}） | {pct(engine['mapping_hit_rate'])} "
        f"| {pct(base['mapping_hit_rate'])} |",
        f"| 缺项归因命中率（归因 / {engine['missing_expected']}） | {pct(engine['missing_hit_rate'])} "
        f"| {pct(base['missing_hit_rate'])} |",
        f"| 整体正确率（含「该判不出就判不出」{engine['scored']} 条） | {pct(engine['overall_accuracy'])} "
        f"| {pct(base['overall_accuracy'])} |",
        f"| 正确条目数 | {engine['correct']} | {base['correct']} |",
        f"| 分歧条目数 | {len(engine['divergences'])} | {len(base['divergences'])} |",
        "",
        "## 按 entry_kind 分类命中率",
        "",
        "| entry_kind | 条目数 | 引擎正确数 | 引擎准确率 | 基线正确数 | 基线准确率 |",
        "|---|---|---|---|---|---|",
    ]
    for kind in sorted(engine["by_entry_kind"]):
        eng = engine["by_entry_kind"][kind]
        bas = base["by_entry_kind"][kind]
        label = f"{kind}（{KIND_LABELS.get(kind, kind)}）"
        lines.append(f"| {label} | {eng['count']} | {eng['correct']} | {pct(eng['accuracy'])} "
                     f"| {bas['correct']} | {pct(bas['accuracy'])} |")

    lines += ["", "## 引擎侧分歧条目清单", "",
              "下列条目是引擎判不到 / 判错的位置，留给报告医师复核，不做二次猜测：", ""]
    for item in engine["divergences"][:20]:
        lines.append(f"- `{item['entry_id']}` `{item['entry_kind']}` 「{item['segment']}」"
                     f"→ 期望 {item['expected']}，实际 {item['actual']}"
                     f"（{item['verdict']}：{item['basis']}）")
    if len(engine["divergences"]) > 20:
        lines.append(f"- …… 另有 {len(engine['divergences']) - 20} 条同类分歧")

    lines += ["", "## 复现", "",
              "```bash",
              "python -m pytest tests/test_engine_compare.py -q  # 含两次运行字节一致性断言",
              "```", ""]
    return "\n".join(lines)


def write_annotated_report(conn, fixture: Dict[str, Any], path: str = "reports/compare.md") -> Path:
    """跑人工标注集对照并写 Markdown（固定顺序与精度，两次运行字节一致）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_annotated_markdown(run_annotated(conn, fixture)), encoding="utf-8")
    return target
