"""置信阈值与「只标待确认、不自动写回」（M3 核心 · Task 25）。

口径（与 spec.md「置信只标待确认」一致）：

- `CONFIDENCE_THRESHOLD` 默认 **0.7**，从环境变量读取；非法值显式报错，不静默用默认值。
- 阈值**只决定页面排序与标记**：低于阈值标「待确认」并排在前面（`rank_for_review`）；
  需要纯置信降序时用 `rank_by_confidence`。
- **高置信也不写回、不推进状态**：本模块只读记录、返回标记副本，不写确认记录、不改
  `report_entries.status`、不调用出站写回。写回只由报告医师的确认动作触发。

本模块为纯函数集合，不 import 写回模块，避免任何隐式写回路径。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src import errors

CONFIDENCE_THRESHOLD_ENV = "CONFIDENCE_THRESHOLD"
DEFAULT_CONFIDENCE_THRESHOLD = 0.7
PENDING_LABEL = "待确认"
READY_LABEL = "可确认"


def confidence_threshold(env: Optional[Mapping[str, str]] = None) -> float:
    """阈值：环境变量 CONFIDENCE_THRESHOLD → 默认 0.7；越界 / 非数值显式报错。"""
    source = env if env is not None else os.environ
    raw = str(source.get(CONFIDENCE_THRESHOLD_ENV) or "").strip()
    if not raw:
        return DEFAULT_CONFIDENCE_THRESHOLD
    try:
        value = float(raw)
    except ValueError:
        raise errors.StoreError(errors.INVALID_MEASURE,
                                f"{CONFIDENCE_THRESHOLD_ENV} 不是数值：{raw}") from None
    if not 0.0 <= value <= 1.0:
        raise errors.StoreError(errors.INVALID_MEASURE,
                                f"{CONFIDENCE_THRESHOLD_ENV} 越界 0–1：{raw}")
    return value


def _confidence_of(record: Any) -> float:
    value = record.get("confidence") if isinstance(record, Mapping) else getattr(record, "confidence", None)
    try:
        return float(value)
    except (TypeError, ValueError):
        raise errors.StoreError(errors.INVALID_MEASURE, f"confidence 不是数值：{value!r}") from None


def _copy_of(record: Any) -> Dict[str, Any]:
    if isinstance(record, Mapping):
        return dict(record)
    if hasattr(record, "to_dict"):
        return dict(record.to_dict())
    return {"confidence": _confidence_of(record)}


def is_pending(confidence: Any, threshold: Optional[float] = None) -> bool:
    """低于阈值 → 待确认（只标记，不写回）。"""
    value = _confidence_of({"confidence": confidence})
    return value < (confidence_threshold() if threshold is None else float(threshold))


def mark_review(records: Sequence[Any], threshold: Optional[float] = None) -> List[Dict[str, Any]]:
    """给每条记录打「待确认 / 可确认」标记，返回新副本；不写库、不改状态、不触发写回。"""
    limit = confidence_threshold() if threshold is None else float(threshold)
    marked: List[Dict[str, Any]] = []
    for record in records:
        copy = _copy_of(record)
        copy["needs_review"] = _confidence_of(copy) < limit
        copy["review_label"] = PENDING_LABEL if copy["needs_review"] else READY_LABEL
        copy["writeback_result"] = ""
        marked.append(copy)
    return marked


def rank_by_confidence(records: Sequence[Any]) -> List[Dict[str, Any]]:
    """纯置信降序（同置信按 entry_id 稳定排序），不涉及阈值。"""
    rows = [_copy_of(r) for r in records]
    return sorted(rows, key=lambda r: (-_confidence_of(r), str(r.get("entry_id") or "")))


def rank_for_review(records: Sequence[Any], threshold: Optional[float] = None) -> List[Dict[str, Any]]:
    """页面排序：待确认（低置信）排在前面，组内按置信降序；返回标记后的新副本。"""
    limit = confidence_threshold() if threshold is None else float(threshold)
    marked = mark_review(records, limit)
    return sorted(marked, key=lambda r: (not r["needs_review"], -_confidence_of(r),
                                         str(r.get("entry_id") or "")))
