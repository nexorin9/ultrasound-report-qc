"""对照样例集（Task 7）· 生成器 + 人工真值表。

真值表由本文件写定（不调用引擎），所以对照不是自证：引擎判错时 test_engine_compare.py 会失败。
编号一律用 <EXAMPLE_*> 占位，不冒充真实检查号 / 患者 / 批次。

类别口径：
- A 段首词与序列口径逐字一致（引擎与基线都能命中）
- B 侧位前缀（左肾/双肾）：引擎按写法归一命中，纯关键词基线判不出
- C 大小写与前置空白：引擎归一后命中，基线逐字匹配判不出
- D 测量值条目（肝径 / 胆囊大小）：引擎去量词后缀归因器官，基线判不出
- E 必查项但包内无对应序列 → 缺项归因（基线无配置，无法归因）
- F 段首词不在院内口径配置内 → 引擎承认「判不出」，不猜
- G 复合段首词（肝右叶 / 胆囊颈部）→ 引擎同样承认判不出（保住命中率不是 100%）
- H 脏行（空白段、不可解析测量值）：不进命中率分母，只验条目不被吃掉
- I 超长字段（>4000 字符）：不截断
- J 生僻字段首词（骶前 / 膈上）：不丢条目
"""

import json
from pathlib import Path

FIXTURE_PATH = Path(__file__).resolve().parent / "compare_samples.json"

ACCESSION = "<EXAMPLE_ACCESSION>"
REPORT_VERSION_ID = "<EXAMPLE_REPORT_VERSION>"
STUDY_UID = "<EXAMPLE_STUDY>"
PROFILE_NAME = "超声腹部常规"
NO_MATCH = "NO_MATCH"

# 院内可编辑口径配置（测试替身配置，不代表生产配置；不硬编码「标准切面共 N 个」）
PROFILE_ITEMS = [
    {"profile_item": "肝", "organ": "肝", "required": 1},
    {"profile_item": "胆囊", "organ": "胆囊", "required": 1},
    {"profile_item": "双肾", "organ": "肾", "required": 1},
    {"profile_item": "胰", "organ": "胰", "required": 1},
    {"profile_item": "脾", "organ": "脾", "required": 1},
    {"profile_item": "Liver", "organ": "肝", "required": 0},
    {"profile_item": "髂窝", "organ": "髂窝", "required": 0},
]

INSTANCES = [
    {"instance_uid": "<EXAMPLE_INSTANCE_1>", "series_uid": "<EXAMPLE_SERIES_1>", "series_description": "肝"},
    {"instance_uid": "<EXAMPLE_INSTANCE_2>", "series_uid": "<EXAMPLE_SERIES_2>", "series_description": "胆囊"},
    {"instance_uid": "<EXAMPLE_INSTANCE_3>", "series_uid": "<EXAMPLE_SERIES_3>", "series_description": "肾"},
    {"instance_uid": "<EXAMPLE_INSTANCE_4>", "series_uid": "<EXAMPLE_SERIES_4>", "series_description": "胰"},
    {"instance_uid": "<EXAMPLE_INSTANCE_5>", "series_uid": "<EXAMPLE_SERIES_5>", "series_description": "髂窝"},
]

# 人工真值：器官口径 → 包内对应序列（脾为必查项但包内无序列 → 缺项）
INSTANCE_OF_ORGAN = {
    "肝": "<EXAMPLE_INSTANCE_1>",
    "胆囊": "<EXAMPLE_INSTANCE_2>",
    "肾": "<EXAMPLE_INSTANCE_3>",
    "胰": "<EXAMPLE_INSTANCE_4>",
    "髂窝": "<EXAMPLE_INSTANCE_5>",
}
MISSING_ORGANS = {"脾"}

FINDINGS = ["外形正常", "回声均匀", "未见异常", "大小正常", "结构清晰"]
MEASURE_VALUES = ["12.0", "11.5", "10.8", "13.2", "12.6"]


def _record(segment, category, organ, dirty=False, expected_code=None):
    row = {"segment": segment, "category": category, "dirty": dirty}
    if dirty:
        row["expected_code"] = expected_code
        return row
    if organ is None:
        row["expected_organ"] = None
        row["expected_instance"] = NO_MATCH
        row["expected_missing"] = False
    elif organ in MISSING_ORGANS:
        row["expected_organ"] = organ
        row["expected_instance"] = NO_MATCH
        row["expected_missing"] = True
    else:
        row["expected_organ"] = organ
        row["expected_instance"] = INSTANCE_OF_ORGAN[organ]
        row["expected_missing"] = False
    return row


