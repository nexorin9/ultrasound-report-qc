"""WADO-RS 客户端（对应源侧 quickstart.py 的 @retry 与 encode_image 显式失败）。

凭据从环境变量读：PACS_BASE_URL、PACS_CLIENT_ID，不硬编码；测试不连真实生产库。
无凭据即显式失败（AUTH_FAILED），调用方据此告警。本模块只读取，不推进业务状态：
取图失败时条目仍留在「待对照」，状态由报告医师的确认动作推进。

取原图（供判定）与取显示图（供页面）分开：本模块返回原图 URL 与元数据，
页面只用 src/pacs/thumbnail.py 生成的本地缩略图，两者不混用。
"""

from __future__ import annotations

import logging
import os
import time
from io import BytesIO
from typing import Callable, Dict, List, Optional

import httpx
import pydicom

from src import errors
from src.listener import retry
from src.state import models

LOG = logging.getLogger("ultrasound_qc.pacs")

ACCEPT_JSON = "application/json"
ACCEPT_DICOM = "application/dicom"
DEFAULT_TIMEOUT = 10.0

# 字段规范：DICOM tag（十六进制）→ 本项目字段名，与 spec.md「最小数据格式与字段要求」图像包一行一致。
TAG_FIELDS = {
    "0020000D": "study_uid",
    "0020000E": "series_uid",
    "00080018": "instance_uid",
    "00080020": "study_date",
    "00080021": "series_date",
    "00081030": "series_description",
    "00100040": "device_manufacturer",
    "00100050": "device_model",
    "00300010": "window_center",
    "00300011": "window_width",
    "00280211": "patient_identity_removed",
    "00100010": "patient_name",
}
PACKAGE_FIELDS = ("study_uid", "series_uid", "instance_uid", "instance_count",
                  "acquired_at", "device_manufacturer", "device_model",
                  "window_center", "window_width")

# 缺可选字段时走的产品默认显示参数（不是院内口径）：走默认值即显式告警，不静默。
DEFAULT_WINDOW_CENTER = 400
DEFAULT_WINDOW_WIDTH = 1600


