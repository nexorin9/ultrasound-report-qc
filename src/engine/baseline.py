"""纯关键词映射基线（对照用，不是产品路径）。

用途只有一个：给 `src/engine/compare.py` 当对照组，回答「这套引擎比『拿段首词去序列口径里
逐字搜一遍』多做了什么」。基线刻意保持院内 Excel 手工对照的做法：

- 只做段首词与 `series_description` 的**逐字**相等匹配；
- 不做写法归一（侧位前缀、大小写、空白一律不处理）；
- 不查院内口径配置 `profile_items`，因此**无法归因缺项**；
- 不做测量值量词后缀回退（「肝径」「胆囊大小」都判不出）。

它不落库、不推进状态（对照跑在内存副本上），也不参与事件主路径：
`mapping.run_exam` 默认判定仍是配置驱动的 `mapping.rule_decider`。
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from src import errors
from src.engine import extract

# 基线置信只表示「逐字相等」这一个证据，不含任何语义判断。
BASELINE_CONFIDENCE = 0.5
BASELINE_NAME = "keyword_baseline"
BASELINE_ABSTAIN_BASIS = "基线：段首词与序列口径逐字匹配未命中"


def keyword_decider(conn, entry_row: Dict[str, object],
                    instances: List[Dict[str, object]]) -> Tuple[str, float, str]:
    """段首词 → 序列口径逐字匹配；命中给 uid，未命中写 NO_MATCH 并说明「判不出」。

    返回 (mapped_instance_uid, confidence, basis)，与 `mapping.validate_decision` 的契约一致，
    结构不合规时同样由校验层拒绝（对照时若出现 SchemaError 即为基线自身缺陷，须显式报出）。
    """
    text = str(entry_row.get("entry_text") or "").strip()
    head = extract.head_term(text) if text else ""
    for inst in instances:
        if head and str(inst.get("series_description") or "").strip() == head:
            return str(inst["instance_uid"]), BASELINE_CONFIDENCE, "基线：段首词与序列口径逐字一致"
    return errors.NO_MATCH, 0.0, BASELINE_ABSTAIN_BASIS


keyword_decider.decision_source = BASELINE_NAME
