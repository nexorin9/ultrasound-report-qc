"""Task 18 · 像素内患者姓名与日期去除（脱敏门禁 + 像素区域规则）。

口径（对应 task.json Task 18）：
- 生成缩略图**前**须去掉像素内 burned-in 的患者姓名与日期。
- 优先读元数据脱敏标记（PatientIdentityRemoved == YES）；同时按像素区域规则擦除——
  显式 region 优先，未提供时用「边缘安全带」默认规则（burned-in 文字通常落在图像边缘）。
- 无法确认（缺标记 / 标记为 NO / 无可用像素规则）即返回 REDACTION_UNAVAILABLE，
  **不写任何文件、不推进状态**，页面显示「未脱敏，未生成」。

本模块只在内存里处理像素，不写库、不推进状态；输出 PNG 由调用方指定 out_path。
不猜姓名内容：只按已确认的区域规则擦除，并把擦除区域写入结果供核对。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from PIL import Image

from src import errors
from src.pacs import client as pacs_client
from src.pacs import thumbnail as thumb

LOG = logging.getLogger("ultrasound_qc.pacs.redact")

# (x0, y0, x1, y1) 像素矩形，左上角原点，右/下开区间。
Region = Tuple[int, int, int, int]


@dataclass
class RedactionPlan:
    """脱敏方案：标记是否可用 + 要擦除的像素区域。"""

    ok: bool
    code: str
    detail: str
    regions: List[Region] = field(default_factory=list)
    basis: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {"ok": self.ok, "code": self.code, "detail": self.detail,
                "regions": [list(r) for r in self.regions], "basis": self.basis}


def default_regions(rows: int, cols: int, *, margin_ratio: float = 0.25) -> List[Region]:
    """边缘安全带：擦除四周 burned-in 姓名/日期常见区域（中心区域保留供显示）。"""
    if rows <= 0 or cols <= 0:
        return []
    w = max(1, int(cols * margin_ratio))
    h = max(1, int(rows * margin_ratio))
    return [
        (0, 0, cols, h),            # 上边缘
        (0, rows - h, cols, rows),  # 下边缘
        (0, 0, w, rows),            # 左边缘
        (cols - w, 0, cols, rows),  # 右边缘
    ]


def build_plan(ds, *, regions: Optional[Iterable[Region]] = None) -> RedactionPlan:
    """读元数据脱敏标记，生成像素区域擦除方案；无法确认即不可用。

    有显式 regions 时按调用方已确认的区域擦除；否则退回边缘安全带默认规则。
    """
    flag = str(getattr(ds, "PatientIdentityRemoved", "") or "").strip().upper()
    if flag != thumb.REDACTION_FLAG:
        name = str(getattr(ds, "PatientName", "") or "").strip()
        detail = "元数据无脱敏标记（PatientIdentityRemoved != YES）"
        if name:
            detail += "，像素侧可能带患者姓名"
        LOG.warning("拒绝脱敏 %s：%s", errors.REDACTION_UNAVAILABLE, detail)
        return RedactionPlan(ok=False, code=errors.REDACTION_UNAVAILABLE, detail=detail)

    chosen = [tuple(int(v) for v in r) for r in regions] if regions else []
    if chosen:
        basis = "metadata+explicit_regions"
    else:
        rows = int(getattr(ds, "Rows", 0) or 0)
        cols = int(getattr(ds, "Columns", 0) or 0)
        chosen = default_regions(rows, cols)
        basis = "metadata+default_margin"
    if not chosen:
        detail = "像素尺寸非法，无法确认擦除区域"
        LOG.warning("拒绝脱敏 %s：%s", errors.REDACTION_UNAVAILABLE, detail)
        return RedactionPlan(ok=False, code=errors.REDACTION_UNAVAILABLE, detail=detail)
    return RedactionPlan(ok=True, code="", detail="已按标记与像素区域规则脱敏",
                         regions=chosen, basis=basis)


def apply_plan(gray: bytes, rows: int, cols: int, plan: RedactionPlan) -> bytes:
    """把 plan.regions 覆盖的像素置 0（原帧 Dataset 不被改写，只改显示像素副本）。"""
    if not plan.ok:
        raise errors.StoreError(plan.code, plan.detail)
    expected = rows * cols
    if len(gray) < expected:
        raise errors.StoreError(errors.DECODE_FAILED, f"像素长度 {len(gray)} 小于 {rows}×{cols}")
    data = bytearray(gray[:expected])
    for x0, y0, x1, y1 in plan.regions:
        for y in range(max(0, y0), min(rows, y1)):
            base = y * cols
            for x in range(max(0, x0), min(cols, x1)):
                data[base + x] = 0
    return bytes(data)


def render_redacted(ds, out_path: Path, *, regions: Optional[Iterable[Region]] = None) -> Dict[str, object]:
    """脱敏门禁 + 像素区域擦除 + 160×120 PNG；拒绝时不创建任何文件。

    返回擦除区域与方案依据，便于断言输出中不含可读姓名（被擦除区域像素全为 0）。
    """
    out_path = Path(out_path)
    plan = build_plan(ds, regions=regions)
    if not plan.ok:
        # 拒绝路径：不 mkdir、不 save，页面据 code 显示「未脱敏，未生成」。
        raise errors.StoreError(plan.code, plan.detail)

    rows = int(getattr(ds, "Rows", 0) or 0)
    cols = int(getattr(ds, "Columns", 0) or 0)
    if rows <= 0 or cols <= 0:
        raise errors.StoreError(errors.DECODE_FAILED, f"像素尺寸非法：{rows}×{cols}")
    raw = getattr(ds, "PixelData", None)
    if not raw:
        raise errors.StoreError(errors.IMAGE_PACKAGE_EMPTY, "实例无像素数据")

    window = pacs_client.resolve_window(
        {"window_center": getattr(ds, "WindowCenter", None),
         "window_width": getattr(ds, "WindowWidth", None)},
        label=str(getattr(ds, "SOPInstanceUID", "") or out_path.name),
    )
    gray = thumb.apply_windowing(bytes(raw), rows, cols, window["window_center"], window["window_width"],
                                 bits_stored=int(getattr(ds, "BitsStored", 8) or 8),
                                 signed=int(getattr(ds, "PixelRepresentation", 0) or 0) == 1)
    safe = apply_plan(gray, rows, cols, plan)
    img = Image.frombytes("L", (cols, rows), safe).resize((thumb.THUMB_WIDTH, thumb.THUMB_HEIGHT))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    LOG.info("缩略图已脱敏生成：%s（区域 %s，依据 %s）", out_path, plan.regions, plan.basis)
    return {"path": str(out_path), "generated": True, "plan": plan.to_dict(),
            "regions": [list(r) for r in plan.regions], "window": window,
            "size": [thumb.THUMB_WIDTH, thumb.THUMB_HEIGHT]}
