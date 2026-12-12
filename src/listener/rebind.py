"""迟到的图像包按检查号再绑定（Task 15）。

真实时序：报告先完成、图像包尚未归档 —— 不得凭猜测完成对照：
- 未到达时显式标「图像包未到达」（IMAGE_PACKAGE_PENDING），不产生映射结果、不推进条目状态；
- 图像包到达后按 accession 绑定到已有报告版本，只补跑未判定条目；
- 同一图像包重复到达按幂等键跳过（bindings UNIQUE + 已存在判定），不产生第二条确认记录；
- UID 不属于该 accession 一律 REBIND_MISMATCH，不静默合并。

模型与规则结果都不写 confirmations、不推进状态；本模块只补映射记录与绑定，确认仍由报告医师做。
"""

from __future__ import annotations

import logging
from typing import Optional

from src import errors
from src.engine import mapping
from src.listener import binding
from src.rules import gate
from src.state import models

LOG = logging.getLogger("ultrasound_qc.listener")

PENDING_DISPLAY = "图像包未到达"


def package_status(conn, accession: str, study_uid: str = "") -> dict:
    """报告已到时查图像包是否已归档；显式返回 pending / arrived / mismatch。"""
    accession = str(accession or "").strip()
    study = str(study_uid or "").strip()
    # 显式给了 UID 先验归属：跨检查号引用一律拒绝，不因本检查号尚无包而误报「未到达」。
    if study:
        row = models.query(conn, "SELECT accession FROM image_packages WHERE study_uid = ?", (study,))
        if not row or row[0]["accession"] != accession:
            return {"status": "failed", "display": "图像包不属于该检查号", "error_code": errors.REBIND_MISMATCH,
                    "study_uid": study, "mapping_count": 0,
                    "detail": f"图像包 {study} 不属于检查号 {accession}（拒绝再绑定）"}
    packages = models.query(conn, "SELECT study_uid, accession FROM image_packages WHERE accession = ?", (accession,))
    if not packages:
        return {"status": "pending", "display": PENDING_DISPLAY, "error_code": errors.IMAGE_PACKAGE_PENDING,
                "study_uid": study or None, "mapping_count": 0,
                "detail": f"检查号 {accession} 的报告已到，图像包未到达（不猜、不推进状态）"}
    if study:
        selected = study
    else:
        if len(packages) > 1:
            return {"status": "failed", "display": "图像包歧义", "error_code": errors.AMBIGUOUS_IMAGE_PACKAGE,
                    "study_uid": None, "mapping_count": 0,
                    "detail": f"检查号 {accession} 有多个图像包，不猜哪一个"}
        selected = packages[0]["study_uid"]

    instances = models.query(conn, "SELECT instance_uid FROM image_instances WHERE study_uid = ?", (selected,))
    if not instances:
        return {"status": "failed", "display": "图像包缺图", "error_code": errors.IMAGE_PACKAGE_EMPTY,
                "study_uid": selected, "mapping_count": 0,
                "detail": f"图像包 {selected} 包内无实例（缺图，拒绝合并）"}
    return {"status": "arrived", "display": "图像包已到达", "error_code": None,
            "study_uid": selected, "mapping_count": 0, "detail": "图像包已到达，可按 accession 再绑定"}


def pending_notice(conn, accession: str, report_version_id: Optional[str] = None) -> dict:
    """页面/导出共用的「图像包未到达」视图：只读、不写库、不产生映射。"""
    status = package_status(conn, accession)
    if status["status"] == "pending":
        return dict(status, accession=accession, report_version_id=report_version_id,
                    confirmations=0, readonly=True)
    return dict(status, accession=accession, report_version_id=report_version_id, readonly=True)


def undetermined_entries(conn, accession: str, report_version_id: str) -> list:
    """只补跑未判定条目：状态为待对照/未判定且尚无映射记录的条目。"""
    return models.query(
        conn,
        "SELECT e.* FROM report_entries e WHERE e.accession = ? AND e.report_version_id = ? "
        "AND e.status IN ('待对照', '未判定') "
        "AND NOT EXISTS (SELECT 1 FROM tool_calls t WHERE t.entry_id = e.entry_id) "
        "ORDER BY e.text_offset",
        (accession, report_version_id),
    )


def rebind(conn, accession: str, report_version_id: str, study_uid: str) -> dict:
    """图像包到达后按 accession 再绑定；只补跑未判定条目，重复到达幂等跳过。"""
    accession = str(accession or "").strip()
    rv = str(report_version_id or "").strip()
    status = package_status(conn, accession, study_uid)
    if status["status"] != "arrived":
        LOG.warning("图像包再绑定被拒：%s（%s）", status["error_code"], status["detail"])
        return {"status": "rejected", "error_code": status["error_code"], "accession": accession,
                "report_version_id": rv, "study_uid": study_uid, "binding_id": None,
                "mapping_count": 0, "rebound_entry_ids": [], "detail": status["detail"]}

    chosen = status["study_uid"]
    existing = models.query(
        conn, "SELECT binding_id FROM bindings WHERE accession = ? AND report_version_id = ? AND study_uid = ?",
        (accession, rv, chosen),
    )
    if existing:
        LOG.info("图像包再绑定幂等跳过：%s / %s / %s", accession, rv, chosen)
        return {"status": "duplicate", "error_code": errors.EVENT_DUPLICATE, "accession": accession,
                "report_version_id": rv, "study_uid": chosen, "binding_id": existing[0]["binding_id"],
                "mapping_count": 0, "rebound_entry_ids": [],
                "detail": "同一图像包已按该报告版本绑定（幂等跳过，不重复映射/确认）"}

    bound = binding.bind(conn, accession, rv, chosen)
    if not bound.ok:
        return {"status": "rejected", "error_code": bound.error_code, "accession": accession,
                "report_version_id": rv, "study_uid": chosen, "binding_id": None,
                "mapping_count": 0, "rebound_entry_ids": [], "detail": bound.detail}

    pending = undetermined_entries(conn, accession, rv)
    pending_ids = [str(e["entry_id"]) for e in pending]
    gate.run_gate(conn, accession)  # 数量口径先告警再映射（与 queue._handle_once 同序）
    records = mapping.run_exam(conn, accession, rv, chosen) if pending else []
    result = {
        "status": "rebound", "error_code": None, "accession": accession, "report_version_id": rv,
        "study_uid": chosen, "binding_id": bound.binding_id,
        "mapping_count": len(records), "rebound_entry_ids": pending_ids,
        "no_match_count": sum(1 for r in records if r.mapped_instance_uid == errors.NO_MATCH),
        "confirmations": models.query(
            conn, "SELECT COUNT(*) AS n FROM confirmations c JOIN report_entries e ON c.entry_id = e.entry_id "
                  "WHERE e.accession = ? AND e.report_version_id = ?", (accession, rv))[0]["n"],
        "detail": f"按 accession 再绑定完成，补跑未判定条目 {len(pending_ids)} 条（不写确认记录）",
    }
    LOG.info("图像包再绑定完成：%s / %s / %s（补跑 %d 条）", accession, rv, chosen, len(pending_ids))
    return result
