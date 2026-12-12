"""条目 → 图像实例映射（M3 引擎 · 主路径第二段）。

口径（与 spec.md「工作闭环验收故事」一致）：
- 每条条目输出一条可核对记录：判定来源（model / rule）、置信、依据，映射不到写 NO_MATCH。
- **结构化输出校验失败即显式报错**：不写库、不推进状态（对应源侧 pydantic `args_schema` 与
  失败时显式 `analysis_status: "failed"`，不返回半成品）。校验失败时若调用方注入规则守门
  （`rule_gate`，对应 `gateway.degrade_to_rule`），守门结果单独落一条 `decision_source='rule'`
  记录并把条目标「未判定」——那是标记，不是业务推进。
- **低置信只标「待确认」**：引擎不写确认记录、不自动写回；`can_writeback` 只作为守门条件，
  真正的写回必须由报告医师的确认动作触发。

`rule_decider` 保持三元组返回（模型网关降级时直接调用），`run_exam` 保持位置参数（事件监听调用点）。
"""

from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src import errors
from src.engine import extract, schema
from src.rules import gate
from src.state import models

TOOL_NAME = "entry_instance_mapping"
GATE_NAME = "rule_gate_fallback"

RULE_CONFIDENCE = 0.6
NO_MATCH_CONFIDENCE = 0.0

# 低于此置信只标「待确认」，不得自动写回（引擎侧不写 confirmations）。
LOW_CONFIDENCE = 0.5

# 测量值条目归因器官时去掉的量词后缀（如「肝径」→「肝」）：只去写法后缀，不猜器官。
MEASURE_STEM_SUFFIXES = ("径", "大小", "厚", "长", "宽", "直径")

# 缺项归因的判定依据必须同时写明这两点（必查项 + 包内无对应序列），对照与报告据此核对。
MISSING_BASIS_TOKENS = ("必查项", "缺项")


@dataclass
class MappingResult:
    """一条条目的判定记录（逐条可核对）。"""

    tool_call_id: str
    timestamp: str
    name: str
    args: str
    content: str
    entry_id: str
    accession: str
    report_version_id: str
    mapped_instance_uid: str          # 或字面量 NO_MATCH
    decision_source: str              # model / rule
    confidence: float
    basis: str
    needs_confirm: bool = True        # 低置信或校验失败 → 只标待确认
    error_code: Optional[str] = None  # 结构化输出校验失败时非空
    persisted: bool = False           # 校验失败且无守门时未写库

    def to_dict(self) -> dict:
        return asdict(self)


def organ_of(conn, entry_row: Dict[str, object], terms: Optional[Dict[str, str]] = None) -> Optional[str]:
    """条目 → 器官口径（来自院内可编辑配置 profile_items）。

    归一写法（侧位前缀、大小写、空白）后仍对不上配置的不猜：
    organ 条目按原文口径返回，其余条目按段首词、再去测量值后缀逐级回退。
    """
    text = str(entry_row.get("entry_text") or "").strip()
    if not text:
        return None
    terms = terms if terms is not None else extract.organ_terms(conn)
    head = extract.head_term(text)
    organ = terms.get(extract.normalize_term(text)) or terms.get(extract.normalize_term(head))
    if organ:
        return organ
    if entry_row.get("entry_kind") == "organ":
        return text
    for suffix in MEASURE_STEM_SUFFIXES:
        if head.endswith(suffix) and len(head) > len(suffix):
            return terms.get(extract.normalize_term(head[: -len(suffix)]))
    return None


