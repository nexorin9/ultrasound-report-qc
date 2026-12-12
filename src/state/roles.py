"""角色权限与确认/驳回编排（Task 34 / 9 / 38）。

权责表（spec.md「目标岗位与触发时刻」）：
    报告医师 reporter —— 可确认（待确认 → 已确认）
    质控员   qc      —— 可驳回（已确认 → 待确认）
    其他     viewer  —— 只读；system 只做回写推进
越权一律 ROLE_DENIED，且**不落任何确认/迁移记录**（校验在写库之前）。

给前端 confirm 端点调用的主 API：
    confirm_entry(conn, entry_id, confirmer, *, role="reporter", ...)
    reject_entry(conn, entry_id, actor, *, role="qc", ...)
两者都返回 dict：成功 {"ok": True, ...}，失败 {"ok": False, "error_code": ..., "detail": ...}，
端点可直接 `return result`，不需要自己拼错误码。

并发：确认记录 idempotency_key 有 UNIQUE 约束。同一条目的第二次并发提交撞 UNIQUE →
CONCURRENT_CONFLICT，不覆盖首次记录；顺序性二次确认（状态已变）→ INVALID_STATE_TRANSITION。
"""

from __future__ import annotations

import logging
from typing import Dict, Optional

from src import errors
from src.state import machine, models

LOG = logging.getLogger("ultrasound_qc.state")

# 从 machine 重导出角色字面量，调用方只需 import roles。
ROLE_REPORTER = machine.ROLE_REPORTER
ROLE_QC = machine.ROLE_QC
ROLE_SYSTEM = machine.ROLE_SYSTEM
ROLE_VIEWER = machine.ROLE_VIEWER

# 动作 → 允许角色（只读对所有人开放）
PERMISSIONS: Dict[str, frozenset] = {
    "confirm": frozenset({ROLE_REPORTER}),
    "reject": frozenset({ROLE_QC}),
    "writeback": frozenset({ROLE_SYSTEM}),
    "read": frozenset({ROLE_REPORTER, ROLE_QC, ROLE_VIEWER, ROLE_SYSTEM}),
}


def can(role: str, action: str) -> bool:
    return role in PERMISSIONS.get(action, frozenset())


def require(role: str, action: str) -> None:
    """越权即抛 ROLE_DENIED；调用方据此返回失败，不写任何库记录。"""
    if not can(role, action):
        raise errors.StoreError(errors.ROLE_DENIED, f"角色「{role}」无权执行「{action}」")


def _fail(code: str, detail: str) -> Dict[str, object]:
    return {"ok": False, "error_code": code, "detail": detail}


def _decision_from_tool_call(conn, entry_id: str) -> Dict[str, object]:
    """判定依据的唯一来源：该条目的映射运行记录（tool_calls）。没有记录就不能确认。"""
    rows = models.query(
        conn, "SELECT mapped_instance_uid, decision_source, confidence FROM tool_calls "
              "WHERE entry_id = ? ORDER BY timestamp LIMIT 1",
        (entry_id,),
    )
    if not rows:
        raise errors.StoreError(errors.NO_MATCH, f"条目 {entry_id} 还没有映射记录，不能确认")
    row = rows[0]
    return {
        "mapped_instance_uid": row["mapped_instance_uid"] or errors.NO_MATCH,
        "decision_source": row["decision_source"],
        "confidence": float(row["confidence"]),
    }


