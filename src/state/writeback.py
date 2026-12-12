"""草稿回写 · HL7 v2 ORU/RAD 最小段编解码（Task 11 / 35 / 36）。

只写草稿区（target=draft），不签发、不代签。凭据 RIS_WRITE_TOKEN 从环境变量读，
无凭据在发出请求前显式失败（AUTH_FAILED），状态保持「已确认」。

字段来源唯一：`draft_fields()` 是 HL7 段（PID/OBR/OBX）与厂商 REST 草稿接口的
**同一个字段来源函数**，两条路径不会各写一套字段规范。

失败不静默改数据：失败时 report_entries.status 保持「已确认」、entry_text（草稿原文）
一个字不改，只写 confirmations.writeback_result / outbound_log / writeback_attempts。
连续失败 3 次后停止自动重放并显式报 WRITEBACK_RETRY_EXHAUSTED。

出站用真实 httpx 客户端；transport / sleeper 可注入，测试用本地 HTTP 替身验证真实出站
请求体（产品代码没有「只适配替身」的分支）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

import httpx

from src import errors
from src.listener import retry
from src.state import idempotency, machine, models

LOG = logging.getLogger("ultrasound_qc.state")

PROTOCOL_HL7 = "hl7v2"
DIRECTION_WRITE = "writeback"
TARGET_DRAFT = "draft"
SUCCESS_RESULT = idempotency.SUCCESS_RESULT  # draft_ok
MAX_ATTEMPTS = retry.MAX_ATTEMPTS

# 单字段来源：REST 请求体与 HL7 OBX 都逐字段取自这里。
DRAFT_FIELD_NAMES = (
    "accession", "report_version_id", "entry_id", "decision_source",
    "confirmer", "confirmed_at", "mapped_instance_uid", "draft_text", "target",
)

# OBX-3 标识符 → 字段名（HL7 段与字段规范的映射表，顺序即段序）。
OBX_FIELD_ORDER = (
    "accession", "report_version_id", "entry_id", "decision_source",
    "confirmer", "confirmed_at", "mapped_instance_uid", "draft_text", "target",
)
OBX_IDENTIFIERS = {
    "accession": "ACCESSION",
    "report_version_id": "REPORT_VERSION_ID",
    "entry_id": "ENTRY_ID",
    "decision_source": "DECISION_SOURCE",
    "confirmer": "CONFIRMER",
    "confirmed_at": "CONFIRMED_AT",
    "mapped_instance_uid": "MAPPED_INSTANCE_UID",
    "draft_text": "DRAFT_TEXT",
    "target": "TARGET",
}
IDENTIFIER_TO_FIELD = {v: k for k, v in OBX_IDENTIFIERS.items()}

FIELD_SEPARATOR = "|"
COMPONENT_SEPARATOR = "^"
REPETITION_SEPARATOR = "~"
ESCAPE_CHAR = "\\"
SUBCOMPONENT_SEPARATOR = "&"

_ESCAPES = {
    ESCAPE_CHAR: "\\E\\",
    FIELD_SEPARATOR: "\\F\\",
    COMPONENT_SEPARATOR: "\\S\\",
    REPETITION_SEPARATOR: "\\R\\",
    SUBCOMPONENT_SEPARATOR: "\\T\\",
    "\r": "\\X0D\\",
    "\n": "\\X0A\\",
}
_UNESCAPES = {v: k for k, v in _ESCAPES.items()}


# ---------------------------------------------------------------- 字段来源（单一）

def draft_fields(entry_row: Dict[str, object], confirmation_row: Optional[Dict[str, object]] = None,
                 *, decision: Optional[Dict[str, object]] = None,
                 draft_text: Optional[str] = None) -> Dict[str, str]:
    """HL7 段与 REST 请求体共用的字段来源函数。

    draft_text 默认取 report_entries.entry_text（草稿原文，只读，不改写）；
    decision_source / confirmer / confirmed_at / mapped_instance_uid 来自确认记录；
    target 恒为 draft —— 只写草稿、不签发、不代签。
    """
    conf = confirmation_row or {}
    dec = decision or {}
    values = {
        "accession": str(entry_row.get("accession") or ""),
        "report_version_id": str(entry_row.get("report_version_id") or ""),
        "entry_id": str(entry_row.get("entry_id") or ""),
        "decision_source": str(conf.get("decision_source") or dec.get("decision_source") or ""),
        "confirmer": str(conf.get("confirmer") or ""),
        "confirmed_at": str(conf.get("confirmed_at") or ""),
        "mapped_instance_uid": str(conf.get("mapped_instance_uid") or errors.NO_MATCH),
        "draft_text": str(draft_text if draft_text is not None
                          else (entry_row.get("entry_text") or "")),
        "target": TARGET_DRAFT,
    }
    missing = [f for f in DRAFT_FIELD_NAMES if not values[f]]
    if missing:
        raise errors.StoreError(errors.EMPTY_FIELD, f"草稿字段缺失：{', '.join(missing)}")
    return {f: values[f] for f in DRAFT_FIELD_NAMES}


# ---------------------------------------------------------------- HL7 段编解码

def escape_hl7(value: str) -> str:
    out = []
    for ch in str(value):
        out.append(_ESCAPES.get(ch, ch))
    return "".join(out)


def unescape_hl7(value: str) -> str:
    def sub(match: re.Match) -> str:
        return _UNESCAPES.get(match.group(0), match.group(0))
    return re.sub(r"\\[EF RTSX][^\\]*\\|\\X[0-9A-Fa-f]+\\", sub, str(value))


def _field(value: str) -> str:
    return escape_hl7(value)


def encode_oru_rad(fields: Dict[str, str], *, message_id: str = "") -> str:
    """编码 ORU^R01 最小段集：MSH / PID / OBR / OBX（PID/OBR/OBX 各至少一字段）。

    PID-3 放脱敏检查号占位（不是患者姓名/身份证），不落患者可识别明细。
    """
    mid = message_id or fields["entry_id"]
    ts = fields.get("confirmed_at") or models.now_iso()
    segments = [
        FIELD_SEPARATOR.join([
            "MSH", "^~\\&", "ULTRASOUND_QC", "DEPT", "RIS", "DRAFT", ts, "",
            "ORU^R01", mid, "P", "2.5",
        ]),
        FIELD_SEPARATOR.join(["PID", "1", "", _field(fields["accession"]) + "^^^RIS", ""]),
        FIELD_SEPARATOR.join([
            "OBR", "1", _field(fields["accession"]), _field(fields["report_version_id"]),
            "US^超声", "", "", ts,
        ]),
    ]
    for no, name in enumerate(OBX_FIELD_ORDER, start=1):
        segments.append(FIELD_SEPARATOR.join([
            "OBX", str(no), "ST", OBX_IDENTIFIERS[name], "", _field(fields[name]), "", "", "", "F",
        ]))
    return "\r".join(segments) + "\r"


def parse_segments(message: str) -> List[List[str]]:
    """按 MSH-1 声明的分隔符拆段（最小 MLLP/段解析，不做完整引擎）。"""
    text = str(message or "")
    if not text:
        return []
    sep = text[3] if len(text) > 3 and text.startswith("MSH") else FIELD_SEPARATOR
    return [line.split(sep) for line in text.split("\r") if line]


def decode_oru_rad(message: str) -> Dict[str, str]:
    """解码 ORU/RAD：从 PID/OBR/OBX 还原单字段来源的规范字段集。"""
    out: Dict[str, str] = {}
    for parts in parse_segments(message):
        seg = parts[0]
        if seg == "PID" and len(parts) > 3:
            out["accession"] = unescape_hl7(parts[3].split(COMPONENT_SEPARATOR)[0])
        elif seg == "OBR" and len(parts) > 3:
            out.setdefault("report_version_id", unescape_hl7(parts[3]))
        elif seg == "OBX" and len(parts) > 5:
            identifier = parts[3]
            name = IDENTIFIER_TO_FIELD.get(identifier)
            if name:
                out[name] = unescape_hl7(parts[5])
    # PID/OBR 信息与 OBX 一致，OBX 优先（单一字段来源）。
    return {name: out.get(name, "") for name in DRAFT_FIELD_NAMES}


# ---------------------------------------------------------------- 配置（凭据从环境变量读）

@dataclass
class WritebackConfig:
    endpoint: str
    token: str
    protocol: str = PROTOCOL_HL7
    timeout: float = 10.0

    def __post_init__(self) -> None:
        if self.timeout <= 0:
            raise errors.StoreError(errors.INVALID_MEASURE, "回写超时必须为正数")


def resolve_config(env: Optional[Dict[str, str]] = None, *,
                   protocol: str = PROTOCOL_HL7) -> WritebackConfig:
    """RIS_WRITE_URL（完整草稿端点）与 RIS_WRITE_TOKEN 从环境变量读；缺一即 AUTH_FAILED。"""
    env = env if env is not None else os.environ
    endpoint = (env.get("RIS_WRITE_URL") or env.get("RIS_WRITE_ENDPOINT") or "").strip()
    token = (env.get("RIS_WRITE_TOKEN") or "").strip()
    if not endpoint:
        raise errors.StoreError(errors.AUTH_FAILED, "环境变量 RIS_WRITE_URL 未设置")
    if not token:
        raise errors.StoreError(errors.AUTH_FAILED, "环境变量 RIS_WRITE_TOKEN 未设置")
    raw_timeout = (env.get("RIS_WRITE_TIMEOUT") or "").strip()
    timeout = 10.0
    if raw_timeout:
        try:
            timeout = float(raw_timeout)
        except ValueError:
            raise errors.StoreError(errors.INVALID_MEASURE, f"RIS_WRITE_TIMEOUT 非法：{raw_timeout}") from None
    return WritebackConfig(endpoint=endpoint, token=token, protocol=protocol, timeout=timeout)


@dataclass
class WriteResponse:
    http_status: int
    body: str


class Hl7Writer:
    """HL7 v2 ORU/RAD 出站写草稿（真实 httpx POST）。transport 可注入用于兼容性验证。"""

    def __init__(self, config: WritebackConfig, *, transport: Optional[httpx.BaseTransport] = None) -> None:
        self.config = config
        self._client = httpx.Client(timeout=config.timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "Hl7Writer":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def headers(self) -> Dict[str, str]:
        """凭据位：Bearer <RIS_WRITE_TOKEN>，值来自环境变量，不硬编码。"""
        return {
            "Authorization": f"Bearer {self.config.token}",
            "Content-Type": "application/hl7-v2+xml",
            "Accept": "application/json",
        }

    def build_body(self, fields: Dict[str, str], key: str = "") -> Dict[str, object]:
        message = encode_oru_rad(fields, message_id=key or fields["entry_id"])
        return {"message": message, "message_id": key or fields["entry_id"], "target": TARGET_DRAFT}

    def write(self, fields: Dict[str, str], key: str = "") -> WriteResponse:
        body = self.build_body(fields, key)
        resp = self._client.post(self.config.endpoint, json=body, headers=self.headers())
        if resp.status_code in (401, 403):
            raise errors.StoreError(errors.AUTH_FAILED, f"{self.config.endpoint} 返回 {resp.status_code}")
        if resp.status_code >= 400:
            raise errors.StoreError(errors.HTTP_ERROR, f"{self.config.endpoint} 返回 {resp.status_code}")
        return WriteResponse(http_status=resp.status_code, body=resp.text)


def classify_write_failure(exc: BaseException) -> str:
    if isinstance(exc, errors.StoreError):
        return exc.code
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return errors.WRITEBACK_FAILED
    return errors.WRITEBACK_FAILED


# ---------------------------------------------------------------- 出站日志

def record_outbound(conn, *, idempotency_key: str, entry_id: str, accession: str,
                    endpoint: str, payload: str, response: Optional[str],
                    http_status: Optional[int], ok: bool, error_code: Optional[str],
                    protocol: str = PROTOCOL_HL7) -> Dict[str, object]:
    """出站结果落 outbound_log；同一 (幂等键, 方向, 协议) 只有一行，重放更新结果不追加。"""
    conn.execute(
        "INSERT INTO outbound_log (idempotency_key, entry_id, accession, direction, protocol, "
        "endpoint, payload, response, http_status, result, error_code, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (idempotency_key, direction, protocol) DO UPDATE SET "
        "response=excluded.response, http_status=excluded.http_status, result=excluded.result, "
        "error_code=excluded.error_code, created_at=excluded.created_at",
        (idempotency_key, entry_id, accession, DIRECTION_WRITE, protocol, endpoint, payload,
         response, http_status, "success" if ok else "failed", error_code, models.now_iso()),
    )
    conn.commit()
    return {"result": "success" if ok else "failed", "error_code": error_code}


def outbound_rows(conn, idempotency_key: str) -> List[Dict[str, object]]:
    return models.query(
        conn, "SELECT * FROM outbound_log WHERE idempotency_key = ? ORDER BY outbound_id", (idempotency_key,)
    )


# ---------------------------------------------------------------- 写回编排

def _resolve_entry(conn, entry_or_id) -> Dict[str, object]:
    if isinstance(entry_or_id, str):
        rows = models.query(conn, "SELECT * FROM report_entries WHERE entry_id = ?", (entry_or_id,))
        if not rows:
            raise errors.StoreError(errors.UNKNOWN_ACCESSION, f"条目不存在：{entry_or_id}")
        return rows[0]
    return dict(entry_or_id)


def writeback_confirmed_entry(conn, entry_or_id, confirmation_row: Optional[Dict[str, object]] = None, *,
                              env: Optional[Dict[str, str]] = None,
                              transport: Optional[httpx.BaseTransport] = None,
                              sleeper: Optional[Callable[[float], None]] = None,
                              max_attempts: int = MAX_ATTEMPTS,
                              protocol: str = PROTOCOL_HL7,
                              writer: Optional[object] = None) -> Dict[str, object]:
    """一条已确认条目的草稿写回（HL7 默认；REST 路径由 writeback_rest 传 writer）。

    成功：写 outbound_log(success) + 更新 writeback_result=draft_ok + 追加
    「已确认 → 已回写」迁移事件（状态投影同步推进）。
    失败：状态与草稿原文保持原样，结果落 writeback_result / outbound_log / writeback_attempts；
    连续失败达 max_attempts 则返回 WRITEBACK_RETRY_EXHAUSTED。
    """
    entry = _resolve_entry(conn, entry_or_id)
    entry_id = str(entry["entry_id"])
    key = idempotency.key_for_entry(conn, entry_id)
    if confirmation_row is None:
        confirmation_row = idempotency.confirmation_for(conn, key) or {}

    if entry.get("status") == machine.STATUS_WRITTEN_BACK:
        return {"ok": True, "error_code": errors.REPLAY_SKIPPED, "entry_id": entry_id,
                "idempotency_key": key, "skipped": True, "attempts": 0, "sleeps": []}
    if entry.get("status") != machine.STATUS_CONFIRMED:
        return {"ok": False, "error_code": errors.INVALID_STATE_TRANSITION, "entry_id": entry_id,
                "idempotency_key": key, "detail": f"状态「{entry.get('status')}」不可写回"}
    if confirmation_row.get("writeback_result") == SUCCESS_RESULT:
        return {"ok": True, "error_code": errors.REPLAY_SKIPPED, "entry_id": entry_id,
                "idempotency_key": key, "skipped": True, "attempts": 0, "sleeps": []}

    # 凭据校验在发出请求之前：缺凭据显式失败，状态不动。
    try:
        config = resolve_config(env, protocol=protocol)
    except errors.StoreError as exc:
        LOG.warning("条目 %s 回写凭据失败：%s（状态保持已确认）", entry_id, exc.code)
        conn.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
                     (exc.code, key))
        conn.commit()
        return {"ok": False, "error_code": exc.code, "entry_id": entry_id,
                "idempotency_key": key, "detail": exc.detail, "attempts": 0, "sleeps": []}

    try:
        fields = draft_fields(entry, confirmation_row)
    except errors.StoreError as exc:
        conn.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
                     (exc.code, key))
        conn.commit()
        return {"ok": False, "error_code": exc.code, "entry_id": entry_id,
                "idempotency_key": key, "detail": exc.detail, "attempts": 0, "sleeps": []}

    client = writer if writer is not None else Hl7Writer(config, transport=transport)
    payload = json.dumps(client.build_body(fields, key), ensure_ascii=False)
    sleeps: List[float] = []
    last_error = errors.WRITEBACK_FAILED
    last_status: Optional[int] = None
    response_text: Optional[str] = None
    attempt = 0
    try:
        for attempt in range(1, max_attempts + 1):
            try:
                resp = client.write(fields, key)
                last_status, response_text = resp.http_status, resp.body
                # 成功：只有这里推进状态；草稿原文不动。
                record_outbound(conn, idempotency_key=key, entry_id=entry_id,
                                accession=entry["accession"], endpoint=config.endpoint,
                                payload=payload, response=response_text, http_status=last_status,
                                ok=True, error_code=None, protocol=protocol)
                idempotency.record_attempt(conn, key, entry_id, attempt, {"ok": True})
                conn.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?",
                             (SUCCESS_RESULT, key))
                conn.commit()
                machine.apply_transition(
                    conn, entry_id, machine.STATUS_CONFIRMED, machine.STATUS_WRITTEN_BACK,
                    actor=machine.ROLE_SYSTEM, actor_role=machine.ROLE_SYSTEM,
                    reason=f"草稿回写成功（{protocol}）", idempotency_key=key,
                )
                return {"ok": True, "error_code": None, "entry_id": entry_id,
                        "idempotency_key": key, "status": machine.STATUS_WRITTEN_BACK,
                        "attempts": attempt, "sleeps": sleeps, "http_status": last_status}
            except errors.StoreError as exc:
                last_error = classify_write_failure(exc)
                response_text = str(exc.detail)
                last_status = getattr(exc, "status", None)
                detail = exc.detail
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # MockTransport 注入的连接类失败也走同一退避口径，不静默吞掉。
                last_error = classify_write_failure(exc)
                response_text = str(exc)
                detail = response_text
            LOG.warning("条目 %s 回写失败（第 %d/%d 次，%s）", entry_id, attempt, max_attempts, last_error)
            idempotency.record_attempt(
                conn, key, entry_id, attempt,
                {"ok": False, "error_code": last_error, "detail": detail},
            )
            if last_error == errors.AUTH_FAILED:
                break  # 凭据类业务失败不重试
            if attempt < max_attempts:
                sleep_for = retry.wait_seconds(attempt)
                sleeps.append(sleep_for)
                (sleeper or time.sleep)(sleep_for)
    finally:
        if writer is None and hasattr(client, "close"):
            client.close()

    # 全部失败：状态保持已确认、草稿原文不动，只记结果。
    # 只有真的经过重试（max_attempts > 1）耗尽才报 RETRY_EXHAUSTED；单次失败报 WRITEBACK_FAILED。
    exhausted = max_attempts > 1 and attempt >= max_attempts
    code = errors.WRITEBACK_RETRY_EXHAUSTED if exhausted else last_error
    record_outbound(conn, idempotency_key=key, entry_id=entry_id, accession=entry["accession"],
                    endpoint=config.endpoint, payload=payload, response=response_text,
                    http_status=last_status, ok=False, error_code=code, protocol=protocol)
    conn.execute("UPDATE confirmations SET writeback_result = ? WHERE idempotency_key = ?", (code, key))
    conn.commit()
    LOG.error("条目 %s 回写失败 %d 次，结果=%s（状态保持已确认）", entry_id, attempt, code)
    return {"ok": False, "error_code": code, "entry_id": entry_id, "idempotency_key": key,
            "detail": f"连续 {attempt} 次回写失败", "attempts": attempt, "sleeps": sleeps}


# 便捷入口：直接传 entry_id 即可（常驻服务 / CLI / 测试共用同一状态机）。
def writeback_entry(conn, entry_id: str, **kwargs) -> Dict[str, object]:
    return writeback_confirmed_entry(conn, entry_id, **kwargs)