def validate_decision(decision, entry_row: Dict[str, object],
                      instances: List[Dict[str, object]]) -> Tuple[str, float, str]:
    """结构化输出校验：接受 dict（模型结构化输出）或 (uid, confidence, basis) 三元组（确定性规则）。

    任一项不合规范即 `StoreError(SCHEMA_INVALID)`：调用方据此不写库、不推进状态。
    编号只认候选内的 instance_uid 或字面量 NO_MATCH，不猜候选之外的编号。
    """
    if isinstance(decision, dict):
        entry_id = str(decision.get("entry_id") or "").strip()
        mapped = str(decision.get("mapped_instance_uid") or "").strip()
        confidence = decision.get("confidence")
        basis = str(decision.get("basis") or "").strip()
    elif isinstance(decision, (tuple, list)) and len(decision) == 3:
        mapped, confidence, basis = decision
        mapped, basis = str(mapped or "").strip(), str(basis or "").strip()
        entry_id = str(entry_row.get("entry_id") or "")
    else:
        raise errors.StoreError(errors.SCHEMA_INVALID, f"判定结果不是结构化输出：{decision!r}")

    if entry_id != str(entry_row.get("entry_id") or ""):
        raise errors.StoreError(
            errors.SCHEMA_INVALID, f"判定条目与输入条目不一致：{entry_id} ≠ {entry_row.get('entry_id')}"
        )
    if not mapped:
        raise errors.StoreError(errors.SCHEMA_INVALID, "mapped_instance_uid 为空")
    candidates = {str(i.get("instance_uid") or "") for i in instances}
    if mapped != errors.NO_MATCH and mapped not in candidates:
        raise errors.StoreError(errors.SCHEMA_INVALID, f"编号不在候选内（不猜候选之外的编号）：{mapped}")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise errors.StoreError(errors.SCHEMA_INVALID, f"confidence 不是数值：{confidence!r}")
    if not 0.0 <= float(confidence) <= 1.0:
        raise errors.StoreError(errors.SCHEMA_INVALID, f"confidence 越界 0–1：{confidence}")
    if not basis:
        raise errors.StoreError(errors.SCHEMA_INVALID, "判定依据为空（无法核对）")
    return mapped, float(confidence), basis


def can_writeback(record: MappingResult) -> bool:
    """写回守门：校验失败的记录与低置信记录都不得自动写回，只能等报告医师确认。"""
    return not record.error_code and record.confidence >= LOW_CONFIDENCE


def is_missing_attribution(mapped: str, basis: str) -> bool:
    """缺项归因信号：映射为 NO_MATCH 且依据同时写明「必查项」与「缺项」。

    对照报告与人工复核据此判断某条 NO_MATCH 究竟是「判不出」还是「归因到缺项」——
    依据里不写清楚就当没归因，不给「沉默的缺项」留模糊空间。
    """
    return mapped == errors.NO_MATCH and all(tok in str(basis or "") for tok in MISSING_BASIS_TOKENS)


def rule_decider(conn, entry_row: Dict[str, object],
                 instances: List[Dict[str, object]]) -> Tuple[str, float, str]:
    """确定性规则基线判定：段首词归入口径后与序列口径对照，归不进或无对应序列写 NO_MATCH。

    返回 (mapped_instance_uid, confidence, basis)；缺项（配置要求但包内无对应序列）在依据里写明。
    """
    organ = organ_of(conn, entry_row)
    if not organ:
        return errors.NO_MATCH, NO_MATCH_CONFIDENCE, "段首词无法归入口径（不猜）"

    exact = [i for i in instances if str(i.get("series_description") or "").strip() == organ]
    if exact:
        return str(exact[0]["instance_uid"]), RULE_CONFIDENCE, f"段首词归入口径「{organ}」，与序列口径逐字一致"

    required = models.query(
        conn, "SELECT profile_item FROM profile_items WHERE organ = ? AND required = 1", (organ,)
    )
    if required:
        # 规则守门（Task 8）：图像包数量与院内切面清单对不上时，缺项归因的前提就不成立 ——
        # 只说「口径待确认」，把判断留给报告医师。依据里不写「缺项」，
        # is_missing_attribution 因此为 False，页面不会把它标成缺项。
        if not gate.missing_attribution_allowed(conn, entry_row.get("accession")):
            return errors.NO_MATCH, NO_MATCH_CONFIDENCE, (
                f"口径「{organ}」为必查项，但图像包数量与切面清单条目数不符："
                f"暂不判定（守门告警 {errors.PROFILE_COUNT_MISMATCH}）"
            )
        return errors.NO_MATCH, NO_MATCH_CONFIDENCE, f"口径「{organ}」为必查项，包内无对应序列（缺项）"
    return errors.NO_MATCH, NO_MATCH_CONFIDENCE, f"口径「{organ}」无对应序列"