def resolve_credentials(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """凭据一律从环境变量读；缺任何一项即显式失败（不猜、不降级到匿名访问）。"""
    env = env if env is not None else os.environ
    base_url = (env.get("PACS_BASE_URL") or "").strip().rstrip("/")
    client_id = (env.get("PACS_CLIENT_ID") or "").strip()
    if not base_url:
        LOG.error("PACS 凭据错误 %s：环境变量 PACS_BASE_URL 未设置（不降级到样例投递）", errors.AUTH_FAILED)
        raise errors.StoreError(errors.AUTH_FAILED, "环境变量 PACS_BASE_URL 未设置")
    if not client_id:
        LOG.error("PACS 凭据错误 %s：环境变量 PACS_CLIENT_ID 未设置（不降级到样例投递）", errors.AUTH_FAILED)
        raise errors.StoreError(errors.AUTH_FAILED, "环境变量 PACS_CLIENT_ID 未设置")
    return {"base_url": base_url, "client_id": client_id}


def normalize_metadata(raw: Dict) -> Dict[str, str]:
    """DICOMweb metadata（tag 十六进制为键）→ 本项目字段名；单值数组取首值，不猜缺失值。"""
    out: Dict[str, str] = {}
    for tag, field in TAG_FIELDS.items():
        value = raw.get(tag)
        if value is None:
            continue
        if isinstance(value, list):
            value = value[0] if value else None
        if value is None or value == "":
            continue
        out[field] = str(value)
    return out


def resolve_window(metadata: Dict[str, str], *, label: str = "") -> Dict[str, int]:
    """window_center / window_width 为可选字段：缺失时走默认值并记显式告警。"""
    center = metadata.get("window_center")
    width = metadata.get("window_width")
    used_default = False
    if center is None:
        center = DEFAULT_WINDOW_CENTER
        used_default = True
        LOG.warning("缺 window_center，走默认值 %d%s", center, f"（{label}）" if label else "")
    if width is None:
        width = DEFAULT_WINDOW_WIDTH
        used_default = True
        LOG.warning("缺 window_width，走默认值 %d%s", width, f"（{label}）" if label else "")
    return {"window_center": int(center), "window_width": int(width), "used_default": used_default}


def check_instance_count(package: Dict[str, str], instances: List[Dict[str, str]], *, label: str = "") -> bool:
    """数量校验（对应源侧 get_cases 分页拉取后数量不符即告警）：不符即显式告警，不静默通过。"""
    declared = int(package.get("instance_count") or 0)
    actual = len(instances)
    if declared != actual:
        LOG.warning("图像包数量不符：声明 %d，实际 %d%s", declared, actual, f"（{label}）" if label else "")
        return False
    return True


class WadoClient:
    """DICOMweb WADO-RS 出站客户端（真实 httpx 请求）。

    transport / sleeper 可注入：测试用注入项验证退避与超时，产品代码没有「只适配替身」的分支。
    """

    def __init__(self, base_url: str, client_id: str, *, timeout: float = DEFAULT_TIMEOUT,
                 transport: Optional[httpx.BaseTransport] = None,
                 sleeper: Optional[Callable[[float], None]] = None,
                 error_sink: Optional[Callable[[str, str, str], None]] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.timeout = timeout
        self.sleeper = sleeper or time.sleep
        # 错误落点（可选，仅注入）：结构化日志必写；调用方可把错误码写进 gate_warnings 供页面告警查。
        self.error_sink = error_sink
        self._client = httpx.Client(timeout=timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "WadoClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def headers(self) -> Dict[str, str]:
        """凭据位随请求发出（不硬编码：值来自环境变量 PACS_CLIENT_ID，经 resolve_credentials 传入）。"""
        return {"Authorization": f"Bearer {self.client_id}"}

    def _report_error(self, code: str, detail: str, path: str) -> None:
        """错误码两处可见：结构化日志必写；error_sink 注入后同步给页面告警源。"""
        LOG.error("PACS 错误 %s：%s（路径 %s）", code, detail, path)
        if self.error_sink is not None:
            self.error_sink(code, detail, path)

    def _request(self, path: str, accept: str):
        """一次 GET，四类错误分码显式报错（不静默）：

        - 401 / 403 → AUTH_FAILED（业务性失败，不重试）
        - 其他非 2xx → HTTP_ERROR（业务性失败，不重试）
        - 超时 → TIMEOUT（可重试，退避 3 次后显式失败）
        - 连接不可达 → RECONNECT_FAILED（可重试，退避 3 次后显式失败）
        """
        last_kind: Dict[str, Optional[str]] = {"code": None}

        def attempt():
            try:
                resp = self._client.get(f"{self.base_url}{path}", headers={"Accept": accept, **self.headers()})
            except httpx.TimeoutException as exc:
                last_kind["code"] = errors.TIMEOUT
                raise ConnectionError(f"{errors.TIMEOUT}：{exc}") from exc
            except httpx.TransportError as exc:
                last_kind["code"] = errors.RECONNECT_FAILED
                raise ConnectionError(f"连接不可达：{exc}") from exc
            if resp.status_code in (401, 403):
                raise errors.StoreError(errors.AUTH_FAILED, f"{path} 返回 {resp.status_code}")
            if resp.status_code >= 400:
                raise errors.StoreError(errors.HTTP_ERROR, f"{path} 返回 {resp.status_code}")
            return resp

        try:
            return retry.call_with_backoff(attempt, sleeper=self.sleeper, label=path)
        except errors.StoreError as exc:
            if exc.code == errors.RECONNECT_FAILED and last_kind["code"] == errors.TIMEOUT:
                self._report_error(errors.TIMEOUT, f"{path} 请求超时", path)
                raise errors.StoreError(errors.TIMEOUT, f"{path} 请求超时（退避 3 次后失败）") from exc
            self._report_error(exc.code, exc.detail, path)
            raise

    def fetch_study(self, study_uid: str, *, declared_count: Optional[int] = None) -> Dict[str, object]:
        """读 study 元数据，返回图像包（spec 字段规范）与各 series 的 instance 清单。

        declared_count 是事件里声明的实例数（权威口径来自投递方）：给了就与实际数量核对，不符即显式告警。
        """
        payload = self._request(f"/studies/{study_uid}", ACCEPT_JSON).json()
        entries = payload if isinstance(payload, list) else [payload]
        series_list: List[Dict[str, object]] = []
        for item in entries:
            meta = normalize_metadata(item.get("metadata") or {})
            instances = [normalize_metadata(i.get("metadata") or {}) for i in (item.get("instances") or [])]
            for inst in instances:
                inst["original_url"] = str(item.get("url") or "") + f"/instances/{inst.get('instance_uid', '')}"
            series_list.append({"series_uid": meta.get("series_uid", ""), "metadata": meta, "instances": instances})
        first = series_list[0]["metadata"] if series_list else {}
        package = {
            "study_uid": first.get("study_uid") or study_uid,
            "series_uid": first.get("series_uid", ""),
            "instance_uid": (series_list[0]["instances"][0].get("instance_uid", "")
                             if series_list and series_list[0]["instances"] else ""),
            "instance_count": sum(len(s["instances"]) for s in series_list),
            "acquired_at": first.get("series_date") or first.get("study_date") or "",
            "device_manufacturer": first.get("device_manufacturer", ""),
            "device_model": first.get("device_model", ""),
            "window_center": first.get("window_center"),
            "window_width": first.get("window_width"),
        }
        all_instances = [i for s in series_list for i in s["instances"]]
        if declared_count is not None:
            check_instance_count({"instance_count": declared_count}, all_instances, label=study_uid)
        return {"package": package, "series": series_list}

    def fetch_instance(self, study_uid: str, series_uid: str, instance_uid: str):
        """取原帧（供判定）：返回 pydicom Dataset；解不开即显式报错，不返回半成品。"""
        raw = self._request(f"/studies/{study_uid}/series/{series_uid}/instances/{instance_uid}", ACCEPT_DICOM).content
        ds = decode_instance(raw)
        if ds is None:
            raise errors.StoreError(errors.DECODE_FAILED, f"实例 {instance_uid} 解码失败")
        return ds


def decode_instance(raw: bytes):
    """对应源侧 encode_image 的失败口径：出错返回 None（显式），不静默返回空图。"""
    try:
        return pydicom.dcmread(BytesIO(raw))
    except Exception as exc:
        LOG.warning("实例解码失败：%s", exc)
        return None


def record_service_error(conn, accession: str, code: str, detail: str, *, path: str = "") -> None:
    """PACS 错误落 gate_warnings（页面告警读同一张表）+ 结构化日志。

    与 _report_error 的日志同源：同一错误码在日志与页面告警两处可见。
    UNIQUE 幂等，重放不重复写；只记告警，不推进业务状态。
    """
    LOG.error("PACS 服务错误 %s：%s（检查号 %s，路径 %s）", code, detail, accession, path)
    if conn is None or not accession:
        return
    conn.execute(
        "INSERT OR IGNORE INTO gate_warnings (accession, warning_code, detail, profile_name, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (accession, code, detail, None, models.now_iso()),
    )
    conn.commit()


def build_client(env: Optional[Dict[str, str]] = None, *, transport=None, sleeper=None,
                 error_sink: Optional[Callable[[str, str, str], None]] = None) -> WadoClient:
    """从环境变量构造客户端（凭据位：PACS_BASE_URL / PACS_CLIENT_ID）。"""
    creds = resolve_credentials(env)
    return WadoClient(creds["base_url"], creds["client_id"], transport=transport,
                      sleeper=sleeper, error_sink=error_sink)
