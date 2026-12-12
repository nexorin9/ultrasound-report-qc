"""追加式状态迁移链（Task 33）。

硬约束：`state_transitions` 只 INSERT，不 UPDATE、不 DELETE。
谁在何时把哪条从哪一态推进到哪一态，全靠这条不可覆盖的事件链还原：
同一条目两次事件产生两行，第一行永远不被第二次覆盖。

本模块不 import machine / roles（避免循环），只依赖 models 与 errors。
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Dict, List, Optional

from src import errors
from src.state import models

LOG = logging.getLogger("ultrasound_qc.state")

TABLE = "state_transitions"


def append(conn, entry_id: str, from_status: str, to_status: str, *,
           actor: str, actor_role: str, reason: Optional[str] = None,
           idempotency_key: Optional[str] = None,
           created_at: Optional[str] = None) -> Dict[str, object]:
    """追加一条迁移事件；只 INSERT，不覆盖既有行。

    UNIQUE(entry_id, from_status, to_status, actor, actor_role) 撞车时按「同一事件重复投递」
    处理：跳过写入并返回 {"ok": False, "skipped": True}，不 UPDATE 既有行（append-only）。
    """
    key = idempotency_key or models.idempotency_key("", "", entry_id)
    at = created_at or models.now_iso()
    row = {
        "entry_id": entry_id, "from_status": from_status, "to_status": to_status,
        "actor": actor, "actor_role": actor_role, "reason": reason,
        "idempotency_key": key, "created_at": at,
    }
    try:
        cur = conn.execute(
            "INSERT INTO state_transitions (entry_id, from_status, to_status, actor, actor_role, "
            "reason, idempotency_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (entry_id, from_status, to_status, actor, actor_role, reason, key, at),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        LOG.info("迁移事件重复（append-only 跳过）：%s|%s→%s|%s/%s（%s）",
                 entry_id, from_status, to_status, actor, actor_role, exc)
        return dict(row, ok=False, skipped=True, error_code=errors.REPLAY_SKIPPED)
    return dict(row, ok=True, skipped=False, transition_id=cur.lastrowid)


def chain(conn, entry_id: str, *, include_rejected: bool = True) -> List[Dict[str, object]]:
    """按条目查迁移链，时间升序（created_at 相同则按自增 id，保证稳定顺序）。"""
    rows = models.query(
        conn,
        "SELECT transition_id, entry_id, from_status, to_status, actor, actor_role, reason, "
        "idempotency_key, created_at FROM state_transitions WHERE entry_id = ? "
        "ORDER BY created_at, transition_id",
        (entry_id,),
    )
    if include_rejected:
        return rows
    from src.state.machine import REJECTED_PREFIX  # 延迟导入，避免循环
    return [r for r in rows if not str(r.get("reason") or "").startswith(REJECTED_PREFIX)]


def last(conn, entry_id: str) -> Optional[Dict[str, object]]:
    rows = models.query(
        conn, "SELECT * FROM state_transitions WHERE entry_id = ? ORDER BY transition_id DESC LIMIT 1",
        (entry_id,),
    )
    return rows[0] if rows else None


def count(conn, entry_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM state_transitions WHERE entry_id = ?", (entry_id,)
    ).fetchone()["n"]


def rows_for_key(conn, idempotency_key: str) -> List[Dict[str, object]]:
    """按幂等键查迁移链（跨条目核对用）。"""
    return models.query(
        conn, "SELECT * FROM state_transitions WHERE idempotency_key = ? ORDER BY created_at, transition_id",
        (idempotency_key,),
    )


def snapshot(conn, entry_id: str) -> List[Dict[str, object]]:
    """迁移链的当前快照（测试据此断言旧行未被覆盖）。"""
    return chain(conn, entry_id)
