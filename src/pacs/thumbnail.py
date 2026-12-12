"""缩略图（页面显示用，160×120 PNG）。

两条口径来自参考实现的机制：
1. 幂等落盘（对应源侧 save_figure「目标已存在即跳过」）：同一检查同一实例第二次跑不重复生成。
2. 显示与判定分离：本模块只产出页面显示图；判定用 src/pacs/client.py 取回的原帧与元数据，两者不混用。

脱敏口径：优先读元数据脱敏标记（PatientIdentityRemoved）。标记不可用时**拒绝生成**并显式报错
（REDACTION_UNAVAILABLE），不写文件、不推进状态——像素内可能带患者姓名与日期，宁可不显示也不猜。

窗宽窗位按源侧 _apply_windowing 同口径（clip 后线性拉伸到 0–255）；缺可选字段走默认值并显式告警。
不引入 numpy：像素按原始字节用 array 模块处理，保持依赖清单不变。
"""

from __future__ import annotations

import array
import logging
import os
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from PIL import Image

from src import errors
from src.pacs import client as pacs_client
from src.pacs import storage as pacs_storage
from src.state import models

LOG = logging.getLogger("ultrasound_qc.pacs.thumbnail")

THUMB_WIDTH = 160
THUMB_HEIGHT = 120
REDACTION_FLAG = "YES"

# 缓存上限（MB）：按最久未用淘汰，淘汰逐条写日志（不静默删除）。
THUMB_CACHE_MAX_MB_ENV = "THUMB_CACHE_MAX_MB"
DEFAULT_THUMB_CACHE_MAX_MB = 10.0


def cache_dir_for(cache_dir: Path, accession: str) -> Path:
    """按检查缓存（一个检查一个目录），便于按检查号核对与清理。"""
    accession = (accession or "").strip()
    if not accession:
        raise errors.StoreError(errors.EMPTY_FIELD, "缩略图缓存需要检查号")
    path = Path(cache_dir) / accession
    path.mkdir(parents=True, exist_ok=True)
    return path


def thumbnail_path(cache_dir: Path, accession: str, instance_uid: str) -> Path:
    instance_uid = (instance_uid or "").strip()
    if not instance_uid:
        raise errors.StoreError(errors.EMPTY_FIELD, "缩略图缓存需要实例 UID")
    return cache_dir_for(cache_dir, accession) / f"{instance_uid}.png"


def redaction_status(ds) -> Dict[str, object]:
    """脱敏判定：只认元数据标记，不读像素内容猜姓名。"""
    flag = str(getattr(ds, "PatientIdentityRemoved", "") or "").strip().upper()
    name = str(getattr(ds, "PatientName", "") or "").strip()
    date = str(getattr(ds, "StudyDate", "") or getattr(ds, "SeriesDate", "") or "").strip()
    return {"flag": flag, "flag_ok": flag == REDACTION_FLAG, "patient_name": name, "has_date": bool(date)}


def check_redaction(ds) -> Dict[str, object]:
    """优先读元数据脱敏标记；不可用即显式拒绝（不生成、不落盘）。"""
    status = redaction_status(ds)
    if status["flag_ok"]:
        return status
    detail = "元数据无脱敏标记"
    if status["patient_name"]:
        detail += "，且像素侧可能带患者姓名"
    if status["has_date"]:
        detail += "，且可能带日期"
    LOG.warning("拒绝生成缩略图（%s）：%s", errors.REDACTION_UNAVAILABLE, detail)
    raise errors.StoreError(errors.REDACTION_UNAVAILABLE, detail)


def _pixel_values(raw: bytes, bits_stored: int, signed: bool) -> array.array:
    if bits_stored <= 8:
        return array.array("b" if signed else "B", raw)
    values = array.array("h" if signed else "H", raw)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def apply_windowing(raw: bytes, rows: int, cols: int, center: int, width: int,
                   *, bits_stored: int = 8, signed: bool = False) -> bytes:
    """与源侧 _apply_windowing 同口径：clip 到 [center-width/2, center+width/2] 后线性拉伸到 0–255。"""
    if width <= 0:
        raise errors.StoreError(errors.INVALID_MEASURE, f"window_width 非法：{width}")
    lo = center - width // 2
    hi = center + width // 2
    values = _pixel_values(raw, bits_stored, signed)
    expected = rows * cols
    if len(values) < expected:
        raise errors.StoreError(errors.DECODE_FAILED, f"像素长度 {len(values)} 小于 {rows}×{cols}")
    return bytes(int(round((min(max(v, lo), hi) - lo) / width * 255)) for v in values[:expected])


