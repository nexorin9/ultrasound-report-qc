"""测试装配：把对照样例集落成五类实体（测试数据层，不是最终对接方式）。

编号一律用 <EXAMPLE_*> 占位；测试库走 conftest 的 `db` fixture（DB_PATH → tmp_path），
不连任何真实生产库。
"""

import importlib.util
import json
from pathlib import Path

from src.state import models

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "compare_samples.json"
BUILDER_PATH = FIXTURE_PATH.parent / "build_compare_samples.py"


def load_fixture():
    """样例集不存在时按脚本现生成（真值写死在生成器里，不由引擎反推）。"""
    if not FIXTURE_PATH.exists():
        spec = importlib.util.spec_from_file_location("build_compare_samples", BUILDER_PATH)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        builder.build()
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def setup_from_fixture(conn, fixture):
    """样例集 → 检查 / 报告版本 / 图像包 / 序列 / 口径配置。"""
    accession, rv_id, study_uid = fixture["accession"], fixture["report_version_id"], fixture["study_uid"]
    models.insert_exam(conn, {"accession": accession, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(conn, {
        "report_version_id": rv_id,
        "accession": accession,
        "report_text": "；".join(s["segment"] for s in fixture["segments"]),
        "report_done_at": "<EXAMPLE_TIME>",
    })
    models.insert_image_package(conn, {"study_uid": study_uid, "accession": accession,
                                       "instance_count": len(fixture["instances"])})
    for inst in fixture["instances"]:
        models.insert_image_instance(conn, dict(inst, study_uid=study_uid))
    for item in fixture["profile_items"]:
        models.insert_profile_item(conn, dict(item, profile_name=fixture["profile_name"]))
    return {"accession": accession, "report_version_id": rv_id, "study_uid": study_uid}


def seed_minimal(conn):
    """最小可用底座：口径配置 + 图像包 + 一条检查 + 一条报告版本 + 三条条目（三类 entry_kind 各一）。"""
    accession, rv_id, study_uid = "<EXAMPLE_ACCESSION>", "<EXAMPLE_REPORT_VERSION>", "<EXAMPLE_STUDY>"
    report_text = "肝：外形正常；脾厚 3.5 cm"
    models.insert_exam(conn, {"accession": accession, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(conn, {"report_version_id": rv_id, "accession": accession,
                                        "report_text": report_text, "report_done_at": "<EXAMPLE_TIME>"})
    models.insert_image_package(conn, {"study_uid": study_uid, "accession": accession, "instance_count": 2})
    models.insert_image_instance(conn, {"instance_uid": "<EXAMPLE_INSTANCE_1>", "series_uid": "<EXAMPLE_SERIES_1>",
                                        "series_description": "肝", "study_uid": study_uid})
    models.insert_image_instance(conn, {"instance_uid": "<EXAMPLE_INSTANCE_2>", "series_uid": "<EXAMPLE_SERIES_2>",
                                        "series_description": "", "study_uid": study_uid})
    models.insert_profile_item(conn, {"profile_name": "超声腹部常规", "profile_item": "肝", "organ": "肝", "required": 1})
    models.insert_profile_item(conn, {"profile_name": "超声腹部常规", "profile_item": "脾", "organ": "脾", "required": 1})

    entries = [
        {"entry_id": f"{rv_id}#000000", "entry_kind": "organ", "entry_text": "肝", "text_offset": 0},
        {"entry_id": f"{rv_id}#000002", "entry_kind": "finding", "entry_text": "外形正常", "text_offset": 2},
        {"entry_id": f"{rv_id}#000007", "entry_kind": "measure", "entry_text": "脾厚 3.5 cm",
         "measure_value": 3.5, "unit": "cm", "text_offset": 7},
    ]
    for row in entries:
        row.setdefault("accession", accession)
        row.setdefault("report_version_id", rv_id)
        row.setdefault("measure_value", None)
        row.setdefault("unit", None)
        models.insert_report_entry(conn, row, len(report_text))
    return {"accession": accession, "report_version_id": rv_id, "study_uid": study_uid,
            "entry_ids": [e["entry_id"] for e in entries]}


def entry_by_id(conn, entry_id):
    rows = models.query(conn, "SELECT * FROM report_entries WHERE entry_id = ?", (entry_id,))
    return rows[0] if rows else None