def _mark_pending(conn, entry_id: str, current_status: str, target: str = "待确认") -> None:
    """只允许 待对照 → target（标记，不是业务推进）；已确认 / 已回写 不被覆盖。"""
    if current_status == "待对照":
        conn.execute("UPDATE report_entries SET status = ? WHERE entry_id = ?", (target, entry_id))
        conn.commit()


def _write_record(conn, tool_call_id: str, entry_row: Dict[str, object], name: str,
                 args: str, mapped: str, source: str, confidence: float, basis: str) -> None:
    existing = models.query(conn, "SELECT * FROM tool_calls WHERE tool_call_id = ?", (tool_call_id,))
    if existing:
        return
    conn.execute(
        "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
        "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tool_call_id, entry_row["accession"], entry_row["report_version_id"], entry_row["entry_id"],
         name, args, f"{entry_row['entry_id']} -> {mapped} ({basis})", mapped, source, confidence,
         basis, models.now_iso()),
    )
    conn.commit()


def run_exam(conn, accession: str, report_version_id: str, study_uid: str,
             decider: Callable = rule_decider, rule_gate: Optional[Callable] = None,
             decision_source: Optional[str] = None) -> List[MappingResult]:
    """一条检查的条目逐条判定并落记录（幂等键 = 检查号 + 报告版本 + 条目 id）。

    - 已有记录（重放）：直接返回既有记录，不重复写、不重复推进状态。
    - 结构化输出校验失败：不写库、不推进状态；注入 `rule_gate` 时守门结果另落一条 rule 记录，
      条目只标「未判定」。
    - 正常判定：落记录 + 只把「待对照」标成「待确认」；低置信只标待确认，不写确认记录。
    """
    entries = models.query(
        conn,
        "SELECT * FROM report_entries WHERE accession = ? AND report_version_id = ? ORDER BY text_offset",
        (accession, report_version_id),
    )
    instances = models.query(conn, "SELECT * FROM image_instances WHERE study_uid = ? ORDER BY instance_uid",
                             (study_uid,))
    source = decision_source or getattr(decider, "decision_source", "rule")
    results: List[MappingResult] = []

    for entry in entries:
        tool_call_id = models.idempotency_key(accession, report_version_id, entry["entry_id"])
        existing = models.query(conn, "SELECT * FROM tool_calls WHERE tool_call_id = ?", (tool_call_id,))
        if existing:
            row = existing[0]
            results.append(MappingResult(
                tool_call_id=tool_call_id, timestamp=row["timestamp"], name=row["name"],
                args=row["args"], content=row["content"], entry_id=entry["entry_id"],
                accession=accession, report_version_id=report_version_id,
                mapped_instance_uid=row["mapped_instance_uid"], decision_source=row["decision_source"],
                confidence=float(row["confidence"]), basis=row["basis"],
                needs_confirm=float(row["confidence"]) < LOW_CONFIDENCE, persisted=True,
            ))
            continue

        args = json.dumps({"entry_id": entry["entry_id"], "study_uid": study_uid}, ensure_ascii=False)
        try:
            mapped, confidence, basis = validate_decision(decider(conn, entry, instances), entry, instances)
        except errors.StoreError as exc:
            if rule_gate is None:
                # 校验失败：不写库、不推进状态，只把失败本身记成可核对结果
                results.append(MappingResult(
                    tool_call_id=tool_call_id, timestamp=models.now_iso(), name=TOOL_NAME,
                    args=args, content=f"{entry['entry_id']} -> 校验失败（{exc.code}）",
                    entry_id=entry["entry_id"], accession=accession, report_version_id=report_version_id,
                    mapped_instance_uid=errors.NO_MATCH, decision_source=source,
                    confidence=NO_MATCH_CONFIDENCE, basis=f"结构化输出校验失败：{exc.detail}",
                    needs_confirm=True, error_code=exc.code, persisted=False,
                ))
                continue
            mapped, confidence, basis = rule_gate(conn, entry, instances, exc.code)
            _write_record(conn, tool_call_id, entry, GATE_NAME, args, mapped, "rule", confidence, basis)
            _mark_pending(conn, entry["entry_id"], entry["status"], target="未判定")
            results.append(MappingResult(
                tool_call_id=tool_call_id, timestamp=models.now_iso(), name=GATE_NAME,
                args=args, content=f"{entry['entry_id']} -> {mapped} ({basis})",
                entry_id=entry["entry_id"], accession=accession, report_version_id=report_version_id,
                mapped_instance_uid=mapped, decision_source="rule", confidence=confidence, basis=basis,
                needs_confirm=True, error_code=exc.code, persisted=True,
            ))
            continue

        _write_record(conn, tool_call_id, entry, TOOL_NAME, args, mapped, source, confidence, basis)
        _mark_pending(conn, entry["entry_id"], entry["status"])
        results.append(MappingResult(
            tool_call_id=tool_call_id, timestamp=models.now_iso(), name=TOOL_NAME,
            args=args, content=f"{entry['entry_id']} -> {mapped} ({basis})",
            entry_id=entry["entry_id"], accession=accession, report_version_id=report_version_id,
            mapped_instance_uid=mapped, decision_source=source, confidence=confidence, basis=basis,
            needs_confirm=confidence < LOW_CONFIDENCE, persisted=True,
        ))

    return results


