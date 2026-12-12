"""测量值与单位合法性校验（M4 · Task 32）。

口径（与 task.json Task 32 一致）：
- **规则只守门**：数值是不是数、是不是负数、单位写没写、单位量纲与条文类型对不对得上；
  值域是否医学合理不在这里判 —— 那是报告医师复核的事。
- **单位统一表只用于展示**：把院内多种写法（ml/mL 等）归一到展示写法，
  **绝不改写原文** —— 原文单位原样留在 `report_entries.unit`；展示单位只出现在内存结构与导出列。
- **三类非法显式报错**：负数 / 单位缺失 / 单位与条目类型不符，各有独立错误码；
  落 rejected 表时统一记 `INVALID_MEASURE`（都属「测量值非法」），细分码留在内存结构供日志与页面细分。

不硬编码任何检查号或条目数量；错误码全部取自 `src.errors`，不散落字符串字面量。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence

from src import errors
from src.state import models

# 院内单位统一表：原文写法 → (展示写法, 量纲)。
# 这张表只用于「展示」与「量纲守门」，不回写原文；条目数量与单位口径都由院内配置/本表决定，不写死。
UNIT_TABLE: Dict[str, tuple] = {
    "mm": ("mm", "length"),
    "cm": ("cm", "length"),
    "mL": ("mL", "volume"),
    "ml": ("mL", "volume"),
    "L": ("L", "volume"),
    "mmHg": ("mmHg", "pressure"),
    "kg": ("kg", "weight"),
}
MEASURE_UNITS = tuple(UNIT_TABLE)

# 条文里的量纲线索：只用来判「单位与条目类型是否相符」，不改写条目原文。
LENGTH_HINTS = ("径", "厚", "长", "宽", "高", "直径", "周长", "深度")
VOLUME_HINTS = ("容积", "体积", "容量", "积液")

# 测量值非法家族：落库时统一收敛到 INVALID_MEASURE（proof 要求三类都返回 INVALID_MEASURE）。
MEASURE_CODES = (
    errors.INVALID_MEASURE,
    errors.MEASURE_NEGATIVE,
    errors.MEASURE_UNIT_MISSING,
    errors.MEASURE_UNIT_UNKNOWN,
    errors.MEASURE_UNIT_MISMATCH,
)


def display_unit(unit: Optional[str]) -> Optional[str]:
    """原文单位 → 展示单位（只用于展示，不写回原文列）。"""
    if unit is None:
        return None
    key = str(unit).strip()
    return UNIT_TABLE.get(key, (key, ""))[0]


def unit_kind(unit: Optional[str]) -> Optional[str]:
    """单位的量纲（length/volume/...）；不在统一表里返回 None。"""
    entry = UNIT_TABLE.get(str(unit or "").strip())
    return entry[1] if entry else None


def expected_kind_from_text(text: Optional[str]) -> Optional[str]:
    """从条目原文推断量纲线索（只用于守门，不改写原文）。"""
    t = str(text or "")
    if any(hint in t for hint in LENGTH_HINTS):
        return "length"
    if any(hint in t for hint in VOLUME_HINTS):
        return "volume"
    return None


def validate_measure(value: Any, unit: Optional[str] = None, *,
                     expected_kind: Optional[str] = None,
                     units: Optional[Sequence[str]] = None) -> Optional[str]:
    """测量值 + 单位合法性（纯函数）：返回显式错误码或 None。

    - 非数值 → INVALID_MEASURE
    - 负数 → MEASURE_NEGATIVE
    - 单位缺失 → MEASURE_UNIT_MISSING
    - 单位不在院内单位表 → MEASURE_UNIT_UNKNOWN
    - 单位量纲与条目类型不符（expected_kind 指定时）→ MEASURE_UNIT_MISMATCH
    """
    allowed = tuple(units) if units else MEASURE_UNITS
    try:
        number = float(value)
    except (TypeError, ValueError):
        return errors.INVALID_MEASURE
    if number < 0:
        return errors.MEASURE_NEGATIVE
    text = str(unit or "").strip()
    if not text:
        return errors.MEASURE_UNIT_MISSING
    if text not in allowed:
        return errors.MEASURE_UNIT_UNKNOWN
    if expected_kind:
        actual = unit_kind(text)
        if actual and actual != expected_kind:
            return errors.MEASURE_UNIT_MISMATCH
    return None


def validate_entry(raw: Dict[str, Any]) -> Optional[str]:
    """整条条目守门：从 entry_text 推断量纲，判单位与条目类型是否相符。"""
    if raw.get("measure_value") is None:
        return None
    return validate_measure(
        raw.get("measure_value"),
        raw.get("unit"),
        expected_kind=expected_kind_from_text(raw.get("entry_text")),
    )


def reject_reason(code: str) -> str:
    """测量值非法家族落 rejected 表时统一记 INVALID_MEASURE（细分码见内存结构）。"""
    return errors.INVALID_MEASURE if code in MEASURE_CODES else code


def reject_measure(conn, accession: Optional[str], raw: Any, code: str) -> Dict[str, Any]:
    """非法测量值走显式拒绝路径，原因码收敛到 INVALID_MEASURE。"""
    return models.reject(conn, "report_entries", reject_reason(code), accession, raw)


@dataclass
class MeasureView:
    """内存结构：原文与展示单位分列；原文绝不改写。"""
    entry_id: str
    measure_value: Any
    unit_raw: Optional[str]        # 原文单位（report_entries.unit 原样）
    unit_display: Optional[str]    # 统一单位（展示用，不写回）
    code: Optional[str] = None     # 细分错误码（None 表示合法）

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def measure_view(entry: Dict[str, Any]) -> MeasureView:
    """原始条目 → 展示结构：原文单位与统一单位各占一列。"""
    raw_unit = entry.get("unit")
    return MeasureView(
        entry_id=str(entry.get("entry_id") or ""),
        measure_value=entry.get("measure_value"),
        unit_raw=raw_unit,
        unit_display=display_unit(raw_unit),
        code=validate_entry(entry),
    )


def export_rows(conn, accession: Optional[str] = None) -> List[Dict[str, Any]]:
    """按检查号导出：原文列（unit_raw / entry_text）与统一单位列（unit_display）并存。"""
    sql = "SELECT entry_id, entry_kind, entry_text, measure_value, unit FROM report_entries"
    params: tuple = ()
    if accession:
        sql += " WHERE accession = ?"
        params = (accession,)
    sql += " ORDER BY entry_id"
    out: List[Dict[str, Any]] = []
    for row in models.query(conn, sql, params):
        if row.get("measure_value") is None:
            continue
        view = measure_view(row)
        exported = view.to_dict()
        exported["entry_kind"] = row.get("entry_kind")
        exported["entry_text"] = row.get("entry_text")   # 原文，不改写
        out.append(exported)
    return out
