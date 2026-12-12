"""Task 17 · WADO-RS 多序列逐帧解码与窗宽窗位。

口径（对应 task.json Task 17 / 源侧 pydicom.dcmread + _apply_windowing）：
- 同一 study 的多序列逐 series、逐 instance 解码；缺 window_center / window_width 走产品
  默认值（400 / 1600）并**显式告警**，不静默猜值。
- 解码失败（传输语法不支持 / 帧损坏）记 DECODE_FAILED，条目留在「待对照」，不推进状态。
- **原帧供判定、缩略图供页面，两者不混用**：本模块产出的是 DecodedFrame（含原始像素的
  Dataset 与元数据），页面显示只走 src/pacs/thumbnail.py 生成的本地 PNG。
- 真实规模（200+ instance）跑完给出可核对的解码计数与告警计数。

本层只读：不写库、不改 report_entries 的 status。告警可经 warning_sink 回调落库
（调用方决定写到哪张表），结构化日志同时可见。frame_fetcher 可注入仅供测试，
产品默认走 WadoClient.fetch_instance 的真实出站调用。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from src import errors
from src.pacs import client as pacs_client

LOG = logging.getLogger("ultrasound_qc.pacs.decode")

# errors.py 暂无「缺窗宽窗位走默认」专用常量：此处用字符串字面量，汇报中已标注需补码。
WINDOW_DEFAULT_WARNING = "WINDOW_DEFAULT"

# warning_sink(code, detail, accession, series_uid, instance_uid)：调用方据此落 gate_warnings 等。
WarningSink = Callable[[str, str, str, str, str], None]
# frame_fetcher(study_uid, series_uid, instance_uid) -> Dataset；默认 WadoClient.fetch_instance。
FrameFetcher = Callable[[str, str, str], object]


@dataclass
class DecodedFrame:
    """一帧原图：供判定用，含原始 Dataset 与元数据，不是页面显示图。"""

    study_uid: str
    series_uid: str
    instance_uid: str
    dataset: object
    window: Dict[str, int]
    original_url: str = ""
    metadata: Dict[str, str] = field(default_factory=dict)

    @property
    def used_default_window(self) -> bool:
        return bool(self.window.get("used_default"))


@dataclass
class DecodeFailure:
    """一帧解码失败：带错误码，条目保留未判定，不推进状态。"""

    series_uid: str
    instance_uid: str
    code: str
    detail: str


def _warn(code: str, detail: str, *, accession: str, series_uid: str, instance_uid: str,
          warning_sink: Optional[WarningSink]) -> Dict[str, str]:
    entry = {"code": code, "detail": detail, "accession": accession,
             "series_uid": series_uid, "instance_uid": instance_uid}
    LOG.warning("解码告警 %s：%s（series=%s, instance=%s）", code, detail, series_uid, instance_uid)
    if warning_sink is not None:
        warning_sink(code, detail, accession, series_uid, instance_uid)
    return entry


def decode_study(client: object, study_uid: str, *, accession: str = "",
                 declared_count: Optional[int] = None,
                 frame_fetcher: Optional[FrameFetcher] = None,
                 warning_sink: Optional[WarningSink] = None) -> Dict[str, object]:
    """逐 series、逐 instance 解码一个 study。

    返回解码计数、告警计数与失败清单，三者可核对；不写任何业务状态。
    frame_fetcher / warning_sink 仅为测试注入点，产品默认走真实出站客户端。
    """
    study = client.fetch_study(study_uid, declared_count=declared_count)
    series_list: List[Dict[str, object]] = list(study.get("series") or [])
    fetch: FrameFetcher = frame_fetcher or client.fetch_instance

    frames: List[DecodedFrame] = []
    failures: List[DecodeFailure] = []
    warnings: List[Dict[str, str]] = []
    instance_total = 0

    for series in series_list:
        series_uid = str(series.get("series_uid") or "")
        meta: Dict[str, str] = dict(series.get("metadata") or {})
        for inst in series.get("instances") or []:
            instance_total += 1
            inst_meta: Dict[str, str] = dict(inst)
            instance_uid = str(inst_meta.get("instance_uid") or "")

            # 窗宽窗位：实例级可覆盖序列级；缺失走默认并显式告警（resolve_window 内部也记日志）。
            window_meta = {
                "window_center": inst_meta.get("window_center") or meta.get("window_center"),
                "window_width": inst_meta.get("window_width") or meta.get("window_width"),
            }
            window = pacs_client.resolve_window(window_meta, label=f"{series_uid}/{instance_uid}")
            if window["used_default"]:
                warnings.append(_warn(
                    WINDOW_DEFAULT_WARNING,
                    "缺窗宽窗位，走默认值 %d/%d" % (window["window_center"], window["window_width"]),
                    accession=accession, series_uid=series_uid, instance_uid=instance_uid,
                    warning_sink=warning_sink,
                ))

            try:
                ds = fetch(study_uid, series_uid, instance_uid)
            except errors.StoreError as exc:
                failures.append(DecodeFailure(series_uid, instance_uid, exc.code, exc.detail))
                LOG.warning("实例解码失败 %s：%s（series=%s, instance=%s）",
                            exc.code, exc.detail, series_uid, instance_uid)
                continue
            except Exception as exc:  # 传输语法不支持 / 损坏帧等：统一按 DECODE_FAILED 口径
                failures.append(DecodeFailure(series_uid, instance_uid, errors.DECODE_FAILED, str(exc)))
                LOG.warning("实例解码失败 %s：%s（series=%s, instance=%s）",
                            errors.DECODE_FAILED, exc, series_uid, instance_uid)
                continue
            if ds is None:
                failures.append(DecodeFailure(series_uid, instance_uid, errors.DECODE_FAILED, "解码器返回空帧"))
                continue

            frames.append(DecodedFrame(
                study_uid=study_uid, series_uid=series_uid, instance_uid=instance_uid,
                dataset=ds, window=window,
                original_url=str(inst_meta.get("original_url") or ""), metadata=inst_meta,
            ))

    decoded = len(frames)
    failed = len(failures)
    summary = {
        "study_uid": study_uid,
        "accession": accession,
        "package": study.get("package") or {},
        "series_count": len(series_list),
        "instance_count": instance_total,
        "decoded": decoded,
        "failed": failed,
        "warning_count": len(warnings),
        "frames": frames,
        "failures": [f.__dict__ for f in failures],
        "warnings": warnings,
        # 原帧供判定、缩略图供页面：给出判定用帧的 UID 清单，页面显示图由 thumbnail 模块另行生成。
        "decision_frame_uids": [f.instance_uid for f in frames],
        "state_advanced": False,
    }
    LOG.info("解码跑批完成：study=%s，instance=%d，decoded=%d，failed=%d，warnings=%d",
             study_uid, instance_total, decoded, failed, len(warnings))
    return summary


def run_batch(study_client_pairs: List[Tuple[object, str, str]], **kwargs) -> Dict[str, object]:
    """多 study 跑批：汇总解码计数与告警计数，便于真实规模核对。

    study_client_pairs 元素为 (client, study_uid, accession)；kwargs 透传给 decode_study。
    """
    totals = {"studies": 0, "series": 0, "instances": 0, "decoded": 0, "failed": 0,
              "warnings": 0, "per_study": []}
    for client, study_uid, accession in study_client_pairs:
        result = decode_study(client, study_uid, accession=accession, **kwargs)
        totals["studies"] += 1
        totals["series"] += int(result["series_count"])
        totals["instances"] += int(result["instance_count"])
        totals["decoded"] += int(result["decoded"])
        totals["failed"] += int(result["failed"])
        totals["warnings"] += int(result["warning_count"])
        totals["per_study"].append({
            "study_uid": study_uid, "accession": accession,
            "instances": result["instance_count"], "decoded": result["decoded"],
            "failed": result["failed"], "warnings": result["warning_count"],
        })
    if totals["decoded"] + totals["failed"] != totals["instances"]:
        LOG.error("解码计数不一致：decoded=%d + failed=%d != instances=%d",
                  totals["decoded"], totals["failed"], totals["instances"])
    return totals