# ---------------------------------------------------------------- Task 24：映射依据与幻觉 UID 拒绝

STRICT_EXPORT_COLUMNS = ("entry_id", "accession", "status", "mapped_instance_uid", "decision_source",
                         "confidence", "evidence", "text_offset", "error_code", "persisted")


@dataclass
class StrictDecisionResult:
    """严格校验路径的逐条结果：未判定只在结果/导出中标记，不写业务表、不推进状态。"""

    entry_id: str
    accession: str
    status: str                       # 未判定 / 待确认
    mapped_instance_uid: str = errors.NO_MATCH
    decision_source: str = "model"
    confidence: float = 0.0
    evidence: str = ""
    text_offset: int = 0
    error_code: Optional[str] = None
    persisted: bool = False
    tool_call_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def package_instance_uids(conn, accession: str) -> set:
    """当前 accession 的图像包内 UID 全集（权威口径来自 image_packages ↔ image_instances）。"""
    rows = models.query(
        conn,
        "SELECT i.instance_uid FROM image_instances i "
        "JOIN image_packages p ON p.study_uid = i.study_uid WHERE p.accession = ?",
        (accession,),
    )
    return {str(row["instance_uid"]) for row in rows}


def evidence_has_reference(evidence: Any, entry_text: Any,
                           instances: Sequence[Dict[str, object]]) -> bool:
    """依据必须引用条目原文片段或元数据字段（序列口径），不写空话。"""
    text = str(evidence or "").strip()
    if not text:
        return False
    source = str(entry_text or "")
    if source and any(source[i:i + 2] in text for i in range(len(source) - 1)):
        return True
    for inst in instances:
        description = str(inst.get("series_description") or "").strip()
        if description and description in text:
            return True
    return False


def _strict_payload(decision: Any, entry: Dict[str, object], source: str) -> Dict[str, Any]:
    """规则三元组 / 结构化 dict → Task 22 结构化输出 dict。"""
    if isinstance(decision, dict):
        payload = dict(decision)
    elif isinstance(decision, (tuple, list)) and len(decision) == 3:
        uid, confidence, evidence = decision
        payload = {"entry_id": entry["entry_id"], "mapped_instance_uid": uid,
                   "confidence": confidence, "evidence": evidence}
    else:
        raise errors.StoreError(errors.SCHEMA_INVALID, f"判定结果不是结构化输出：{decision!r}")
    payload.setdefault("entry_id", entry["entry_id"])
    payload.setdefault("decision_source", source)
    payload.setdefault("text_offset", entry["text_offset"])
    return payload


