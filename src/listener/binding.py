"""实体绑定：检查号（权威键）↔ 图像包 / 序列 ↔ 报告版本。

口径（spec.md「权威数据源与实体绑定」）：

- 检查号是权威键：报告版本与图像包都必须挂在同一个检查号上，跨检查号的引用一律拒绝。
- 歧义拒绝合并：同一检查号多个报告版本、一个检查号多个图像包、图像包存在但缺图 ——
  一律不落合并记录（bindings 表无行），只返回显式错误码供页面与日志标出。
- 绑定可重放：同一三元组重复到达不重复写。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

from src import errors
from src.state import models


@dataclass
class BindingResult:
    ok: bool
    error_code: Optional[str]
    binding_id: Optional[int]
    detail: str
    accession: str
    report_version_id: Optional[str]
    study_uid: Optional[str]
    series_uid: Optional[str]

    def to_dict(self) -> dict:
        return asdict(self)


def _fail(code: str, detail: str, accession: str, rv: Optional[str], study: Optional[str],
          series: Optional[str]) -> BindingResult:
    return BindingResult(False, code, None, detail, accession, rv, study, series)


def resolve_report_version(conn, accession: str, report_version_id: str = ""):
    """返回 (report_version_id, error_code)。歧义时不猜版本。

    口径：显式给了版本 → 按权威键查该版本；查不到是 UNKNOWN_REPORT_VERSION，
    查到了但挂在别的检查号上是 BINDING_MISMATCH（跨检查号引用）。
    没给版本时，同一检查号多条 → 歧义，不猜哪条算数。
    """
    rv = (report_version_id or "").strip()
    if rv:
        row = models.query(conn, "SELECT accession FROM report_versions WHERE report_version_id = ?", (rv,))
        if not row:
            return None, errors.UNKNOWN_REPORT_VERSION
        return rv, None if row[0]["accession"] == accession else errors.BINDING_MISMATCH
    rows = models.query(
        conn, "SELECT report_version_id FROM report_versions WHERE accession = ? ORDER BY report_done_at",
        (accession,),
    )
    if not rows:
        return None, errors.EMPTY_FIELD
    if len(rows) > 1:
        return None, errors.AMBIGUOUS_REPORT_VERSION
    return rows[0]["report_version_id"], None


def resolve_image_package(conn, accession: str, study_uid: str = ""):
    """返回 (study_uid, error_code)。歧义与缺图时不猜、不合并。

    口径：显式给了图像包 → 按权威键查；查不到是 UNKNOWN_STUDY，挂在别的检查号上是
    BINDING_MISMATCH。没给时，同一检查号多个包 → 歧义。
    """
    study = (study_uid or "").strip()
    if study:
        row = models.query(conn, "SELECT accession, instance_count FROM image_packages WHERE study_uid = ?", (study,))
        if not row:
            return None, errors.UNKNOWN_STUDY
        if row[0]["accession"] != accession:
            return None, errors.BINDING_MISMATCH
        pkg = {"study_uid": study, "instance_count": row[0]["instance_count"]}
    else:
        rows = models.query(conn, "SELECT study_uid, instance_count FROM image_packages WHERE accession = ?", (accession,))
        if not rows:
            return None, errors.EMPTY_FIELD
        if len(rows) > 1:
            return None, errors.AMBIGUOUS_IMAGE_PACKAGE
        pkg = rows[0]
    if int(pkg["instance_count"]) == 0:
        return None, errors.IMAGE_PACKAGE_EMPTY
    instances = models.query(conn, "SELECT instance_uid FROM image_instances WHERE study_uid = ?", (pkg["study_uid"],))
    if not instances:
        # 包计数与实例不一致：包在但缺图，同样拒绝合并
        return None, errors.IMAGE_PACKAGE_EMPTY
    return pkg["study_uid"], None


def check_series(conn, study_uid: str, series_uid: str) -> Optional[str]:
    if not series_uid:
        return None
    rows = models.query(conn, "SELECT instance_uid FROM image_instances WHERE study_uid = ? AND series_uid = ?",
                        (study_uid, series_uid))
    return None if rows else errors.BINDING_MISMATCH


def bind(conn, accession: str, report_version_id: str = "", study_uid: str = "", series_uid: str = "") -> BindingResult:
    """按权威键绑定三段实体；歧义或跨检查号引用一律拒绝合并（不落 bindings 行）。"""
    accession = (accession or "").strip()
    rv_in = (report_version_id or "").strip()
    study_in = (study_uid or "").strip()
    series_in = (series_uid or "").strip()

    if not accession:
        return _fail(errors.EMPTY_FIELD, "缺检查号（权威键）", "", rv_in or None, study_in or None, series_in or None)
    if not models.query(conn, "SELECT accession FROM exams WHERE accession = ?", (accession,)):
        return _fail(errors.UNKNOWN_ACCESSION, f"检查号 {accession} 不在权威源中", accession, rv_in or None,
                     study_in or None, series_in or None)

    rv, code = resolve_report_version(conn, accession, rv_in)
    if code:
        return _fail(code, "报告版本歧义或跨检查号，拒绝合并", accession, rv_in or None, study_in or None, series_in or None)

    study, code = resolve_image_package(conn, accession, study_in)
    if code:
        return _fail(code, "图像包歧义或缺图，拒绝合并", accession, rv, study_in or None, series_in or None)

    code = check_series(conn, study, series_in)
    if code:
        return _fail(code, f"序列 {series_in} 不属于图像包 {study}", accession, rv, study, series_in)

    existing = models.query(
        conn, "SELECT binding_id FROM bindings WHERE accession = ? AND report_version_id = ? AND study_uid = ?",
        (accession, rv, study),
    )
    if existing:
        return BindingResult(True, None, existing[0]["binding_id"], "已存在绑定（幂等重放，未重复写）",
                             accession, rv, study, series_in or None)

    cur = conn.execute(
        "INSERT INTO bindings (accession, report_version_id, study_uid, bound_at) VALUES (?, ?, ?, ?)",
        (accession, rv, study, models.now_iso()),
    )
    conn.commit()
    binding_id = cur.lastrowid
    if binding_id is None:
        binding_id = models.query(
            conn, "SELECT binding_id FROM bindings WHERE accession = ? AND report_version_id = ? AND study_uid = ?",
            (accession, rv, study),
        )[0]["binding_id"]
    return BindingResult(True, None, binding_id, "绑定落库", accession, rv, study, series_in or None)
