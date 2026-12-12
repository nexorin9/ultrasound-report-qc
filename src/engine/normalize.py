"""真实数据形态（M3）：编码探测、脏行显式化、超长字段不截断。

对应 task.json Task 21。口径：

- **编码**：先整体严格解码（UTF-8 → GBK），两种都解不开或判为混编不可判定时显式报错
  （`DECODE_FAILED`），不猜字符、不静默替换；解码失败的行不落业务表，原文按十六进制原样进
  `rejected_rows` 供人工复核。
- **生僻字 / 全半角**：原文逐字保留，不改写、不截断。全角转半角只用于页面展示
  （`for_display` 返回新字符串），绝不回写数据库、绝不作为条目原文。
- **超长字段**：>4000 字符的 `entry_text` 原样落库、原样导出，不设上限、不切片。
- **脏行**：`entry_text` 为空、`measure_value` 非数字、`text_offset` 越界（以及非法 kind、
  不可解析单位等）逐条进 `rejected_rows`，好条目一条不少；导出时行数与脏行数一致。
- **原文不改写**：`shape_rows` / `persist_shaped` 只复制字段，不做 normalize_term、不加侧位
  归一、不做全半角转换；落库后的 `entry_text` 与输入逐字相等。

本模块只加新函数，不改 `src/state/models.py`、`src/state/schema.sql` 与既有引擎函数签名。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src import errors
from src.state import models

# 全角 → 半角映射（仅展示用；U+3000 全角空格 → 普通空格）
_DISPLAY_TABLE = {codepoint: codepoint - 0xFEE0 for codepoint in range(0xFF01, 0xFF5F)}
_DISPLAY_TABLE[0x3000] = 0x20

REJECTED_COLUMNS = ("rejected_id", "source_table", "reason_code", "accession", "raw_text", "received_at")


def detect_encoding(raw: Any, encodings: Tuple[str, ...] = ("utf-8", "gbk")) -> Tuple[str, str, bool]:
    """编码探测：返回 (文本, 判定编码, 是否不可判定)。

    不可判定不在此处猜字符：交给 `decode_or_raise` 显式报错、或由切分器逐段回退。
    """
    return models.decode_text(raw, encodings)


def decode_or_raise(raw: Any, encodings: Tuple[str, ...] = ("utf-8", "gbk")) -> Tuple[str, str]:
    """解码失败显式抛 `StoreError(DECODE_FAILED)`；成功返回 (原文, 判定编码)。

    与 `models.decode_text` 的差别：这里不给调用方「继续猜」的机会，用于必须拿到原文的路径。
    """
    text, encoding, lossy = detect_encoding(raw, encodings)
    if lossy:
        raise errors.StoreError(errors.DECODE_FAILED, f"编码不可判定（{encoding}），原文未改写")
    return text, encoding


def for_display(text: Any) -> str:
    """全角 → 半角，**只用于展示**：返回新字符串，输入原文与库内数据不受影响。"""
    return str(text if text is not None else "").translate(_DISPLAY_TABLE)


def preserves_original(text: Any, presented: str) -> bool:
    """回核：展示串是否只是原文的格式视图（原文未被写入侧改写时为 True）。"""
    original, _enc, lossy = detect_encoding(text)
    return (not lossy) and original == presented


def check_entry_shape(raw: Dict[str, Any], report_text_len: Optional[int] = None,
                      report_text: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """单条条目形状校验：不截断、不改写；返回 (规整后的原文副本, 错误码)。

    复用 `models.normalize_entry` 的字段口径（空值 / 非法 kind / 非数值测量值 / 单位 /
    text_offset 越界），再补一项「text_offset 必须落在原文内」的严格边界检查。
    """
    entry, code = models.normalize_entry(raw, report_text_len)
    if code:
        return None, code
    if entry is None:
        return None, errors.EMPTY_FIELD
    offset = int(entry.text_offset)
    if report_text is not None and (offset < 0 or offset > len(report_text)):
        return None, errors.TEXT_OFFSET_OUT_OF_RANGE
    # 输出逐字复制原文，不做任何写法归一（侧位、全半角、生僻字一律原样）
    return {
        "entry_id": entry.entry_id,
        "accession": entry.accession,
        "report_version_id": entry.report_version_id,
        "entry_kind": entry.entry_kind,
        "entry_text": entry.entry_text,
        "measure_value": entry.measure_value,
        "unit": entry.unit,
        "text_offset": offset,
    }, None


def shape_rows(rows: Iterable[Dict[str, Any]], report_text_len: Optional[int] = None,
               report_text: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """一批条目 → (可落库原文副本, 脏行清单)；脏行不丢弃、不改写。"""
    shaped: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for raw in rows:
        row = dict(raw or {})
        clean, code = check_entry_shape(row, report_text_len, report_text)
        if code:
            rejected.append({
                "source_table": "report_entries",
                "reason_code": code,
                "accession": row.get("accession"),
                "entry_text": row.get("entry_text"),
            })
        else:
            shaped.append(clean)
    return shaped, rejected


def persist_shaped(conn, accession: str, report_version_id: str,
                   rows: Iterable[Dict[str, Any]], report_text_len: Optional[int] = None,
                   report_text: Optional[str] = None) -> Dict[str, Any]:
    """落库：好条目原文不截断，脏行进 rejected 表；返回可核对摘要。"""
    shaped, rejected = shape_rows(rows, report_text_len, report_text)
    inserted = 0
    for row in shaped:
        row.setdefault("accession", accession)
        row.setdefault("report_version_id", report_version_id)
        status, _code = models.insert_report_entry(conn, row, report_text_len)
        inserted += 1 if status == "inserted" else 0
    for row in rejected:
        models.reject(conn, row["source_table"], row["reason_code"], row["accession"], row["entry_text"])
    return {
        "accession": accession,
        "report_version_id": report_version_id,
        "entries": inserted,
        "rejected": len(rejected),
        "rejected_codes": [r["reason_code"] for r in rejected],
        "max_entry_text_len": max((len(r["entry_text"]) for r in shaped), default=0),
    }


def rejected_rows(conn, accession: Optional[str] = None,
                  reason_codes: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """按检查号 / 错误码导出脏行（rejected 表逐行可查，行数为输入脏行数）。"""
    clauses: List[str] = []
    params: List[Any] = []
    if accession:
        clauses.append("accession = ?")
        params.append(accession)
    if reason_codes:
        marks = ",".join("?" for _ in reason_codes)
        clauses.append(f"reason_code IN ({marks})")
        params.extend(reason_codes)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return models.query(conn, f"SELECT * FROM rejected_rows{where} ORDER BY rejected_id", tuple(params))


def write_rejected_csv(conn, path: str, accession: Optional[str] = None,
                       reason_codes: Optional[Sequence[str]] = None) -> Path:
    """脏行导出 CSV（列固定、顺序固定，可逐行与输入脏行核对）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = rejected_rows(conn, accession, reason_codes)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(REJECTED_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in REJECTED_COLUMNS})
    return target
