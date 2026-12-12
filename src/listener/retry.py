"""断线重连与退避（对应源侧 @retry(wait_exponential, stop_after_attempt(3))）。

源产品主路径的失败处理口径：一次请求失败后按指数退避重试，最多 3 次；重试耗尽即显式抛错，
不静默吞掉。本模块把这条口径落到事件监听上：投递或处理一条事件时连接断开 → 退避重连；
耗尽后返回显式错误码（RECONNECT_FAILED），事件仍留在队列里可继续，条目状态不被改写。

参数与源侧逐字一致：multiplier=1、min=4、max=10、stop_after_attempt(3)。
sleeper 可注入（测试传记录型函数，不真的睡 4 秒；生产默认 time.sleep）。
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from src import errors
from src.state import models

LOG = logging.getLogger("ultrasound_qc.listener")

BACKOFF_MULTIPLIER = 1
BACKOFF_MIN_SECONDS = 4
BACKOFF_MAX_SECONDS = 10
MAX_ATTEMPTS = 3
# 判为「可重试」的失败：只有连接类失败。业务性失败（缺字段、歧义绑定）不重试，直接显式报错。
RETRYABLE_ERRORS = (ConnectionError, OSError)


def wait_seconds(attempt: int) -> float:
    """第 attempt 次失败后的退避时长，与源侧 wait_exponential(multiplier=1, min=4, max=10) 同口径。

    第 1 次失败 → 4 秒；第 2 次失败 → 4 秒；第 3 次失败即停止（不再退避）。
    """
    return min(BACKOFF_MAX_SECONDS, max(BACKOFF_MIN_SECONDS, BACKOFF_MULTIPLIER * 2 ** attempt))


def call_with_backoff(fn: Callable, *, attempts: int = MAX_ATTEMPTS,
                      sleeper: Optional[Callable[[float], None]] = None,
                      label: str = "") -> object:
    """执行 fn，连接类失败按指数退避重试；耗尽后显式抛 StoreError(RECONNECT_FAILED)。

    失败不静默：每次失败与每次退避都写日志，调用方拿到的是显式错误码，不是「悄悄跳过」。
    """
    sleeper = sleeper or time.sleep
    last: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except RETRYABLE_ERRORS as exc:
            last = exc
            LOG.warning("断线（第 %d/%d 次）%s：%s", attempt, attempts, label or "调用", exc)
            if attempt >= attempts:
                break
            wait = wait_seconds(attempt)
            LOG.info("退避 %.1f 秒后重连（第 %d 次）", wait, attempt + 1)
            sleeper(wait)
    raise errors.StoreError(errors.RECONNECT_FAILED, f"连续 {attempts} 次失败：{last}")


def probe_connection(conn) -> object:
    """探活：一次轻量查询。解不开即视为断线（不猜连接状态）。"""
    conn.execute("SELECT 1").fetchone()
    return conn


def reconnect(conn, *, attempts: int = MAX_ATTEMPTS,
             sleeper: Optional[Callable[[float], None]] = None,
             probe: Callable = probe_connection) -> object:
    """重连：探活失败即按退避重试；耗尽后显式报错，调用方据此告警而不是继续跑。

    重连走同一连接工厂（models.connect / DB_PATH），业务层不写第二套连接。
    """
    def attempt() -> object:
        try:
            return probe(conn)
        except RETRYABLE_ERRORS:
            raise
        except Exception as exc:  # 连接已关闭 / 驱动层报错：同样按断线处理
            raise ConnectionError(str(exc)) from exc

    return call_with_backoff(attempt, attempts=attempts, sleeper=sleeper, label="重连")
