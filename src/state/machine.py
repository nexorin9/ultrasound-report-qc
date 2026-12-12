"""四态确认状态机（Task 9 / 38）。

状态口径（spec.md「状态生命周期」）：
    待对照 → 待确认 → 已确认 → 已回写

权责边界（与 spec.md「降级与人工确认点」一致）：
- 模型输出与规则结果都不推进业务状态：它们只写 `decision_source` 到运行记录。
- 只有报告医师的确认动作能把「待确认」推进为「已确认」。
- 质控员可把「已确认」驳回为「待确认」；「已回写」不可撤回。
- 任何非法转换都返回显式错误码（INVALID_STATE_TRANSITION），并在 state_transitions
  追加一行审计（reason 带 REJECTED 前缀），不静默吞掉。

本模块只负责「迁移是否合法 + 落追加式迁移事件 + 推进当前状态投影」；角色权限在 roles.py，
端点编排（读映射依据、落确认记录、并发冲突判定）也在 roles.py，不在这里重复实现。
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

from src import errors
from src.state import models, transitions

LOG = logging.getLogger("ultrasound_qc.state")

# —— 四态（字面量与 schema.sql 的 CHECK 一致）——
STATUS_PENDING_REVIEW = "待对照"
STATUS_PENDING_CONFIRM = "待确认"
STATUS_CONFIRMED = "已确认"
STATUS_WRITTEN_BACK = "已回写"
# 「未判定」是模型不可达时的标记，不进入四态迁移链（见 engine/mapping.py）。
STATUS_UNDECIDED = "未判定"

ALL_STATUSES = (
    STATUS_PENDING_REVIEW, STATUS_PENDING_CONFIRM, STATUS_CONFIRMED, STATUS_WRITTEN_BACK,
)

# —— 角色字面量（roles.py 从这里重导出，避免循环导入）——
ROLE_REPORTER = "reporter"
ROLE_QC = "qc"
ROLE_SYSTEM = "system"
ROLE_VIEWER = "viewer"

# 迁移表：(from, to) → 允许执行的角色集合。
# 注意：("已回写", "待确认") 不在表内 —— 已回写不可撤回，驳回只能到「已确认」为止。
ALLOWED_TRANSITIONS: Dict[Tuple[str, str], frozenset] = {
    (STATUS_PENDING_REVIEW, STATUS_PENDING_CONFIRM): frozenset({ROLE_SYSTEM, ROLE_REPORTER}),
    (STATUS_PENDING_CONFIRM, STATUS_CONFIRMED): frozenset({ROLE_REPORTER}),
    (STATUS_CONFIRMED, STATUS_WRITTEN_BACK): frozenset({ROLE_SYSTEM}),
    (STATUS_CONFIRMED, STATUS_PENDING_CONFIRM): frozenset({ROLE_QC}),
}

REJECTED_PREFIX = "REJECTED:"


# ---------------------------------------------------------------- 校验（纯函数）

def known_status(status: str) -> bool:
    return status in ALL_STATUSES or status == STATUS_UNDECIDED


def is_allowed(from_status: str, to_status: str, role: str = ROLE_SYSTEM) -> bool:
    """迁移是否在表内且角色被允许；不写库。"""
    roles = ALLOWED_TRANSITIONS.get((from_status, to_status))
    return roles is not None and role in roles


def assert_transition(from_status: str, to_status: str, role: str = ROLE_SYSTEM) -> None:
    """校验迁移；不合法抛显式错误码，调用方据此落审计、不推进状态。

    区分两类拒绝，错误码不混用：
    - (from, to) 不在迁移表 → INVALID_STATE_TRANSITION（例如 已回写 → 待确认）；
    - 迁移在表内但角色无权限 → ROLE_DENIED（例如 viewer 确认）。
    """
    roles = ALLOWED_TRANSITIONS.get((from_status, to_status))
    if roles is None:
        raise errors.StoreError(
            errors.INVALID_STATE_TRANSITION,
            f"非法状态转换：{from_status} → {to_status}",
        )
    if role not in roles:
        raise errors.StoreError(
            errors.ROLE_DENIED,
            f"角色 {role} 无权执行 {from_status} → {to_status}",
        )


def allowed_roles(from_status: str, to_status: str) -> Tuple[str, ...]:
    """迁移表查询（供页面/接口展示权责）。"""
    return tuple(sorted(ALLOWED_TRANSITIONS.get((from_status, to_status), frozenset())))


def model_or_rule_does_not_advance(entry_status: str, decision_source: str) -> str:
    """模型 / 规则输出路径：只返回判定来源，不改变状态字段。

    这是给映射层与网关的显式 API —— 调用方拿返回值写 decision_source，
    不要拿它写 report_entries.status。状态推进只走 confirm_entry / reject_entry /
    writeback 的迁移路径。
    """
    if decision_source not in ("model", "rule"):
        raise errors.StoreError(errors.SCHEMA_INVALID, f"decision_source 非法：{decision_source}")
    return entry_status


# ---------------------------------------------------------------- 迁移执行

def apply_transition(conn, entry_id: str, from_status: str, to_status: str, *,
                     actor: str, actor_role: str = ROLE_SYSTEM, reason: Optional[str] = None,
                     idempotency_key: Optional[str] = None,
                     created_at: Optional[str] = None) -> Dict[str, object]:
    """校验并执行一次迁移：追加 state_transitions 行 + 推进当前状态投影。

    返回 {"ok": True, "entry_id", "from_status", "to_status", "transition"}；
    校验失败时先把拒绝原因追加成审计行（reason 以 REJECTED:<错误码> 开头），
    再以 StoreError 抛出，调用方无需自己补审计。

    `state_transitions` 只 INSERT（见 transitions.append），绝不 UPDATE 覆盖既有行；
    `report_entries.status` 是当前状态投影，可更新，但只在此处按迁移表推进。
    """
    actor = str(actor or "").strip() or "<UNKNOWN>"
    actor_role = str(actor_role or ROLE_SYSTEM).strip()
    key = idempotency_key or idempotency_key_for(conn, entry_id)
    at = created_at or models.now_iso()

    try:
        assert_transition(from_status, to_status, actor_role)
    except errors.StoreError as exc:
        # 非法转换也要落审计行：reason 写 REJECTED:<码>:<细节>，与正常迁移区分。
        transitions.append(
            conn, entry_id, from_status, to_status, actor=actor, actor_role=actor_role,
            reason=f"{REJECTED_PREFIX}{exc.code}:{exc.detail}", idempotency_key=key,
            created_at=at,
        )
        LOG.warning("条目 %s 迁移被拒 %s：%s → %s（角色 %s）",
                    entry_id, exc.code, from_status, to_status, actor_role)
        raise

    rows = models.query(conn, "SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,))
    if not rows:
        raise errors.StoreError(errors.UNKNOWN_ACCESSION, f"条目不存在：{entry_id}")
    current = rows[0]["status"]
    if current != from_status:
        # 状态已被别的请求推进：并发场景显式报错，不覆盖首次记录。
        raise errors.StoreError(
            errors.INVALID_STATE_TRANSITION,
            f"状态已变为「{current}」，不能从「{from_status}」迁移",
        )

    row = transitions.append(
        conn, entry_id, from_status, to_status, actor=actor, actor_role=actor_role,
        reason=reason, idempotency_key=key, created_at=at,
    )
    conn.execute("UPDATE report_entries SET status = ? WHERE entry_id = ?", (to_status, entry_id))
    conn.commit()
    LOG.info("条目 %s 状态迁移：%s → %s（%s/%s）", entry_id, from_status, to_status, actor, actor_role)
    return {
        "ok": True, "entry_id": entry_id, "from_status": from_status, "to_status": to_status,
        "transition": row,
    }


def idempotency_key_for(conn, entry_id: str) -> str:
    """按条目反查幂等键（检查号 + 报告版本 + 条目 id）。"""
    rows = models.query(
        conn, "SELECT accession, report_version_id FROM report_entries WHERE entry_id = ?", (entry_id,)
    )
    if not rows:
        return models.idempotency_key("", "", entry_id)
    return models.idempotency_key(rows[0]["accession"], rows[0]["report_version_id"], entry_id)


def current_status(conn, entry_id: str) -> str:
    rows = models.query(conn, "SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,))
    if not rows:
        raise errors.StoreError(errors.UNKNOWN_ACCESSION, f"条目不存在：{entry_id}")
    return rows[0]["status"]


def transition_chain(conn, entry_id: str) -> List[Dict[str, object]]:
    """按条目查迁移链（按时间排序）；委托 transitions 模块，单一查询口径。"""
    return transitions.chain(conn, entry_id)