def confirm_entry(conn, entry_id: str, confirmer: str, *, role: str = ROLE_REPORTER,
                  decision: Optional[Dict[str, object]] = None, reason: Optional[str] = None,
                  status_snapshot: Optional[str] = None,
                  confirmed_at: Optional[str] = None) -> Dict[str, object]:
    """报告医师确认一条条目：待确认 → 已确认，落一条确认记录 + 一条追加式迁移事件。

    参数
      conn          : 状态库连接（tests 用 tmp_path 的 db fixture）
      entry_id      : 条目 id
      confirmer     : 确认人（必填，不允许模型/规则代签）
      role          : 调用者角色，默认 reporter；非 reporter → ROLE_DENIED 且不落记录
      decision      : 判定依据 {mapped_instance_uid, decision_source, confidence}；
                      不传则从 tool_calls 读取（模型/规则输出只写 decision_source，不推进状态）
      reason        : 迁移原因（审计用）
      status_snapshot: 调用方已读到的状态快照。并发请求可用它跳过实时预检，
                      最终以确认记录 idempotency_key 的 UNIQUE 约束裁决并发冲突。
      confirmed_at  : 确认时间，默认 models.now_iso()

    返回
      成功: {"ok": True, "entry_id", "status": "已确认", "confirmer",
             "idempotency_key", "confirmation", "transition"}
      失败: {"ok": False, "error_code", "detail"}
    """
    entry_id = str(entry_id or "").strip()
    confirmer = str(confirmer or "").strip()
    if not entry_id or not confirmer:
        return _fail(errors.EMPTY_FIELD, "缺条目 id 或确认人")

    # 越权校验在一切写库之前：ROLE_DENIED 不落记录。
    try:
        require(role, "confirm")
    except errors.StoreError as exc:
        return _fail(exc.code, exc.detail)

    rows = models.query(conn, "SELECT * FROM report_entries WHERE entry_id = ?", (entry_id,))
    if not rows:
        return _fail(errors.UNKNOWN_ACCESSION, f"条目不存在：{entry_id}")
    entry = rows[0]

    current = status_snapshot if status_snapshot is not None else entry["status"]
    if current != machine.STATUS_PENDING_CONFIRM:
        return _fail(
            errors.INVALID_STATE_TRANSITION,
            f"当前状态「{current}」，只有「{machine.STATUS_PENDING_CONFIRM}」可确认",
        )

    if decision is None:
        try:
            decision = _decision_from_tool_call(conn, entry_id)
        except errors.StoreError as exc:
            return _fail(exc.code, exc.detail)

    key = models.idempotency_key(entry["accession"], entry["report_version_id"], entry_id)
    at = confirmed_at or models.now_iso()

    # 先插确认记录：UNIQUE(idempotency_key) 是并发冲突的最终裁决点。
    # 确认记录是 append-only，重复投递不产生第二条。
    status, value = models.insert_confirmation(conn, {
        "entry_id": entry_id,
        "accession": entry["accession"],
        "mapped_instance_uid": decision.get("mapped_instance_uid") or errors.NO_MATCH,
        "decision_source": decision.get("decision_source"),
        "confidence": decision.get("confidence"),
        "confirmer": confirmer,
        "confirmed_at": at,
        "writeback_result": None,
    })
    if status != "inserted":
        # 并发场景：另一个请求已落同一幂等键的确认记录，本次被拒且不覆盖。
        return _fail(errors.CONCURRENT_CONFLICT,
                     f"条目 {entry_id} 已被确认（幂等键 {key}），本次不覆盖首次记录")

    # 再推进状态并追加迁移事件；若状态在两步之间被改动，回滚刚插入的确认记录，
    # 避免留下「有确认记录但状态未推进」的不一致。
    try:
        transition = machine.apply_transition(
            conn, entry_id, machine.STATUS_PENDING_CONFIRM, machine.STATUS_CONFIRMED,
            actor=confirmer, actor_role=role,
            reason=reason or "报告医师确认", idempotency_key=value, created_at=at,
        )
    except errors.StoreError as exc:
        conn.execute("DELETE FROM confirmations WHERE idempotency_key = ?", (value,))
        conn.commit()
        return _fail(exc.code, exc.detail)

    confirmation = models.query(
        conn, "SELECT * FROM confirmations WHERE idempotency_key = ?", (value,)
    )[0]
    return {
        "ok": True, "entry_id": entry_id, "status": machine.STATUS_CONFIRMED,
        "confirmer": confirmer, "idempotency_key": value,
        "confirmation": confirmation, "transition": transition["transition"],
    }


def reject_entry(conn, entry_id: str, actor: str, *, role: str = ROLE_QC,
                 reason: Optional[str] = None, expected_status: Optional[str] = None,
                 created_at: Optional[str] = None) -> Dict[str, object]:
    """质控员驳回：已确认 → 待确认。

    只追加一条驳回事件；原确认记录、判定依据（tool_calls 与 confirmation 字段）都保留，
    不删除、不改写。已回写 → 待确认 不在迁移表内，由 machine 返回 INVALID_STATE_TRANSITION。
    """
    entry_id = str(entry_id or "").strip()
    actor = str(actor or "").strip()
    if not entry_id or not actor:
        return _fail(errors.EMPTY_FIELD, "缺条目 id 或驳回人")

    try:
        require(role, "reject")
    except errors.StoreError as exc:
        return _fail(exc.code, exc.detail)

    rows = models.query(conn, "SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,))
    if not rows:
        return _fail(errors.UNKNOWN_ACCESSION, f"条目不存在：{entry_id}")
    from_status = expected_status or rows[0]["status"]
    if from_status != machine.STATUS_CONFIRMED:
        return _fail(
            errors.INVALID_STATE_TRANSITION,
            f"当前状态「{from_status}」，只有「{machine.STATUS_CONFIRMED}」可驳回",
        )

    try:
        transition = machine.apply_transition(
            conn, entry_id, machine.STATUS_CONFIRMED, machine.STATUS_PENDING_CONFIRM,
            actor=actor, actor_role=role,
            reason=reason or "质控员驳回，保留原确认记录与判定依据",
            created_at=created_at or models.now_iso(),
        )
    except errors.StoreError as exc:
        return _fail(exc.code, exc.detail)

    return {
        "ok": True, "entry_id": entry_id, "status": machine.STATUS_PENDING_CONFIRM,
        "actor": actor, "idempotency_key": machine.idempotency_key_for(conn, entry_id),
        "transition": transition["transition"],
    }


def assert_readable(role: str) -> None:
    """只读校验（其他角色只读；页面查询前可调用）。"""
    require(role, "read")
