"""RIS 厂商 REST 草稿回写路径（Task 35）。

与 HL7 路径共用 `writeback.draft_fields()` 这一个字段来源函数：REST 请求体逐字段就是
规范字段集（accession / report_version_id / entry_id / decision_source / confirmer /
confirmed_at / mapped_instance_uid / draft_text / target），不另写一套字段规范。

凭据 RIS_WRITE_TOKEN 从环境变量读，无凭据显式失败且不推进状态；只写草稿
（target=draft），不签发、不代签。出站用真实 httpx POST，transport 可注入用于
本地协议替身验证请求体（产品代码没有替身分支）。
"""

from __future__ import annotations

import logging
import os
from typing import Dict, Optional

import httpx

from src import errors
from src.state import writeback
from src.state.writeback import WritebackConfig, WriteResponse, draft_fields

LOG = logging.getLogger("ultrasound_qc.state")

PROTOCOL_REST = "rest"
DEFAULT_DRAFT_PATH = "/api/drafts"
IDEMPOTENCY_HEADER = "Idempotency-Key"


def resolve_rest_config(env: Optional[Dict[str, str]] = None) -> WritebackConfig:
    """凭据与端点从环境变量读；RIS_WRITE_URL 为基址时补 RIS_DRAFT_PATH。"""
    env = env if env is not None else os.environ
    config = writeback.resolve_config(env, protocol=PROTOCOL_REST)
    path = (env.get("RIS_DRAFT_PATH") or DEFAULT_DRAFT_PATH).strip()
    if path and not config.endpoint.rstrip("/").endswith(path):
        config.endpoint = config.endpoint.rstrip("/") + path
    return config


class RestDraftWriter:
    """厂商 REST 草稿出站客户端：请求体字段与 HL7 段同源。"""

    def __init__(self, config: WritebackConfig, *, transport: Optional[httpx.BaseTransport] = None) -> None:
        self.config = config
        self._client = httpx.Client(timeout=config.timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "RestDraftWriter":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def headers(self, key: str = "") -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.config.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if key:
            headers[IDEMPOTENCY_HEADER] = key
        return headers

    def build_body(self, fields: Dict[str, str], key: str = "") -> Dict[str, str]:
        """请求体 = 单一字段来源函数的结果，逐字段一致，不追加第二套字段。"""
        return {name: fields[name] for name in writeback.DRAFT_FIELD_NAMES}

    def write(self, fields: Dict[str, str], key: str = "") -> WriteResponse:
        body = self.build_body(fields, key)
        resp = self._client.post(self.config.endpoint, json=body, headers=self.headers(key))
        if resp.status_code in (401, 403):
            raise errors.StoreError(errors.AUTH_FAILED, f"{self.config.endpoint} 返回 {resp.status_code}")
        if resp.status_code >= 400:
            raise errors.StoreError(errors.HTTP_ERROR, f"{self.config.endpoint} 返回 {resp.status_code}")
        return WriteResponse(http_status=resp.status_code, body=resp.text)


def build_rest_body(entry_row: Dict[str, object], confirmation_row: Dict[str, object]) -> Dict[str, str]:
    """给测试/调用方直接检查字段规范用：REST 请求体逐字段等于 draft_fields。"""
    fields = draft_fields(entry_row, confirmation_row)
    return {name: fields[name] for name in writeback.DRAFT_FIELD_NAMES}


def write_draft_rest(conn, entry_id: str, *, env: Optional[Dict[str, str]] = None,
                     transport: Optional[httpx.BaseTransport] = None,
                     sleeper=None, max_attempts: int = writeback.MAX_ATTEMPTS) -> Dict[str, object]:
    """一条已确认条目走 REST 草稿接口写回（与 HL7 共用状态机、字段来源、日志表）。"""
    try:
        config = resolve_rest_config(env)
    except errors.StoreError as exc:
        # 无凭据在发出请求前显式失败，状态保持「已确认」，只记结果字段。
        from src.state import idempotency
        key = idempotency.key_for_entry(conn, entry_id)
        conn.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
                     (exc.code, key))
        conn.commit()
        return {"ok": False, "error_code": exc.code, "entry_id": entry_id,
                "idempotency_key": key, "detail": exc.detail, "attempts": 0, "sleeps": []}
    writer = RestDraftWriter(config, transport=transport)
    try:
        return writeback.writeback_confirmed_entry(
            conn, entry_id, writer=writer, env=env, protocol=PROTOCOL_REST,
            sleeper=sleeper, max_attempts=max_attempts,
        )
    finally:
        writer.close()