def _text_rows(heads, organ, category, count):
    out = []
    for i in range(count):
        head = heads[i % len(heads)]
        out.append(_record(f"{head}：{FINDINGS[i % len(FINDINGS)]}", category, organ))
    return out


def build_segments():
    segs = []

    # A 逐字一致（60）
    for head in ("肝", "胆囊", "胰", "髂窝"):
        segs.extend(_text_rows([head], head, "A", 15))

    # B 侧位前缀（40）
    for head in ("左肾", "右肾", "双肾", "双侧肾"):
        segs.extend(_text_rows([head], "肾", "B", 10))

    # C 大小写与前置空白（30）
    segs.extend(_text_rows(["Liver"], "肝", "C", 15))
    for i in range(10):
        segs.append(_record(f" liver {FINDINGS[i % len(FINDINGS)]}", "C", "肝"))
    for i in range(5):
        segs.append(_record(f"LIVER：{FINDINGS[i % len(FINDINGS)]}", "C", "肝"))

    # D 测量值条目（35）：30 归因到序列，5 归因到必查项但无序列（缺项）
    for head, organ, count in (("肝径", "肝", 12), ("胆囊大小", "胆囊", 10), ("左肾径", "肾", 8), ("脾厚", "脾", 5)):
        for i in range(count):
            segs.append(_record(f"{head} {MEASURE_VALUES[i % len(MEASURE_VALUES)]} cm", "D", organ))

    # E 必查项缺项（25）
    segs.extend(_text_rows(["脾"], "脾", "E", 25))

    # F 不在口径配置内 → 引擎承认判不出（15）
    segs.extend(_text_rows(["淋巴结", "腹腔", "门静脉", "子宫", "膀胱", "直肠"], None, "F", 15))

    # G 复合段首词 → 引擎不猜（12）
    segs.extend(_text_rows(["肝右叶", "胆囊颈部", "肾上极", "胰体部"], None, "G", 12))

    # H 脏行（15）：空白段 + 不可解析测量值，不进命中率分母
    for i in range(7):
        segs.append(_record(" ", "H", None, dirty=True, expected_code="EMPTY_FIELD"))
    for i in range(8):
        segs.append(_record(f"肝径 十二 {MEASURE_UNITS_CYCLE[i % 4]}", "H", None, dirty=True,
                            expected_code="INVALID_MEASURE"))

    # I 超长字段（2）：>4000 字符不截断
    for i in range(2):
        segs.append(_record("肝：" + "致密" * 2050, "I", "肝"))

    # J 生僻字段首词（8）
    segs.extend(_text_rows(["骶前", "膈上", "腘窝", "胼胝", "髂凹", "肾盂", "肱骨", "颞部"], None, "J", 8))

    pos = 0
    for row in segs:
        row["offset"] = pos
        pos += len(row["segment"]) + 1  # 段间分隔符「；」
    return segs


MEASURE_UNITS_CYCLE = ("cm", "mm", "cm", "mm")


def build():
    segments = build_segments()
    fixture = {
        "accession": ACCESSION,
        "report_version_id": REPORT_VERSION_ID,
        "study_uid": STUDY_UID,
        "profile_name": PROFILE_NAME,
        "profile_items": PROFILE_ITEMS,
        "instances": INSTANCES,
        "segments": segments,
        "counts": {
            "segments": len(segments),
            "scored": sum(1 for s in segments if not s["dirty"]),
            "dirty": sum(1 for s in segments if s["dirty"]),
            "expected_engine_hits": sum(1 for s in segments if not s["dirty"] and not s["expected_missing"]
                                        and s["expected_instance"] != NO_MATCH),
            "expected_missing": sum(1 for s in segments if not s["dirty"] and s["expected_missing"]),
        },
    }
    FIXTURE_PATH.write_text(json.dumps(fixture, ensure_ascii=False, indent=2), encoding="utf-8")
    return fixture


if __name__ == "__main__":
    fixture = build()
    print(f"样例集 {fixture['counts']['segments']} 段（计分 {fixture['counts']['scored']}，脏行 {fixture['counts']['dirty']}）")