def run_exam_strict(conn, accession: str, report_version_id: str, study_uid: str,
                    decider: Callable, decision_source: str = "model") -> List[StrictDecisionResult]:
    """严格映射：先校验 UID 属于当前 accession 的图像包 + evidence 必填，再落运行记录。

    - 越界 UID → `HALLUCINATED_UID`，不写库、不推进状态；
    - evidence 缺失 / 不引用原文或元数据 → `SCHEMA_INVALID`，标未判定；
    - 已判定条目（已有映射运行记录）按幂等键跳过，不重复写。
    """
    entries = models.query(
        conn,
        "SELECT * FROM report_entries WHERE accession = ? AND report_version_id = ? ORDER BY text_offset",
        (accession, report_version_id),
    )
    instances = models.query(conn, "SELECT * FROM image_instances WHERE study_uid = ? ORDER BY instance_uid",
                             (study_uid,))
    report = models.query(conn, "SELECT report_text FROM report_versions WHERE report_version_id = ?",
                          (report_version_id,))
    report_text = report[0]["report_text"] if report else ""
    allowed = package_instance_uids(conn, accession)
    source = decision_source or getattr(decider, "decision_source", "model")
    results: List[StrictDecisionResult] = []

    for entry in entries:
        key = models.idempotency_key(accession, report_version_id, entry["entry_id"])
        existing = models.query(conn, "SELECT * FROM tool_calls WHERE tool_call_id = ?", (key,))
        if existing:
            row = existing[0]
            results.append(StrictDecisionResult(
                entry_id=entry["entry_id"], accession=accession, status="待确认",
                mapped_instance_uid=row["mapped_instance_uid"], decision_source=row["decision_source"],
                confidence=float(row["confidence"]), evidence=row["basis"],
                text_offset=int(entry["text_offset"]), persisted=True, tool_call_id=key,
            ))
            continue

        payload: Dict[str, Any] = {}
        try:
            payload = _strict_payload(decider(conn, entry, instances), entry, source)
            check = schema.validate(payload, entry, report_text, allowed_uids=allowed)
            if check.ok and not evidence_has_reference(payload.get("evidence"), entry["entry_text"], instances):
                check = schema.DecisionCheck(False, None, errors.SCHEMA_INVALID,
                                             "evidence 未引用条目原文或元数据字段", entry["entry_id"])
        except errors.StoreError as exc:
            check = schema.DecisionCheck(False, None, exc.code, exc.detail, entry["entry_id"])

        if not check.ok:
            results.append(StrictDecisionResult(
                entry_id=entry["entry_id"], accession=accession, status="未判定",
                mapped_instance_uid=str(payload.get("mapped_instance_uid") or errors.NO_MATCH),
                decision_source=str(payload.get("decision_source") or source),
                confidence=float(payload.get("confidence") or 0.0), evidence=str(payload.get("evidence") or ""),
                text_offset=int(payload.get("text_offset") or entry["text_offset"]),
                error_code=check.error_code, tool_call_id=key,
            ))
            continue

        _status, tool_call_id = schema.persist_decision(conn, entry, check.decision)
        _mark_pending(conn, entry["entry_id"], entry["status"])
        results.append(StrictDecisionResult(
            entry_id=entry["entry_id"], accession=accession, status="待确认",
            mapped_instance_uid=check.decision.mapped_instance_uid,
            decision_source=check.decision.decision_source, confidence=check.decision.confidence,
            evidence=check.decision.evidence, text_offset=check.decision.text_offset,
            persisted=True, tool_call_id=tool_call_id,
        ))
    return results


def undetermined_decisions(results: Sequence[StrictDecisionResult]) -> List[Dict[str, Any]]:
    """只取未判定条目（导出中显式标出，不是静默丢条目）。"""
    return [r.to_dict() for r in results if r.status == "未判定"]


def export_strict_csv(results: Sequence[StrictDecisionResult], path: str) -> Path:
    """严格映射结果导出 CSV（状态列含「未判定」，逐条可核对失败原因）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted((r.to_dict() for r in results), key=lambda r: r["entry_id"])
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(STRICT_EXPORT_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in STRICT_EXPORT_COLUMNS})
    return target