def render_thumbnail(ds, out_path: Path, *, cache_dir: Optional[Path] = None,
                     conn=None) -> Dict[str, object]:
    """生成 160×120 PNG；目标已存在即跳过（幂等）。脱敏标记不可用时拒绝并显式报错。

    conn 可选：传入时登记 thumb_cache_index（命中也刷新 last_used_at，供最久未用淘汰）。
    """
    out_path = Path(out_path)
    status = check_redaction(ds)
    accession = out_path.parent.name  # cache_dir_for 以检查号为目录名
    if out_path.exists():
        LOG.info("缩略图已存在，跳过：%s", out_path)
        touch_cache_index(conn, accession, out_path, out_path.stat().st_size)
        return {"path": str(out_path), "generated": False, "skipped": True, "redaction": status}

    rows = int(getattr(ds, "Rows", 0) or 0)
    cols = int(getattr(ds, "Columns", 0) or 0)
    if rows <= 0 or cols <= 0:
        raise errors.StoreError(errors.DECODE_FAILED, f"像素尺寸非法：{rows}×{cols}")
    raw = getattr(ds, "PixelData", None)
    if not raw:
        raise errors.StoreError(errors.IMAGE_PACKAGE_EMPTY, "实例无像素数据")

    window = pacs_client.resolve_window(
        {"window_center": getattr(ds, "WindowCenter", None), "window_width": getattr(ds, "WindowWidth", None)},
        label=str(getattr(ds, "SOPInstanceUID", "") or out_path.name),
    )
    gray = apply_windowing(bytes(raw), rows, cols, window["window_center"], window["window_width"],
                           bits_stored=int(getattr(ds, "BitsStored", 8) or 8),
                           signed=int(getattr(ds, "PixelRepresentation", 0) or 0) == 1)
    img = Image.frombytes("L", (cols, rows), gray).resize((THUMB_WIDTH, THUMB_HEIGHT))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    touch_cache_index(conn, accession, out_path, out_path.stat().st_size)
    return {"path": str(out_path), "generated": True, "skipped": False, "redaction": status,
            "size": [THUMB_WIDTH, THUMB_HEIGHT], "window": window}


def render_for_package(cache_dir: Path, accession: str, datasets: Iterable, *,
                       conn=None, max_mb: Optional[float] = None) -> Dict[str, object]:
    """按检查批量生成（幂等）：返回生成数、跳过数与显式拒绝清单。

    conn 可选：登记缓存索引并执行超限淘汰（淘汰逐条写日志，不静默删除）。
    """
    out_dir = cache_dir_for(cache_dir, accession)
    generated: List[str] = []
    skipped: List[str] = []
    refused: List[Dict[str, str]] = []
    for ds in datasets:
        target = out_dir / f"{getattr(ds, 'SOPInstanceUID', '') or ''}.png"
        try:
            result = render_thumbnail(ds, target, conn=conn)
        except errors.StoreError as exc:
            refused.append({"instance_uid": str(getattr(ds, "SOPInstanceUID", "") or ""), "code": exc.code,
                            "detail": exc.detail})
            continue
        (generated if result["generated"] else skipped).append(result["path"])
    eviction = enforce_cache_limit(conn, out_dir, max_mb=max_mb) if conn is not None else {"evicted": []}
    return {"accession": accession, "cache_dir": str(out_dir), "generated": generated,
            "skipped": skipped, "refused": refused, "evicted": eviction.get("evicted", [])}


# —— Task 20：缓存索引、最久未用淘汰与日志 ——


def thumb_cache_max_mb(env: Optional[Dict[str, str]] = None) -> float:
    """缓存上限：THUMB_CACHE_MAX_MB 环境变量优先，缺省用产品默认值。"""
    env = env if env is not None else os.environ
    raw = (env.get(THUMB_CACHE_MAX_MB_ENV) or "").strip()
    if not raw:
        return DEFAULT_THUMB_CACHE_MAX_MB
    try:
        value = float(raw)
    except ValueError as exc:
        raise errors.StoreError(errors.INVALID_MEASURE, f"{THUMB_CACHE_MAX_MB_ENV} 非法：{raw}") from exc
    if value <= 0:
        raise errors.StoreError(errors.INVALID_MEASURE, f"{THUMB_CACHE_MAX_MB_ENV} 必须为正：{raw}")
    return value


def touch_cache_index(conn, accession: str, cache_path: Path, size_bytes: int) -> None:
    """登记/刷新缓存索引；命中也刷新 last_used_at，作为最久未用淘汰的依据。"""
    if conn is None:
        return
    conn.execute(
        "INSERT INTO thumb_cache_index (accession, cache_path, size_bytes, last_used_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(accession, cache_path) DO UPDATE SET "
        "size_bytes = excluded.size_bytes, last_used_at = excluded.last_used_at",
        (accession, str(cache_path), int(size_bytes), models.now_iso()),
    )
    conn.commit()


def enforce_cache_limit(conn, cache_dir: Path, *, max_mb: Optional[float] = None,
                        storage: Optional[pacs_storage.StorageBackend] = None) -> Dict[str, object]:
    """超过上限时按最久未用淘汰：每淘汰一条删文件 + 删索引 + 写一条日志（不静默删除）。"""
    if conn is None:
        return {"evicted": [], "total_bytes": 0, "limit_bytes": 0}
    limit_mb = thumb_cache_max_mb() if max_mb is None else float(max_mb)
    limit_bytes = int(limit_mb * 1024 * 1024)
    rows = models.query(conn, "SELECT * FROM thumb_cache_index ORDER BY last_used_at ASC, cache_id ASC")
    total = sum(int(r["size_bytes"]) for r in rows)
    store = storage or pacs_storage.LocalStorage()
    evicted: List[Dict[str, object]] = []
    for row in rows:
        if total <= limit_bytes:
            break
        path = Path(row["cache_path"])
        size = int(row["size_bytes"])
        store.delete(path)
        conn.execute("DELETE FROM thumb_cache_index WHERE cache_id = ?", (row["cache_id"],))
        conn.commit()
        total -= size
        evicted.append({"accession": row["accession"], "cache_path": str(path), "size_bytes": size})
        LOG.warning("缩略图缓存淘汰（最久未用）%s：%s，%d 字节（上限 %.1f MB）",
                    row["accession"], path, size, limit_mb)
    return {"evicted": evicted, "total_bytes": total, "limit_bytes": limit_bytes, "max_mb": limit_mb}
