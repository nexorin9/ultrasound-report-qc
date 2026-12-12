"""结构化错误码（本轮用到的部分）。

完整错误码表由后续任务固化并覆盖页面与日志；本模块先落数据层、实体绑定、事件与状态用到的码，
业务层只引用常量，不散落字符串字面量。
"""

from __future__ import annotations

# —— 数据层：脏行与解码 ——
EMPTY_FIELD = "EMPTY_FIELD"
INVALID_ENTRY_KIND = "INVALID_ENTRY_KIND"
INVALID_MEASURE = "INVALID_MEASURE"
TEXT_OFFSET_OUT_OF_RANGE = "TEXT_OFFSET_OUT_OF_RANGE"
DECODE_FAILED = "DECODE_FAILED"
INTEGRITY_ERROR = "INTEGRITY_ERROR"

# —— 实体绑定：权威键与歧义 ——
UNKNOWN_ACCESSION = "UNKNOWN_ACCESSION"
UNKNOWN_STUDY = "UNKNOWN_STUDY"
UNKNOWN_REPORT_VERSION = "UNKNOWN_REPORT_VERSION"
AMBIGUOUS_IMAGE_PACKAGE = "AMBIGUOUS_IMAGE_PACKAGE"
BINDING_MISMATCH = "BINDING_MISMATCH"
AMBIGUOUS_REPORT_VERSION = "AMBIGUOUS_REPORT_VERSION"
IMAGE_PACKAGE_EMPTY = "IMAGE_PACKAGE_EMPTY"

# —— 事件与映射（Task 3 主干）——
EVENT_MISSING_FIELD = "EVENT_MISSING_FIELD"
NO_MATCH = "NO_MATCH"

# —— 事件监听深度（Task 4）——
EVENT_DUPLICATE = "EVENT_DUPLICATE"          # 幂等键撞车：重复投递跳过并记日志
RECONNECT_FAILED = "RECONNECT_FAILED"        # 连续 3 次退避重试仍失败：显式报错，不静默

# —— PACS 读取（Task 5）——
AUTH_FAILED = "AUTH_FAILED"                  # 凭据缺失或 401：显式失败，不推进状态
HTTP_ERROR = "HTTP_ERROR"                    # 非 2xx：显式报错，不静默跳过
TIMEOUT = "TIMEOUT"                          # 单次请求超时（重试前）
REDACTION_UNAVAILABLE = "REDACTION_UNAVAILABLE"  # 元数据无脱敏标记：拒绝生成缩略图

# —— 模型网关（Task 6，单一 OpenAI-compatible 协议）——
MODEL_UNREACHABLE = "MODEL_UNREACHABLE"        # 连不上模型端点：显式失败，条目走规则守门
UNPARSEABLE_RESPONSE = "UNPARSEABLE_RESPONSE"  # 响应不是 JSON 或缺 choices：显式报错，不猜半成品
SCHEMA_INVALID = "SCHEMA_INVALID"              # 结构化输出字段校验失败：显式报错，不写业务状态

# —— 规则守门（Task 8）——
PROFILE_CONFIG_INVALID = "PROFILE_CONFIG_INVALID"  # 切面清单文件结构不合法：显式报错，不猜口径
PROFILE_COUNT_MISMATCH = "PROFILE_COUNT_MISMATCH"  # 图像包图像数与清单条目数不符：只告警，暂不判定缺项
MEASURE_NEGATIVE = "MEASURE_NEGATIVE"              # 测量值为负：显式拒绝，不静默改数
MEASURE_UNIT_MISSING = "MEASURE_UNIT_MISSING"      # 测量值缺单位：显式拒绝
MEASURE_UNIT_UNKNOWN = "MEASURE_UNIT_UNKNOWN"      # 单位不在院内单位表：显式拒绝

# —— 状态生命周期（Task 9/33/34/38）——
INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"   # 非法转换（已回写 → 待确认）
CONCURRENT_CONFLICT = "CONCURRENT_CONFLICT"             # 同一条目二次确认被拒
ROLE_DENIED = "ROLE_DENIED"                             # 越权确认/驳回

# —— 幂等与回写（Task 10/11/35/36/37）——
REPLAY_SKIPPED = "REPLAY_SKIPPED"                       # 幂等键命中：重放不重复写
WRITEBACK_FAILED = "WRITEBACK_FAILED"                   # 草稿回写失败：状态保持已确认
WRITEBACK_RETRY_EXHAUSTED = "WRITEBACK_RETRY_EXHAUSTED" # 连续失败 3 次停止自动重放
CONSISTENCY_DIFF = "CONSISTENCY_DIFF"                   # 状态/确认记录/出站日志三处不一致

# —— 事件规范与迟到图像包（Task 14/15）——
EVENT_SOURCE_UNKNOWN = "EVENT_SOURCE_UNKNOWN"           # EVENT_SOURCE 取值不在规范内
IMAGE_PACKAGE_PENDING = "IMAGE_PACKAGE_PENDING"         # 报告已到、图像包未到达：不猜、不推进
REBIND_MISMATCH = "REBIND_MISMATCH"                     # 图像包 UID 不属于该检查号：拒绝绑定

# —— 映射深度（Task 24/31/32）——
HALLUCINATED_UID = "HALLUCINATED_UID"                   # UID 不属于本检查图像包集合
TEXT_OFFSET_MISMATCH = "TEXT_OFFSET_MISMATCH"           # 回核：text_offset 与原文切片不符
PROFILE_DUPLICATE_ITEM = "PROFILE_DUPLICATE_ITEM"       # 切面清单重复条目：拒绝
PROFILE_EMPTY = "PROFILE_EMPTY"                         # 空清单：只提示口径未确认，不判定
PROFILE_INVALID_ORGAN = "PROFILE_INVALID_ORGAN"         # 非法 organ 值：拒绝
MEASURE_UNIT_MISMATCH = "MEASURE_UNIT_MISMATCH"         # 单位与条目类型不符：拒绝

# —— 连接工厂 ——
PG_DRIVER_MISSING = "PG_DRIVER_MISSING"


class StoreError(Exception):
    """数据层显式错误：带错误码，调用方据此落告警，不静默改数据。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
