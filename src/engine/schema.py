"""结构化输出字段规范与校验失败降级（M3 核心 · Task 22）。

字段规范（对应源侧 pydantic `args_schema`）：

- `entry_id`：与输入条目逐字一致；
- `mapped_instance_uid`：候选内 UID 或字面量 `NO_MATCH`；
- `decision_source`：`model` / `rule`；
- `confidence`：0–1 浮点数（1.5 这类越界值必须拒绝）；
- `evidence`：必填判定依据（引用原文或元数据字段）；
- `text_offset`：条目在报告原文中的起始位置。

口径：

- **校验失败即未判定**：不写业务表、不写确认记录、不推进状态；失败原因进 `rejected_rows`
  （source_table='structured_decision'），可逐行导出。
- **回核**：`text_offset` 必须与报告原文切片一致；越界或切片不符记 `TEXT_OFFSET_MISMATCH`，
  同样进 rejected 表并在导出中可见。
- 校验通过也不推进状态、不自动写回；落库只写运行记录 `tool_calls`（逐条可核对）。

本模块只新增函数与数据类，不改 `src/state/models.py` / `schema.sql` 与既有函数签名。
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field, ValidationError

from src import errors
from src.state import models

DECISION_SOURCE_TABLE = "structured_decision"
FAILURE_CODES = (errors.SCHEMA_INVALID, errors.TEXT_OFFSET_MISMATCH, errors.HALLUCINATED_UID)
EXPORT_COLUMNS = ("rejected_id", "source_table", "reason_code", "accession", "raw_text", "received_at")


class StructuredDecision(BaseModel):
    """模型/规则共用的结构化输出契约；所有字段必填，没有默认半成品。"""

    entry_id: str = Field(min_length=1)
    mapped_instance_uid: str = Field(min_length=1)
    decision_source: str = Field(pattern=r"^(model|rule)$")
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str = Field(min_length=1)
    text_offset: int = Field(ge=0)


@dataclass
class DecisionCheck:
    """一次校验的结果：通过时 decision 非空；失败时只带错误码与明细。"""

    ok: bool
    decision: Optional[StructuredDecision]
    error_code: Optional[str]
    detail: str
    entry_id: str = ""

    def undetermined(self) -> Dict[str, Any]:
        """未判定标记（只在内存/导出中标记，不写业务状态）。"""
        return {"entry_id": self.entry_id, "status": "未判定", "persisted": False,
                "error_code": self.error_code, "detail": self.detail}


def _text_of(report_text: Any) -> str:
    if isinstance(report_text, bytes):
        text, _enc, lossy = models.decode_text(report_text)
        return "" if lossy else text
    return str(report_text or "")


def check_text_offset(report_text: Any, entry_row: Dict[str, Any], text_offset: int) -> Optional[str]:
    """回核：text_offset 切片是否与条目原文逐字一致；不一致返回 TEXT_OFFSET_MISMATCH。"""
    source = _text_of(report_text)
    entry_text = str(entry_row.get("entry_text") or "")
    offset = int(text_offset)
    if offset < 0 or offset > len(source):
        return errors.TEXT_OFFSET_MISMATCH
    if source[offset: offset + len(entry_text)] != entry_text:
        return errors.TEXT_OFFSET_MISMATCH
    return None


def validate(payload: Any, entry_row: Dict[str, Any], report_text: Any = "",
             allowed_uids: Optional[Sequence[str]] = None) -> DecisionCheck:
    """逐字段校验 + 原文回核；不写库、不推进状态。

    `allowed_uids` 给定时额外拒绝候选外的 UID（越界记 HALLUCINATED_UID，见 Task 24）。
    """
    entry_id = str(entry_row.get("entry_id") or "")
    if not isinstance(payload, dict):
        return DecisionCheck(False, None, errors.SCHEMA_INVALID, "结构化输出不是 JSON 对象", entry_id)
    try:
        decision = StructuredDecision.model_validate(payload)
    except ValidationError as exc:
        missing = sorted(item["loc"][0] for item in exc.errors() if item.get("type") == "missing")
        detail = f"字段缺失或越界：{','.join(missing) if missing else exc.errors()}"
        return DecisionCheck(False, None, errors.SCHEMA_INVALID, detail, entry_id)

    if decision.entry_id != entry_id:
        return DecisionCheck(False, None, errors.SCHEMA_INVALID,
                             f"entry_id 不一致：{decision.entry_id} ≠ {entry_id}", entry_id)
    if allowed_uids is not None and decision.mapped_instance_uid != errors.NO_MATCH:
        if decision.mapped_instance_uid not in set(allowed_uids):
            return DecisionCheck(False, None, errors.HALLUCINATED_UID,
                                 f"UID 不属于当前检查的图像包：{decision.mapped_instance_uid}", entry_id)
    mismatch = check_text_offset(report_text, entry_row, decision.text_offset)
    if mismatch:
        return DecisionCheck(False, None, mismatch,
                             f"text_offset={decision.text_offset} 与原文切片不符", entry_id)
    return DecisionCheck(True, decision, None, "", entry_id)


def mark_failure(conn, entry_row: Dict[str, Any], check: DecisionCheck,
                 accession: Optional[str] = None) -> Dict[str, Any]:
    """失败进 rejected 表（原文不改写），供导出与人工复核；不写业务表、不改状态。"""
    return models.reject(
        conn, DECISION_SOURCE_TABLE, check.error_code or errors.SCHEMA_INVALID,
        accession or entry_row.get("accession"),
        str(entry_row.get("entry_text") or ""),
    )


def decide(conn, entry_row: Dict[str, Any], payload: Any, report_text: Any = "",
           allowed_uids: Optional[Sequence[str]] = None,
           accession: Optional[str] = None) -> DecisionCheck:
    """校验 + 失败记账一步到位；调用方拿 check.ok 决定是否落运行记录。"""
    check = validate(payload, entry_row, report_text, allowed_uids)
    if not check.ok:
        mark_failure(conn, entry_row, check, accession)
    return check


def persist_decision(conn, entry_row: Dict[str, Any], decision: StructuredDecision) -> Tuple[str, str]:
    """校验通过后落运行记录（字段齐全）；不写确认记录、不推进状态。

    `evidence` 与 `text_offset` 写入 `basis` / `args`（表结构固定，不新增列），逐字段可回核。
    幂等键命中即跳过，不重复写。
    """
    tool_call_id = models.idempotency_key(
        str(entry_row.get("accession") or ""), str(entry_row.get("report_version_id") or ""),
        str(entry_row.get("entry_id") or ""),
    )
    existing = models.query(conn, "SELECT tool_call_id FROM tool_calls WHERE tool_call_id = ?", (tool_call_id,))
    if existing:
        return "skipped", tool_call_id
    args = json.dumps({
        "entry_id": decision.entry_id,
        "entry_text": str(entry_row.get("entry_text") or ""),
        "evidence": decision.evidence,
        "text_offset": decision.text_offset,
    }, ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
        "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tool_call_id, entry_row["accession"], entry_row["report_version_id"], entry_row["entry_id"],
         "entry_instance_mapping", args,
         f"{entry_row['entry_id']} -> {decision.mapped_instance_uid}（{decision.evidence}）",
         decision.mapped_instance_uid, decision.decision_source, decision.confidence,
         decision.evidence, models.now_iso()),
    )
    conn.commit()
    return "inserted", tool_call_id


def failed_decisions(conn, accession: Optional[str] = None,
                     codes: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """导出校验失败 / 回核失败条目（含原文，可逐条核对失败原因）。"""
    wanted = tuple(codes or FAILURE_CODES)
    marks = ",".join("?" for _ in wanted)
    params: List[Any] = [DECISION_SOURCE_TABLE, *wanted]
    clause = "source_table = ? AND reason_code IN (" + marks + ")"
    if accession:
        clause += " AND accession = ?"
        params.append(accession)
    return models.query(conn, f"SELECT * FROM rejected_rows WHERE {clause} ORDER BY rejected_id", tuple(params))


def write_failed_decisions_csv(conn, path: str, accession: Optional[str] = None,
                               codes: Optional[Sequence[str]] = None) -> Path:
    """校验失败清单导出 CSV（回核失败在导出中可见）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = failed_decisions(conn, accession, codes)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(EXPORT_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in EXPORT_COLUMNS})
    return target
