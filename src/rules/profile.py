"""切面清单配置加载、schema 校验与版本生效窗口（M4 · Task 30/31）。

口径：
- **schema 校验**：profile_name / profile_item / required / organ 逐条校验；重复 profile_item
  用 `PROFILE_DUPLICATE_ITEM` 拒绝，非法 organ 用 `PROFILE_INVALID_ORGAN` 拒绝，空清单只提示
  `PROFILE_EMPTY`（口径未确认）——这些都不是「这条报告缺项」，因此**只产生告警行、不产生缺项判定**。
- **版本与生效窗口**：清单带 version / effective_from，按 `report_done_at` 选当时生效版本；
  历史报告只读当时生效版本，新版本不回头改写已落库的判定行，只对切换之后的报告生效。
  版本条目落在 schema.sql 已有的 `profile_items_history` 表（UNIQUE 幂等）。
- **不硬编码条目数量**：期望条目数永远来自配置/历史表，代码里没有「标准切面共 N 个」。

错误码全部取自 `src.errors`；告警统一走 `gate.record_warning`（gate_warnings 一张表，日志与页面同源）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import yaml

from src import errors
from src.rules import gate
from src.state import models

# 配置级校验没有具体检查号；用一个明确非患者标识的哨兵占位（不落任何真实患者信息）。
CONFIG_ACCESSION = "<PROFILE_CONFIG>"

# 院内器官口径表：清单里的 organ 必须在这里，否则口径站不住，显式拒绝。
# 科室增删器官口径改这张表/传入 allowed_organs 即可，不写死条目数量。
DEFAULT_ALLOWED_ORGANS = frozenset({
    "肝", "胆囊", "脾", "胰", "肾", "膀胱", "前列腺", "腹", "泌尿",
    "盆腔", "心", "肺", "甲状腺", "乳腺", "子宫", "附件", "主动脉", "淋巴结",
})


@dataclass
class ProfileValidation:
    """一份清单的校验结果：只记事实，不强推业务判定。"""
    profile_name: str = ""
    version: str = ""
    effective_from: str = ""
    items: List[Dict[str, Any]] = field(default_factory=list)
    codes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.codes

    def add(self, code: str) -> None:
        if code not in self.codes:
            self.codes.append(code)


def validate_profile(doc: Any, allowed_organs: Optional[Any] = None) -> ProfileValidation:
    """单份 YAML 文档 → 校验结果；失败项的 code 进 codes，合法条目进 items。"""
    allowed = frozenset(allowed_organs) if allowed_organs is not None else DEFAULT_ALLOWED_ORGANS
    result = ProfileValidation()
    if not isinstance(doc, dict):
        result.add(errors.PROFILE_CONFIG_INVALID)
        return result

    result.profile_name = str(doc.get("profile_name") or "").strip()
    result.version = str(doc.get("version") or "").strip()
    result.effective_from = str(doc.get("effective_from") or "").strip()
    if not result.profile_name:
        result.add(errors.PROFILE_CONFIG_INVALID)
        return result

    raw_items = doc.get("items")
    if raw_items is None or (isinstance(raw_items, list) and len(raw_items) == 0):
        # 空清单：口径未确认，只提示，不判定、不写任何缺项。
        result.add(errors.PROFILE_EMPTY)
        return result
    if not isinstance(raw_items, list):
        result.add(errors.PROFILE_CONFIG_INVALID)
        return result

    seen = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            result.add(errors.PROFILE_CONFIG_INVALID)
            continue
        item = str(raw.get("profile_item") or "").strip()
        organ = str(raw.get("organ") or doc.get("organ") or "").strip()
        if not item or not organ:
            result.add(errors.EMPTY_FIELD)
            continue
        if item in seen:
            result.add(errors.PROFILE_DUPLICATE_ITEM)
            continue
        seen.add(item)
        if organ not in allowed:
            result.add(errors.PROFILE_INVALID_ORGAN)
            continue
        required = raw.get("required", True)
        result.items.append({
            "profile_name": result.profile_name,
            "profile_item": item,
            "required": 1 if required in gate.TRUTHY else 0,
            "organ": organ,
        })
    return result


def record_validation_warning(conn, result: ProfileValidation,
                              accession: Optional[str] = None) -> None:
    """校验失败 → 只落告警行（gate_warnings），不写任何缺项判定。"""
    for code in result.codes:
        gate.record_warning(conn, gate.GateWarning(
            accession=accession or CONFIG_ACCESSION,
            warning_code=code,
            detail=f"切面清单「{result.profile_name or '未命名'}」校验失败：{code}",
            profile_name=result.profile_name or None,
        ))


def load_documents(path: Optional[str] = None) -> List[Any]:
    """读多文档 YAML；文件缺失 / 解析失败显式报错，不猜口径。"""
    target = gate.config_path(path)
    if not target.exists():
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID, f"切面清单文件不存在：{target}")
    try:
        return list(yaml.safe_load_all(target.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        raise errors.StoreError(errors.PROFILE_CONFIG_INVALID, f"切面清单 YAML 解析失败：{exc}")


def load_and_validate(path: Optional[str] = None,
                      allowed_organs: Optional[Any] = None) -> List[ProfileValidation]:
    """从文件加载并逐份校验；空文档（如 YAML `---` 之间的空段）直接跳过。"""
    return [r for r in (validate_profile(doc, allowed_organs) for doc in load_documents(path))
            if r.codes or r.items]


def sync_validated(conn, path: Optional[str] = None,
                   allowed_organs: Optional[Any] = None) -> Dict[str, Any]:
    """只把校验通过的清单写入 profile_items；失败项只告警（不判定缺项）。"""
    inserted, warnings = 0, []
    for result in load_and_validate(path, allowed_organs):
        if not result.ok:
            record_validation_warning(conn, result)
            warnings.extend(result.codes)
            continue
        for item in result.items:
            status, _value = models.insert_profile_item(conn, dict(item, profile_name=result.profile_name))
            if status == "inserted":
                inserted += 1
    return {"inserted": inserted, "warning_codes": warnings}


# ---------------------------------------------------------------- 版本与生效窗口（Task 31）


def sync_history(conn, path: Optional[str] = None,
                 allowed_organs: Optional[Any] = None) -> Dict[str, Any]:
    """带 version/effective_from 的清单落 profile_items_history（UNIQUE 幂等）。

    没有版本字段的清单不进历史表（守门时退回当前 profile_items，不猜版本）。
    """
    inserted, skipped, warnings = 0, 0, []
    for result in load_and_validate(path, allowed_organs):
        if not result.ok:
            record_validation_warning(conn, result)
            warnings.extend(result.codes)
            continue
        if not result.version or not result.effective_from:
            skipped += 1
            continue
        for item in result.items:
            cur = conn.execute(
                "INSERT OR IGNORE INTO profile_items_history "
                "(profile_name, version, effective_from, profile_item, required, organ, loaded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (result.profile_name, result.version, result.effective_from,
                 item["profile_item"], item["required"], item["organ"], models.now_iso()),
            )
            inserted += int(getattr(cur, "rowcount", 0) > 0)
    conn.commit()
    return {"inserted": inserted, "skipped": skipped, "warning_codes": warnings}


def effective_profile(conn, profile_name: str, report_done_at: str) -> Dict[str, Any]:
    """按 report_done_at 选择生效版本：effective_from <= report_done_at 的最新一版。

    返回 {"profile_name", "version", "effective_from", "items", "found"}。
    查不到历史版本时 found=False、items=[]，调用方据此「不猜口径、不判缺项」。
    """
    rows = models.query(
        conn,
        "SELECT version, effective_from, profile_item, required, organ "
        "FROM profile_items_history WHERE profile_name = ? AND effective_from <= ? "
        "ORDER BY effective_from DESC, version DESC, profile_item",
        (profile_name, str(report_done_at)),
    )
    if not rows:
        return {"profile_name": profile_name, "version": None, "effective_from": None,
                "items": [], "found": False}
    version, effective_from = rows[0]["version"], rows[0]["effective_from"]
    items = [{
        "profile_name": profile_name,
        "profile_item": r["profile_item"],
        "required": r["required"],
        "organ": r["organ"],
    } for r in rows if r["version"] == version and r["effective_from"] == effective_from]
    return {"profile_name": profile_name, "version": version,
            "effective_from": effective_from, "items": items, "found": True}


def expected_count_for_report(conn, profile_name: str, report_done_at: str) -> int:
    """历史报告当时生效版本的条目数（数量依据只来自历史版本，不读新版本、不读当前清单）。"""
    profile = effective_profile(conn, profile_name, report_done_at)
    return len(profile["items"]) if profile["found"] else 0
