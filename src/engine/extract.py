"""报告条目切分（M3 引擎 · 主路径第一段）。

口径（与 spec.md「最小数据格式与字段要求」一致）：
- 三类 entry_kind：organ（器官口径条目）/ finding（征象描述）/ measure（测量值）。
- 每条保留 `text_offset`（条目在报告原文中的起始位置），用于回核条目出处；原文不被改写、不被截断。
- 器官口径来自院内可编辑配置 `profile_items`：本模块不内置「标准切面共 N 个」，只做写法归一
  （左右侧、大小写、空白），归一后仍对不上配置的不猜，按「无法归入口径」显式标出。
- 脏行不静默丢弃：空行、不可解析的测量值、混编不可判定片段 → 显式错误码进 rejected 清单，
  其余条目不丢失（这是本模块与「读表→导出」型脚本的差别：脏数据不能吃掉好条目）。

源产品主路径代码证据（github_ref 只读）：`medrax/tools/classification.py` 的 pydantic `args_schema`
（结构化输入规范）与失败时显式 `analysis_status: "failed"`（不返回半成品）→ 本模块把自由文本报告
切成结构化条目，解不出的片段显式报错、不猜字符、不丢其余条目。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from src import errors
from src.state import models

ENTRY_KINDS = models.ENTRY_KINDS

# 写法归一（不是词表）：侧位前缀、大小写、空白。归一后仍对不上配置的条目不猜口径。
SIDE_PREFIXES = ("双侧", "双", "左", "右")
MEASURE_UNITS = ("mm", "cm", "mL", "ml", "L", "mmHg", "kg")

SEGMENT_RE = re.compile(r"[；;。\r\n]+")
HEAD_RE = re.compile(r"[：:，,\s]")
MEASURE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(" + "|".join(MEASURE_UNITS) + r")")
# 否定式：这些说法是「切面正常」的描述，不是「缺项」的依据（Task 23）
NEGATION_TOKENS = ("未见明显异常", "未见异常", "未发现异常", "无明显异常", "无异常",
                   "未见占位", "未及异常", "未见")
MULTI_ORGAN_SPLIT_RE = re.compile(r"[、,，/]+")
# 段里出现单位但数值解不出（如「肝径 十二 cm」）：按测量值口径显式报错，不猜数值
UNIT_TOKEN_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(MEASURE_UNITS) + r")(?![A-Za-z])")
# GBK 下的全角分隔符（；=\xa3\xbb，。=\xa1\xa3）：混编样例按字节切，逐段判定编码，不整体猜。
RAW_SEGMENT_RE = re.compile(rb"[;\r\n]|\xa3\xbb|\xa1\xa3")


def normalize_term(text: Any) -> str:
    """条目写法归一：去侧位前缀、去空白、Latin 小写。只归一写法，不改原文内容。"""
    t = str(text or "").strip().lower()
    t = re.sub(r"\s+", "", t)
    for prefix in SIDE_PREFIXES:
        if t.startswith(prefix):
            t = t[len(prefix):]
            break
    return t


def organ_terms(conn) -> Dict[str, str]:
    """器官口径：来自院内可编辑配置 profile_items（归一后的 profile_item → organ）。

    配置为空时返回空字典：本模块不猜器官口径，调用方按「无法归入口径」处理。
    """
    terms: Dict[str, str] = {}
    for row in models.query(conn, "SELECT profile_item, organ FROM profile_items"):
        key = normalize_term(row["profile_item"])
        if key:
            terms.setdefault(key, str(row["organ"]).strip())
    return terms


def head_term(segment: str) -> str:
    """段首词（口径归因用）：取段首到第一个分隔符为止，不猜整段含义。"""
    return HEAD_RE.split(segment, maxsplit=1)[0].strip()


def is_negation(text: Any) -> bool:
    """否定式识别：「未见异常 / 无异常 / 未见」等只描述正常，不作缺项依据（Task 23）。"""
    value = str(text or "")
    return any(token in value for token in NEGATION_TOKENS)


def can_be_missing_basis(entry_row: Dict[str, Any]) -> bool:
    """否定式条目不得进入缺项归因：调用方据此守门，避免「未见异常」被当成缺项证据。"""
    return not (is_negation(entry_row.get("entry_text"))
                or bool(entry_row.get("negation")))


def _organ_matches(segment: str, terms: Dict[str, str]) -> List[re.Match]:
    """段内命中院内口径配置的器官词（按出现位置），用于多器官并列拆条。"""
    if not terms:
        return []
    literal = sorted((key for key in terms if key), key=len, reverse=True)
    if not literal:
        return []
    pattern = re.compile("|".join(re.escape(key) for key in literal), re.IGNORECASE)
    return list(pattern.finditer(segment))


def _measure_of(segment: str) -> Tuple[Optional[float], Optional[str]]:
    m = MEASURE_RE.search(segment)
    if not m:
        return None, None
    try:
        return float(m.group(1)), m.group(2)
    except ValueError:
        return None, None


def _segments(raw: Any) -> List[Tuple[str, int, bool]]:
    """切段并保留段起点（text_offset）。返回 (段文本, 段起点, 是否不可判定)。

    整段可解 → 按整段判定；整段不可解（混编）→ 按字节逐段判定，能解的段保留、解不出的段显式报错。
    """
    if isinstance(raw, bytes):
        text, _enc, lossy = models.decode_text(raw)
        if not lossy:
            return [(seg, seg_start, False) for seg, seg_start in _spans(text)]
        out: List[Tuple[str, int, bool]] = []
        pos = 0
        for m in RAW_SEGMENT_RE.finditer(raw):
            chunk = raw[pos:m.start()]
            seg, _enc2, seg_lossy = models.decode_text(chunk)
            out.append((seg, pos, seg_lossy))
            pos = m.end()
        if pos < len(raw):
            seg, _enc2, seg_lossy = models.decode_text(raw[pos:])
            out.append((seg, pos, seg_lossy))
        return out
    return [(seg, seg_start, False) for seg, seg_start in _spans(str(raw or ""))]


def _spans(text: str) -> List[Tuple[str, int]]:
    out: List[Tuple[str, int]] = []
    pos = 0
    for m in SEGMENT_RE.finditer(text):
        out.append((text[pos:m.start()], pos))
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], pos))
    return out


def classify_segment(conn, segment: str, offset: int, terms: Dict[str, str],
                     entry_id_prefix: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """一段 → 条目列表 + 显式错误码列表。

    规则：段首词能归入配置口径 → organ 条目（段首词）+ 其余部分 finding 条目；
    含可解析测量值 → measure 条目；其余 → finding 条目。
    空段落、不可解析测量值、不可判定片段只记错误码，不影响其余段落的条目。
    """
    seg = (segment or "").strip()
    if not seg:
        return [], [errors.EMPTY_FIELD]
    entry_id = f"{entry_id_prefix}#{offset:06d}"
    negated = is_negation(seg)

    # 嵌套测量值：一句多组「数值+单位」→ 多条 measure 条目，共享同一 text_offset 起点，
    # 原文 entry_text 保留整句（可回核），仅 measure_value / unit 不同（Task 23）。
    measure_matches = list(MEASURE_RE.finditer(seg))
    if len(measure_matches) > 1:
        rows = []
        for index, match in enumerate(measure_matches):
            rows.append({
                "entry_id": entry_id if index == 0 else f"{entry_id}-{index}",
                "entry_kind": "measure", "entry_text": seg,
                "measure_value": float(match.group(1)), "unit": match.group(2),
                "text_offset": offset, "negation": negated,
            })
        return rows, []

    measure_value, unit = _measure_of(seg)
    if measure_value is not None:
        return [{
            "entry_id": entry_id, "entry_kind": "measure", "entry_text": seg,
            "measure_value": measure_value, "unit": unit, "text_offset": offset,
            "negation": negated,
        }], []
    # 段首像测量值但数值解不出（如「肝径 十二 cm」）：显式报错，不猜数值，其余段不受影响
    if UNIT_TOKEN_RE.search(seg):
        return [], [errors.INVALID_MEASURE]

    # 多器官并列：「肝、胆囊、胰未见异常」按器官逐条拆，organ 字段取院内配置口径，
    # text_offset 为各器官词在原文中的位置（可逐字回核）；否定式同时打 negation 标志。
    matches = _organ_matches(seg, terms)
    distinct = []
    for match in matches:
        if match.group(0) not in distinct:
            distinct.append(match.group(0))
    if len(distinct) > 1:
        rows = []
        for term in distinct:
            match = next(m for m in matches if m.group(0) == term)
            rows.append({
                "entry_id": f"{entry_id_prefix}#{offset + match.start():06d}",
                "entry_kind": "organ", "entry_text": term,
                "measure_value": None, "unit": None, "text_offset": offset + match.start(),
                "organ": terms.get(normalize_term(term)) or term,
                "negation": negated,
            })
        rest = seg
        for term in sorted(distinct, key=len, reverse=True):
            rest = rest.replace(term, "")
        rest = MULTI_ORGAN_SPLIT_RE.sub(" ", rest).strip("：:，,  ")
        if rest:
            rest_offset = offset + max(seg.find(rest), 0)
            rows.append({
                "entry_id": f"{entry_id_prefix}#{rest_offset:06d}",
                "entry_kind": "finding", "entry_text": rest,
                "measure_value": None, "unit": None, "text_offset": rest_offset,
                "negation": negated,
            })
        return rows, []

    head = head_term(seg)
    organ = terms.get(normalize_term(head))
    if organ:
        rows = [{"entry_id": entry_id, "entry_kind": "organ", "entry_text": head,
                 "measure_value": None, "unit": None, "text_offset": offset,
                 "organ": organ, "negation": negated}]
        rest = seg[len(head):].strip("：:，, ")
        if rest:
            rows.append({
                "entry_id": f"{entry_id_prefix}#{offset + seg.index(rest):06d}",
                "entry_kind": "finding", "entry_text": rest,
                "measure_value": None, "unit": None, "text_offset": offset + seg.index(rest),
                "negation": is_negation(rest) or negated,
            })
        return rows, []
    return [{
        "entry_id": entry_id, "entry_kind": "finding", "entry_text": seg,
        "measure_value": None, "unit": None, "text_offset": offset,
        "negation": negated,
    }], []


def split_report(conn, accession: str, report_version_id: str, raw_text: Any,
                 encodings: Tuple[str, ...] = ("utf-8", "gbk")) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """自由文本报告 → 结构化条目（三类 entry_kind，保留 text_offset）+ 显式脏行清单。

    返回 (entries, rejected)；本函数不落库，落库由 `persist` 走 models.insert_report_entry
    （脏行仍进 rejected 表，原条目不被静默改写）。
    """
    prefix = (report_version_id or "").strip()
    terms = organ_terms(conn)
    entries: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for seg, offset, lossy in _segments(raw_text):
        if lossy:
            rejected.append({"entry_kind": None, "text_offset": offset, "reason_code": errors.DECODE_FAILED,
                             "entry_text": seg})
            continue
        rows, codes = classify_segment(conn, seg, offset, terms, prefix)
        entries.extend(rows)
        for code in codes:
            rejected.append({"entry_kind": None, "text_offset": offset, "reason_code": code,
                             "entry_text": seg})
    return entries, rejected


def split_with_boundaries(conn, accession: str, report_version_id: str, raw_text: Any,
                          encodings: Tuple[str, ...] = ("utf-8", "gbk")
                          ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Task 23 边界切分入口：否定式标志、嵌套测量拆条、多器官并列拆条，均可回核原文。

    与主路径 `split_report` 同一实现，单独暴露便于逐条核对边界样例。
    """
    return split_report(conn, accession, report_version_id, raw_text, encodings)


def persist(conn, accession: str, report_version_id: str, entries: List[Dict[str, Any]],
            rejected: List[Dict[str, Any]], report_text_len: Optional[int] = None) -> Dict[str, Any]:
    """条目落库（脏行进 rejected 表，不抛未捕获异常）；返回可核对的落库摘要。"""
    inserted = 0
    codes: List[str] = []
    for row in rejected:
        codes.append(models.reject(conn, "report_entries", row["reason_code"], accession, row["entry_text"])["reason_code"])
    text_len = report_text_len
    if text_len is None:
        rv = models.query(conn, "SELECT report_text FROM report_versions WHERE report_version_id = ?",
                          (report_version_id,))
        text_len = len(rv[0]["report_text"]) if rv else None
    for row in entries:
        row = dict(row)
        row.setdefault("accession", accession)
        row.setdefault("report_version_id", report_version_id)
        status, code = models.insert_report_entry(conn, row, text_len)
        if status == "inserted":
            inserted += 1
        else:
            codes.append(code)
    return {"accession": accession, "report_version_id": report_version_id,
            "entries": inserted, "rejected": codes}
