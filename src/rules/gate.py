"""规则守门层（M4）：切面清单装载、数量校验、字段校验。

口径（与 task.json Task 8 一致）：
- **切面清单是条数的唯一来源**：`config/profile.yaml`（院内可编辑，路径 `QC_PROFILE_PATH`），
  代码里不写死「标准切面共 N 个」。生效口径由 `QC_PROFILE_NAME` 或文件内 `active: true` 指定；
  多份清单都不标 active 时显式报 `PROFILE_CONFIG_INVALID`，不替科室挑一份。
- **数量不符只告警、不判定**：图像包 `instance_count` 与清单条目数对不上时落一条
  `PROFILE_COUNT_MISMATCH` 告警，并且**暂不判定缺项** —— 口径没确认就断言「少照了一个切面」
  是不成立的，这一条要把判断留给报告医师。清单没装载过就没有数量依据，既不告警也不抑制。
- **字段不合格显式拒绝**：测量值负数 / 缺单位 / 单位不在院内单位表 → 显式错误码进脏行，
  不静默改数、不猜单位（单位表取自 `extract.MEASURE_UNITS`，即院内写法归一的同一张表）。
- **告警两处可见**：落 `gate_warnings`（UNIQUE 幂等，重放不重复写）+ 结构化日志，
  页面缺项标记读同一张表，页面上不会出现「日志有、页面没有」的告警。

对应源侧产品能力（github_ref 只读）：数量与清单不符即显式告警而非静默通过
（源侧 get_cases.py 的数量校验口径）。本模块把它从「取数时的硬校验」挪到「守门位置」——
告警 + 不判定，而不是直接判成缺项。
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import yaml

from src import errors
from src.rules import measure as measure_rules
from src.state import models

LOG = logging.getLogger("ultrasound_qc.rules")

# 清单文件与生效口径的凭据位（环境变量，不硬编码路径到代码里）
CONFIG_ENV = "QC_PROFILE_PATH"
PROFILE_NAME_ENV = "QC_PROFILE_NAME"

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "profile.yaml"

TRUTHY = (1, True, "1", "true", "True", "yes")


@dataclass
class GateWarning:
    """一条守门告警：只说「口径站不住」，不说「这条报告有问题」。"""

    accession: str
    warning_code: str
    detail: str
    profile_name: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def config_path(path: Optional[str] = None) -> Path:
    """清单路径：显式参数 > QC_PROFILE_PATH > 仓库内 config/profile.yaml。"""
    return Path(path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH)


# —— 清单装载 ——


def _normalize_profile(doc: object) -> Optional[Dict[str, object]]:
    """一份 YAML 文档 → 规范化清单；结构不合格的文档直接略过（不猜口径）。"""
    if not isinstance(doc, dict):
        return None
    name = str(doc.get("profile_name") or "").strip()
    items = doc.get("items")
    if not name or not isinstance(items, list):
        return None
    norm_items = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        profile_item = str(raw.get("profile_item") or "").strip()
        if not profile_item:
            continue
        organ = str(raw.get("organ") or doc.get("organ") or "").strip() or profile_item
        norm_items.append({
            "profile_item": profile_item,
            "organ": organ,
            "required": 1 if raw.get("required", True) in TRUTHY else 0,
        })
    if not norm_items:
        return None
    return {
        "profile_name": name,
        "organ": str(doc.get("organ") or "").strip(),
        "version": str(doc.get("version") or "").strip(),
        "active": bool(doc.get("active")),
        "items": norm_items,
    }


def load_profiles(path: Optional[str] = None) -> List[Dict[str, object]]:
    """读切面清单（多文档 YAML）。文件缺失 / 解析失败 / 无可用条目 → 显式报错。"""
    target = config_path(path)
    if not target.exists():
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID, f"切面清单文件不存在：{target}")
    try:
        docs = list(yaml.safe_load_all(target.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID, f"切面清单 YAML 解析失败：{exc}")
    profiles = [p for p in (_normalize_profile(doc) for doc in docs) if p]
    if not profiles:
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID, f"切面清单没有可用条目：{target}")
    return profiles


def active_profile(profiles: Optional[Sequence[Dict[str, object]]] = None,
                   profile_name: Optional[str] = None,
                   path: Optional[str] = None) -> Dict[str, object]:
    """生效口径：QC_PROFILE_NAME → 唯一 active → 唯一文档；都定不下来就显式报错。"""
    profiles = list(profiles) if profiles is not None else load_profiles(path)
    wanted = str(profile_name or os.environ.get(PROFILE_NAME_ENV) or "").strip()
    if wanted:
        for profile in profiles:
            if profile["profile_name"] == wanted:
                return profile
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID, f"清单里没有 profile_name={wanted}")
    marked = [p for p in profiles if p["active"]]
    if len(marked) == 1:
        return marked[0]
    if len(marked) > 1:
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID,
                                "多份清单同时标了 active=true，生效口径定不下来，请用 QC_PROFILE_NAME 指定")
    if len(profiles) == 1:
        return profiles[0]
    raise errors.StoreError(errors.PROFILE_CONFIG_INVALID,
                            "多份清单且没有 active=true，请用 QC_PROFILE_NAME 指定生效口径")


def sync_profile(conn, path: Optional[str] = None, profile_name: Optional[str] = None) -> Dict[str, object]:
    """把生效清单落进 profile_items（幂等：重复装载撞 UNIQUE，不算脏行）。"""
    profile = active_profile(path=path, profile_name=profile_name)
    inserted, rejected = 0, []
    for item in profile["items"]:
        status, value = models.insert_profile_item(conn, dict(item, profile_name=profile["profile_name"]))
        if status == "inserted":
            inserted += 1
        elif value != errors.INTEGRITY_ERROR:
            rejected.append(value)
    # 版本与生效窗口（Task 31）：同一份生效清单同时落历史表，供按 report_done_at 选版本。
    # 这里直接用 models，不 import profile（避免模块级循环依赖）。
    history_inserted = 0
    if profile.get("version") and profile.get("effective_from"):
        for item in profile["items"]:
            cur = conn.execute(
                "INSERT OR IGNORE INTO profile_items_history "
                "(profile_name, version, effective_from, profile_item, required, organ, loaded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (profile["profile_name"], profile["version"], profile["effective_from"],
                 item["profile_item"], item["required"], item["organ"], models.now_iso()),
            )
            history_inserted += int(getattr(cur, "rowcount", 0) > 0)
        conn.commit()
    summary = {"profile_name": profile["profile_name"], "version": profile["version"],
               "items": len(profile["items"]), "inserted": inserted, "rejected": rejected,
               "history_inserted": history_inserted}
    LOG.info("切面清单装载：%s（%d 条，新增 %d，脏行 %d，历史 %d）",
             profile["profile_name"], len(profile["items"]), inserted, len(rejected), history_inserted)
    return summary


# —— 数量校验 ——


def profile_item_count(conn, profile_name: str) -> int:
    rows = models.query(conn, "SELECT COUNT(*) AS n FROM profile_items WHERE profile_name = ?", (profile_name,))
    return int(rows[0]["n"]) if rows else 0


def profile_names(conn, profile_name: Optional[str] = None) -> List[str]:
    """参与数量校验的清单名：指定了就只看这一份，否则看库里装载过的全部。"""
    if profile_name:
        return [str(profile_name).strip()]
    rows = models.query(conn, "SELECT DISTINCT profile_name FROM profile_items ORDER BY profile_name")
    return [str(r["profile_name"]) for r in rows]


def count_warnings(conn, accession: str, profile_name: Optional[str] = None,
                   report_done_at: Optional[str] = None) -> List[GateWarning]:
    """图像包图像数 vs 清单条目数：对不上就告警。清单没装载 → 没有数量依据，不告警。

    `report_done_at` 给出时按历史版本口径取当时生效版本的条目数（Task 31），
    历史判定不会被新版本改写；查不到当时生效版本时 expected=0，不猜口径、不判缺项。
    """
    packages = models.query(
        conn, "SELECT study_uid, instance_count FROM image_packages WHERE accession = ?", (accession,)
    )
    if not packages:
        return []
    if report_done_at and not profile_name:
        names = [str(r["profile_name"]) for r in models.query(
            conn, "SELECT DISTINCT profile_name FROM profile_items_history ORDER BY profile_name")]
    else:
        names = profile_names(conn, profile_name)
    out: List[GateWarning] = []
    for name in names:
        if report_done_at:
            # 延迟导入：profile 顶层 import gate，模块级互相 import 会成环。
            from src.rules.profile import expected_count_for_report
            expected = expected_count_for_report(conn, name, report_done_at)
        else:
            expected = profile_item_count(conn, name)
        if expected == 0:
            continue
        for pkg in packages:
            actual = int(pkg["instance_count"] or 0)
            if actual == expected:
                continue
            out.append(GateWarning(
                accession=accession,
                warning_code=errors.PROFILE_COUNT_MISMATCH,
                detail=f"图像包 {pkg['study_uid']} 图像数 {actual} 与清单「{name}」条目数 {expected} 不符",
                profile_name=name,
            ))
    return out


# —— 字段校验 ——


def validate_measure(value, unit=None, units: Optional[Sequence[str]] = None) -> Optional[str]:
    """测量值 + 单位合法性（纯函数）：返回错误码或 None。

    只判「数值本身合不合理、单位写没写」，不判值域是否医学合理 —— 那是报告医师复核的事。
    具体实现委托给 `src.rules.measure`（Task 32 单一规则来源），保持本函数签名不变。
    """
    return measure_rules.validate_measure(value, unit, units=units)


def validate_entry_fields(raw: Dict[str, object]) -> Optional[str]:
    """条目字段守门：非测量条目（无测量值）不在本层判，只判数值与单位。"""
    if raw.get("measure_value") is None:
        return None
    return measure_rules.validate_entry(raw)


# —— 告警落库与运行 ——


def record_warning(conn, warning: GateWarning) -> None:
    """告警落库 + 结构化日志；UNIQUE 幂等，重放不重复写。"""
    conn.execute(
        "INSERT OR IGNORE INTO gate_warnings (accession, warning_code, detail, profile_name, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (warning.accession, warning.warning_code, warning.detail, warning.profile_name, models.now_iso()),
    )
    conn.commit()
    LOG.warning("规则守门告警 %s：%s（检查号 %s）",
                warning.warning_code, warning.detail, warning.accession)


def run_gate(conn, accession: str, profile_name: Optional[str] = None,
             report_done_at: Optional[str] = None) -> Dict[str, object]:
    """跑一次守门：数量不符即落告警；返回可核对的守门摘要。

    `report_done_at` 给出时按当时生效的清单版本取数量依据（Task 31），历史判定不被改写。
    """
    warnings = count_warnings(conn, accession, profile_name, report_done_at)
    for warning in warnings:
        record_warning(conn, warning)
    return {"accession": accession,
            "warnings": [w.to_dict() for w in warnings],
            "count_basis_ok": not warnings}


def warning_rows(conn, accession: Optional[str] = None) -> List[Dict[str, object]]:
    """页面读的告警（同一张表，与日志同源）。"""
    if accession:
        return models.query(conn, "SELECT * FROM gate_warnings WHERE accession = ? ORDER BY created_at", (accession,))
    return models.query(conn, "SELECT * FROM gate_warnings ORDER BY created_at")


def missing_attribution_allowed(conn, accession: Optional[str]) -> bool:
    """口径不符时暂不判定缺项：命中过数量告警的检查，缺项判定改写为「暂不判定」。

    只看守门已落库的告警 —— 没跑过守门就没有依据，既不告警也不抑制（不凭空猜口径）。
    """
    if not accession:
        return True
    rows = models.query(
        conn, "SELECT COUNT(*) AS n FROM gate_warnings WHERE accession = ? AND warning_code = ?",
        (accession, errors.PROFILE_COUNT_MISMATCH),
    )
    return (int(rows[0]["n"]) == 0) if rows else True