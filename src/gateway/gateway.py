"""单一 ModelGateway（M3 底座）：只走 OpenAI-compatible 一种协议。

源产品主路径的代码证据（github_ref，只读）：
- `medrax/agent/agent.py` 的 `ToolCallLog` + `_save_tool_calls`：每次调用逐条落可核对记录
  （timestamp / tool_call_id / name / args / content）→ 本模块把每次出站调用落 `model_calls` 审计表
  （请求 id、模型名、耗时、返回是否可解析、是否走降级）。
- `medrax/tools/classification.py` 的 pydantic `args_schema` 与 0–1 概率输出 → 结构化输入/输出规范
  （`EntryMappingInput` / `EntryMappingOutput`），置信限定 0–1，字段校验失败即显式错误码。
- `quickstart.py` 的 `@retry(wait_exponential(multiplier=1, min=4, max=10), stop=stop_after_attempt(3))`
  → 连接类失败按同一退避口径重试 3 次（复用 `src/listener/retry.py` 的 `wait_seconds` / `MAX_ATTEMPTS`）；
  业务性失败（401、非 2xx、返回不可解析）不重试，直接显式报错。

口径（与 spec.md「模型相对规则/检索/传统算法多解决了什么」一致）：
- 凭据全部从环境变量读：`MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_NAME` / `MODEL_TIMEOUT`，不硬编码。
- 业务层只调用本网关，不直接耦合厂商 SDK；换模型只换配置面（同一协议）。
- 失败显式分类：不可达 / 超时 / 非 2xx / 返回不可解析 / 结构化校验失败，每次调用都落审计元数据。
- **模型输出不推进业务状态**：本模块只写审计与运行记录；状态推进只由报告医师的确认动作。
- 降级：调用失败时该条目标「未判定」，保留原文，交给确定性规则守门（decider 由调用方注入，
  本模块不 import engine，避免与映射引擎形成循环依赖）。
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field, ValidationError

from src import errors
from src.listener import retry
from src.state import models

LOG = logging.getLogger("ultrasound_qc.gateway")

DEFAULT_TIMEOUT = 15.0
PROTOCOL = "openai-compatible"          # 本轮只允许这一种协议
CHAT_PATH = "/chat/completions"

SYSTEM_PROMPT = (
    "你是超声报告条目对照的协办，只做条目与图像包的语义对应，不给诊断或治疗建议。"
    "输入是一条报告条目与同一检查图像包内的候选序列；输出 JSON，字段固定为 "
    "entry_id、mapped_instance_uid、confidence、basis。"
    "mapped_instance_uid 只能取候选中的 instance_uid，或字面量 NO_MATCH（无对应图像）。"
    "confidence 为 0 到 1。basis 用中文写判定依据，不超过 40 字。"
    "无法判定时输出 NO_MATCH 与 confidence 0，不要编造候选之外的编号。"
)


# ---------------------------------------------------------------- 结构化输入 / 输出规范

class CandidateInstance(BaseModel):
    """图像包内候选序列（权威口径来自 PACS 元数据，不猜缺失值）。"""

    instance_uid: str
    series_uid: str = ""
    series_description: str = ""


class EntryMappingInput(BaseModel):
    """结构化输入规范（对应源侧 args_schema）。"""

    entry_id: str
    entry_kind: str = Field(pattern=r"^(organ|finding|measure)$")
    entry_text: str
    accession: str
    report_version_id: str
    candidates: List[CandidateInstance] = Field(default_factory=list)

    def tool_call_id(self) -> str:
        return models.idempotency_key(self.accession, self.report_version_id, self.entry_id)


class EntryMappingOutput(BaseModel):
    """结构化输出规范：条目 → 图像 UID / 无对应图像，置信 0–1（对应源侧 0–1 概率输出）。"""

    entry_id: str
    mapped_instance_uid: str
    confidence: float = Field(ge=0.0, le=1.0)
    basis: str


# ---------------------------------------------------------------- 配置面（凭据从环境变量读）

@dataclass
class GatewayConfig:
    base_url: str
    api_key: str
    model: str
    timeout: float
    protocol: str = PROTOCOL

    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith(CHAT_PATH):
            return base
        if base.endswith("/v1"):
            return base + CHAT_PATH
        return base + "/v1" + CHAT_PATH


def resolve_config(env: Optional[Dict[str, str]] = None) -> GatewayConfig:
    """MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME / MODEL_TIMEOUT 全部从环境变量读。

    缺凭据即显式失败（AUTH_FAILED），不降级到匿名访问；缺模型名或超时非法同样显式报错。
    """
    env = env if env is not None else os.environ
    base_url = (env.get("MODEL_BASE_URL") or "").strip().rstrip("/")
    api_key = (env.get("MODEL_API_KEY") or "").strip()
    model = (env.get("MODEL_NAME") or "").strip()
    raw_timeout = (env.get("MODEL_TIMEOUT") or "").strip()
    if not base_url:
        raise errors.StoreError(errors.AUTH_FAILED, "环境变量 MODEL_BASE_URL 未设置")
    if not api_key:
        raise errors.StoreError(errors.AUTH_FAILED, "环境变量 MODEL_API_KEY 未设置")
    if not model:
        raise errors.StoreError(errors.EMPTY_FIELD, "环境变量 MODEL_NAME 未设置")
    timeout = DEFAULT_TIMEOUT
    if raw_timeout:
        try:
            timeout = float(raw_timeout)
        except ValueError:
            raise errors.StoreError(errors.INVALID_MEASURE, f"MODEL_TIMEOUT 不是数值：{raw_timeout}") from None
        if timeout <= 0:
            raise errors.StoreError(errors.INVALID_MEASURE, f"MODEL_TIMEOUT 必须为正数：{raw_timeout}")
    return GatewayConfig(base_url=base_url, api_key=api_key, model=model, timeout=timeout)


# ---------------------------------------------------------------- 审计元数据

@dataclass
class GatewayOutcome:
    request_id: str
    model: str
    started_at: str
    elapsed_ms: int
    http_status: Optional[int]
    parseable: bool
    degraded: bool
    error_code: Optional[str]
    attempts: int
    decision: Optional[EntryMappingOutput] = None
    entry_id: str = ""
    tool_call_id: str = ""
    rule_fallback: Optional[Tuple[str, float, str]] = None
    sleeps: List[float] = field(default_factory=list)

    def audit_row(self) -> Dict[str, object]:
        return {
            "request_id": self.request_id,
            "model_name": self.model,
            "started_at": self.started_at,
            "elapsed_ms": self.elapsed_ms,
            "http_status": self.http_status,
            "parseable": 1 if self.parseable else 0,
            "degraded": 1 if self.degraded else 0,
            "error_code": self.error_code,
            "attempt_count": self.attempts,
            "entry_id": self.entry_id,
            "tool_call_id": self.tool_call_id,
        }


def record_audit(conn, outcome: GatewayOutcome) -> Dict[str, object]:
    """调用审计落库（逐条可查）。只写审计表，不写业务状态。"""
    row = outcome.audit_row()
    conn.execute(
        "INSERT INTO model_calls (request_id, model_name, started_at, elapsed_ms, http_status, "
        "parseable, degraded, error_code, attempt_count, entry_id, tool_call_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (row["request_id"], row["model_name"], row["started_at"], row["elapsed_ms"], row["http_status"],
         row["parseable"], row["degraded"], row["error_code"], row["attempt_count"],
         row["entry_id"], row["tool_call_id"]),
    )
    conn.commit()
    return row


def audit_rows(conn, entry_id: Optional[str] = None) -> List[Dict[str, object]]:
    if entry_id:
        return models.query(conn, "SELECT * FROM model_calls WHERE entry_id = ? ORDER BY started_at", (entry_id,))
    return models.query(conn, "SELECT * FROM model_calls ORDER BY started_at")


# ---------------------------------------------------------------- 失败分类

class CallFailure(errors.StoreError):
    """调用失败：带已尝试次数、退避记录与 HTTP 状态码，供审计逐条核对是哪几次失败、返回了什么。"""

    def __init__(self, code: str, detail: str, attempts: int = 1,
                 sleeps: Optional[List[float]] = None, status: Optional[int] = None) -> None:
        super().__init__(code, detail)
        self.attempts = attempts
        self.sleeps = sleeps or []
        self.status = status


def classify_failure(exc: BaseException) -> str:
    """超时 / 不可达 / 非 2xx / 返回不可解析 / 结构化校验失败，逐类显式，不合并成「调用失败」。"""
    if isinstance(exc, errors.StoreError):
        return exc.code
    if isinstance(exc, httpx.TimeoutException):
        return errors.TIMEOUT
    if isinstance(exc, httpx.TransportError):
        return errors.MODEL_UNREACHABLE
    if isinstance(exc, ValidationError):
        return errors.SCHEMA_INVALID
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return errors.UNPARSEABLE_RESPONSE
    return errors.INTEGRITY_ERROR


# ---------------------------------------------------------------- 网关

class ModelGateway:
    """OpenAI-compatible 出站客户端（真实 httpx 请求）。

    transport / sleeper 可注入：测试用注入项验证退避与超时口径，产品代码没有「只适配替身」的分支。
    conn 用于审计落库；不传 conn 时只调用不落审计（调用方自行处理）。
    """

    def __init__(self, config: GatewayConfig, conn=None, *,
                 transport: Optional[httpx.BaseTransport] = None,
                 sleeper: Optional[Callable[[float], None]] = None) -> None:
        self.config = config
        self.conn = conn
        self.sleeper = sleeper or time.sleep
        self._client = httpx.Client(timeout=config.timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ModelGateway":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def headers(self) -> Dict[str, str]:
        """凭据位随请求发出（值来自环境变量 MODEL_API_KEY，不硬编码）。"""
        return {"Authorization": f"Bearer {self.config.api_key}", "Content-Type": "application/json"}

    def build_request_body(self, request: EntryMappingInput) -> Dict[str, object]:
        """OpenAI-compatible 请求体：model + messages（role/content）+ 结构化输出要求。"""
        user_prompt = (
            f"条目：{request.entry_kind}｜{request.entry_text}\n"
            f"检查号：{request.accession}｜报告版本：{request.report_version_id}\n"
            f"候选序列：{json.dumps([c.model_dump() for c in request.candidates], ensure_ascii=False)}"
        )
        return {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
        }

    def parse_response(self, payload: Dict[str, object]) -> EntryMappingOutput:
        """按 OpenAI-compatible 响应规范解析：choices[0].message.content 须是 JSON 且过结构化校验。

        解析失败即显式错误码（UNPARSEABLE_RESPONSE / SCHEMA_INVALID），不猜、不返回半成品。
        """
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise errors.StoreError(errors.UNPARSEABLE_RESPONSE, "响应缺少 choices")
        content = (choices[0] or {}).get("message", {}).get("content")
        if content is None:
            raise errors.StoreError(errors.UNPARSEABLE_RESPONSE, "响应缺少 choices[0].message.content")
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except json.JSONDecodeError as exc:
                raise errors.StoreError(errors.UNPARSEABLE_RESPONSE, f"content 不是 JSON：{exc}") from exc
        if not isinstance(content, dict):
            raise errors.StoreError(errors.UNPARSEABLE_RESPONSE, "content 不是 JSON 对象")
        try:
            return EntryMappingOutput.model_validate(content)
        except ValidationError as exc:
            raise errors.StoreError(errors.SCHEMA_INVALID, f"结构化校验失败：{exc}") from exc

    def _request(self, body: Dict[str, object]) -> Tuple[Dict[str, object], int, int, List[float]]:
        """一次出站 POST：连接类失败按源侧退避重试 3 次；业务性失败不重试。

        返回 (payload, http_status, attempts, sleeps)；每次失败都写日志，不静默跳过。
        """
        sleeps: List[float] = []
        last_code = errors.MODEL_UNREACHABLE
        for attempt in range(1, retry.MAX_ATTEMPTS + 1):
            try:
                resp = self._client.post(self.config.endpoint(), json=body, headers=self.headers())
            except httpx.TimeoutException as exc:
                last_code = errors.TIMEOUT
            except httpx.TransportError as exc:
                last_code = errors.MODEL_UNREACHABLE
            else:
                if resp.status_code in (401, 403):
                    raise CallFailure(errors.AUTH_FAILED, f"{self.config.endpoint()} 返回 {resp.status_code}",
                                      attempt, sleeps, resp.status_code)
                if resp.status_code >= 400:
                    raise CallFailure(errors.HTTP_ERROR, f"{self.config.endpoint()} 返回 {resp.status_code}",
                                      attempt, sleeps, resp.status_code)
                try:
                    payload = resp.json()
                except (json.JSONDecodeError, ValueError) as exc:
                    raise CallFailure(errors.UNPARSEABLE_RESPONSE, f"响应体不是 JSON：{exc}",
                                      attempt, sleeps, resp.status_code) from exc
                return payload, resp.status_code, attempt, sleeps
            LOG.warning("模型调用失败（第 %d/%d 次，%s）", attempt, retry.MAX_ATTEMPTS, last_code)
            if attempt >= retry.MAX_ATTEMPTS:
                break
            wait = retry.wait_seconds(attempt)
            sleeps.append(wait)
            self.sleeper(wait)
        raise CallFailure(last_code, f"连续 {retry.MAX_ATTEMPTS} 次调用失败", attempt, sleeps)

    def call(self, request: EntryMappingInput) -> GatewayOutcome:
        """跑一次调用并落审计；失败只分类与记账，不推进业务状态。"""
        started_at = models.now_iso()
        t0 = time.monotonic()
        outcome = GatewayOutcome(
            request_id=uuid.uuid4().hex, model=self.config.model, started_at=started_at,
            elapsed_ms=0, http_status=None, parseable=False, degraded=False, error_code=None,
            attempts=0, entry_id=request.entry_id, tool_call_id=request.tool_call_id(),
        )
        try:
            payload, status, attempts, sleeps = self._request(self.build_request_body(request))
            outcome.http_status, outcome.attempts, outcome.sleeps = status, attempts, sleeps
            decision = self.parse_response(payload)
            outcome.parseable = True
            outcome.decision = decision
        except errors.StoreError as exc:
            outcome.error_code = exc.code
            outcome.degraded = True
            outcome.attempts = getattr(exc, "attempts", 0) or 1
            outcome.sleeps = getattr(exc, "sleeps", [])
            if getattr(exc, "status", None) is not None:
                outcome.http_status = exc.status
            LOG.warning("条目 %s 判定失败：%s（第 %d 次，%s）", request.entry_id, exc.code,
                        outcome.attempts, outcome.error_code)
        outcome.elapsed_ms = int((time.monotonic() - t0) * 1000)
        if self.conn is not None:
            record_audit(self.conn, outcome)
        return outcome

    def degrade_to_rule(self, entry_row: Dict[str, object], instances: List[Dict[str, object]],
                        rule_decider: Callable, outcome: GatewayOutcome) -> Tuple[str, float, str]:
        """降级路径：条目标「未判定」，原文保留，交给确定性规则守门。

        只允许 待对照 → 未判定（标记，不是业务推进）；已确认 / 已回写 的行不被降级覆盖。
        规则守门结果落运行记录（decision_source='rule'），幂等键撞车即跳过，不重复写。
        """
        status = entry_row.get("status")
        if status == "待对照":
            self.conn.execute("UPDATE report_entries SET status = '未判定' WHERE entry_id = ?",
                              (entry_row["entry_id"],))
            self.conn.commit()
        elif status in ("已确认", "已回写"):
            LOG.warning("条目 %s 已是 %s，降级不覆盖业务状态", entry_row["entry_id"], status)

        mapped_uid, confidence, basis = rule_decider(self.conn, entry_row, instances)
        basis = f"模型不可达（{outcome.error_code}），走规则守门：{basis}"
        existing = models.query(self.conn, "SELECT * FROM tool_calls WHERE tool_call_id = ?",
                                (outcome.tool_call_id,))
        if not existing:
            self.conn.execute(
                "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
                "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (outcome.tool_call_id, entry_row["accession"], entry_row["report_version_id"],
                 entry_row["entry_id"], "rule_gate_fallback",
                 json.dumps({"entry_id": entry_row["entry_id"], "reason": outcome.error_code},
                            ensure_ascii=False),
                 f"{entry_row['entry_id']} -> {mapped_uid} ({basis})",
                 mapped_uid, "rule", confidence, basis, models.now_iso()),
            )
            self.conn.commit()
        return mapped_uid, confidence, basis

    def process_entry(self, entry_row: Dict[str, object], instances: List[Dict[str, object]],
                      rule_decider: Callable) -> GatewayOutcome:
        """一条条目跑一次：成功走模型判定，失败显式降级到规则守门（不推进业务状态）。"""
        request = EntryMappingInput(
            entry_id=entry_row["entry_id"], entry_kind=entry_row["entry_kind"],
            entry_text=entry_row["entry_text"], accession=entry_row["accession"],
            report_version_id=entry_row["report_version_id"],
            candidates=[{"instance_uid": i.get("instance_uid", ""),
                         "series_uid": i.get("series_uid", ""),
                         "series_description": i.get("series_description") or ""} for i in instances],
        )
        outcome = self.call(request)
        if outcome.degraded and self.conn is not None:
            outcome.rule_fallback = self.degrade_to_rule(entry_row, instances, rule_decider, outcome)
        return outcome

    # ---------------------------------------------------------------- Task 27：显式失败与恢复重跑

    def process_entry_strict(self, entry_row: Dict[str, object], instances: List[Dict[str, object]],
                             rule_decider: Callable) -> GatewayOutcome:
        """连接类失败退避 3 次后显式抛 `CallFailure`（不静默返回半成品）。

        抛错前仍完成降级：条目标「未判定」、原文保留、规则守门结果落运行记录、审计记账。
        `CallFailure` 带 attempts / sleeps / status，测试与日志可核对是哪三次失败。
        """
        outcome = self.process_entry(entry_row, instances, rule_decider)
        if outcome.error_code in (errors.MODEL_UNREACHABLE, errors.TIMEOUT):
            raise CallFailure(outcome.error_code,
                              f"连续 {outcome.attempts} 次调用失败（{outcome.error_code}）",
                              attempts=outcome.attempts, sleeps=outcome.sleeps, status=outcome.http_status)
        return outcome

    def replay_undetermined(self, entries: List[Dict[str, object]],
                            instances: List[Dict[str, object]], rule_decider: Callable
                            ) -> List[GatewayOutcome]:
        """模型恢复后重跑：按幂等键跳过已判定条目，只补跑未判定条目，不产生重复运行记录。"""
        outcomes: List[GatewayOutcome] = []
        for entry_row in entries:
            key = models.idempotency_key(entry_row["accession"], entry_row["report_version_id"],
                                         entry_row["entry_id"])
            existing = models.query(self.conn, "SELECT * FROM tool_calls WHERE tool_call_id = ?", (key,))
            if existing and existing[0]["name"] == TOOL_NAME:
                continue  # 已判定：按幂等键跳过，不重复调用、不重复写
            outcome = self.process_entry(entry_row, instances, rule_decider)
            if not outcome.degraded and outcome.decision is not None:
                upsert_model_record(self.conn, outcome, entry_row)
                if entry_row.get("status") in ("待对照", "未判定"):
                    self.conn.execute(
                        "UPDATE report_entries SET status = '待确认' WHERE entry_id = ?",
                        (entry_row["entry_id"],),
                    )
                    self.conn.commit()
            outcomes.append(outcome)
        return outcomes


TOOL_NAME = "entry_instance_mapping"


def upsert_model_record(conn, outcome: GatewayOutcome, entry_row: Dict[str, object]) -> str:
    """恢复重跑用：同一幂等键原位更新为模型判定，不新增行（无重复记录）。"""
    decision = outcome.decision
    if decision is None:
        return "skipped"
    args = json.dumps({"entry_id": entry_row["entry_id"], "reason": "recovered",
                       "evidence": decision.basis}, ensure_ascii=False, sort_keys=True)
    values = (
        TOOL_NAME, args,
        f"{entry_row['entry_id']} -> {decision.mapped_instance_uid} ({decision.basis})",
        decision.mapped_instance_uid, "model", decision.confidence, decision.basis, models.now_iso(),
    )
    existing = models.query(conn, "SELECT tool_call_id FROM tool_calls WHERE tool_call_id = ?",
                            (outcome.tool_call_id,))
    if existing:
        conn.execute(
            "UPDATE tool_calls SET name = ?, args = ?, content = ?, mapped_instance_uid = ?, "
            "decision_source = ?, confidence = ?, basis = ?, timestamp = ? WHERE tool_call_id = ?",
            (*values, outcome.tool_call_id),
        )
    else:
        conn.execute(
            "INSERT INTO tool_calls (tool_call_id, accession, report_version_id, entry_id, name, args, "
            "content, mapped_instance_uid, decision_source, confidence, basis, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (outcome.tool_call_id, entry_row["accession"], entry_row["report_version_id"],
             entry_row["entry_id"], *values),
        )
    conn.commit()
    return "updated" if existing else "inserted"
