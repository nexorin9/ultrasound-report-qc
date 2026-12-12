"""实体绑定测试：歧义一律拒绝合并（bindings 无行）并返回显式错误码。

标识一律用占位符（见 data/samples/README.md）。
"""

from src import errors
from src.listener import binding
from src.state import models

ACCESSION = "<EXAMPLE_ACCESSION>"
ACCESSION_B = "<EXAMPLE_ACCESSION_B>"
STUDY = "<EXAMPLE_STUDY_UID>"
STUDY_B = "<EXAMPLE_STUDY_UID_B>"
SERIES = "<EXAMPLE_SERIES_UID>"
RV1 = "<EXAMPLE_REPORT_VERSION_1>"
RV2 = "<EXAMPLE_REPORT_VERSION_2>"
INSTANCE = "<EXAMPLE_INSTANCE_UID>"
CONFIRMER = "<CONFIRMER>"


def bindings_count(db):
    return models.entity_counts(db)["bindings"]


def seed(db, accession=ACCESSION, study=STUDY, instance_count=1, rv=RV1):
    models.insert_exam(db, {"accession": accession, "exam_type": "腹部超声", "reporter": CONFIRMER})
    models.insert_report_version(db, {"report_version_id": rv, "accession": accession,
                                      "report_text": "肝胆胰脾回声均匀", "report_done_at": "2026-01-01T00:00:00+00:00"})
    models.insert_image_package(db, {"accession": accession, "study_uid": study, "instance_count": instance_count})
    if instance_count:
        models.insert_image_instance(db, {"instance_uid": INSTANCE, "study_uid": study, "series_uid": SERIES})


def test_normal_binding_lands_and_is_queryable(db):
    seed(db)
    result = binding.bind(db, ACCESSION, study_uid=STUDY, series_uid=SERIES)
    assert result.ok and result.error_code is None
    rows = models.query(db, "SELECT * FROM bindings")
    assert len(rows) == 1
    assert rows[0]["accession"] == ACCESSION and rows[0]["report_version_id"] == RV1 and rows[0]["study_uid"] == STUDY
    assert result.binding_id == rows[0]["binding_id"]


def test_two_report_versions_reject_merge(db):
    """同一检查两个报告版本：不猜哪个算数，不落合并记录。"""
    seed(db)
    models.insert_report_version(db, {"report_version_id": RV2, "accession": ACCESSION,
                                      "report_text": "肝胆胰脾回声均匀，胆囊壁增厚", "report_done_at": "2026-01-02T00:00:00+00:00"})
    result = binding.bind(db, ACCESSION, study_uid=STUDY)
    assert not result.ok and result.error_code == errors.AMBIGUOUS_REPORT_VERSION
    assert bindings_count(db) == 0
    # 两条报告版本都还在，没有被合并或改写
    assert models.entity_counts(db)["report_versions"] == 2


def test_explicit_version_disambiguates(db):
    seed(db)
    models.insert_report_version(db, {"report_version_id": RV2, "accession": ACCESSION,
                                      "report_text": "肝胆胰脾回声均匀，胆囊壁增厚", "report_done_at": "2026-01-02T00:00:00+00:00"})
    result = binding.bind(db, ACCESSION, report_version_id=RV2, study_uid=STUDY)
    assert result.ok and result.report_version_id == RV2
    assert bindings_count(db) == 1


def test_image_package_empty_rejects_merge(db):
    """图像包存在但 instance_count = 0（缺图）：拒绝合并，只返回错误码。"""
    seed(db, instance_count=0)
    result = binding.bind(db, ACCESSION, study_uid=STUDY)
    assert not result.ok and result.error_code == errors.IMAGE_PACKAGE_EMPTY
    assert bindings_count(db) == 0
    assert models.entity_counts(db)["image_packages"] == 1


def test_package_count_mismatch_rejects_merge(db):
    """包计数写着 3 但包内没有实例行：同样判缺图，不落合并记录。"""
    seed(db, instance_count=0)
    models.insert_image_instance(db, {"instance_uid": INSTANCE, "study_uid": STUDY, "series_uid": SERIES})
    models.insert_image_package(db, {"accession": ACCESSION, "study_uid": STUDY_B, "instance_count": 3})
    result = binding.bind(db, ACCESSION, study_uid=STUDY_B)
    assert not result.ok and result.error_code == errors.IMAGE_PACKAGE_EMPTY
    assert bindings_count(db) == 0


def test_multiple_packages_reject_merge(db):
    seed(db)
    models.insert_image_package(db, {"accession": ACCESSION, "study_uid": STUDY_B, "instance_count": 1})
    models.insert_image_instance(db, {"instance_uid": "<EXAMPLE_INSTANCE_UID_B>", "study_uid": STUDY_B,
                                      "series_uid": "<EXAMPLE_SERIES_UID_B>"})
    result = binding.bind(db, ACCESSION)
    assert not result.ok and result.error_code == errors.AMBIGUOUS_IMAGE_PACKAGE
    assert bindings_count(db) == 0


def test_cross_accession_reference_rejected(db):
    """报告版本或图像包挂在别的检查号上：拒绝合并（权威键对不上）。"""
    seed(db, accession=ACCESSION, study=STUDY, rv=RV1)
    seed(db, accession=ACCESSION_B, study=STUDY_B, rv=RV2)
    by_version = binding.bind(db, ACCESSION, report_version_id=RV2, study_uid=STUDY)
    assert not by_version.ok and by_version.error_code == errors.BINDING_MISMATCH
    by_study = binding.bind(db, ACCESSION, report_version_id=RV1, study_uid=STUDY_B)
    assert not by_study.ok and by_study.error_code == errors.BINDING_MISMATCH
    assert bindings_count(db) == 0
    # 两条检查记录与各自的报告版本、图像包都还在，没有被合并
    assert models.entity_counts(db)["exams"] == 2 and models.entity_counts(db)["report_versions"] == 2


def test_unknown_keys_rejected(db):
    seed(db)
    assert binding.bind(db, "").error_code == errors.EMPTY_FIELD
    assert binding.bind(db, "<NO_SUCH_ACCESSION>", study_uid=STUDY).error_code == errors.UNKNOWN_ACCESSION
    assert binding.bind(db, ACCESSION, study_uid="<NO_SUCH_STUDY>").error_code == errors.UNKNOWN_STUDY
    assert binding.bind(db, ACCESSION, report_version_id="<NO_SUCH_VERSION>", study_uid=STUDY).error_code == \
        errors.UNKNOWN_REPORT_VERSION
    assert bindings_count(db) == 0


def test_series_not_in_package_rejected(db):
    seed(db)
    result = binding.bind(db, ACCESSION, study_uid=STUDY, series_uid="<NO_SUCH_SERIES>")
    assert not result.ok and result.error_code == errors.BINDING_MISMATCH
    assert bindings_count(db) == 0


def test_replay_does_not_write_second_row(db):
    seed(db)
    first = binding.bind(db, ACCESSION, study_uid=STUDY)
    again = binding.bind(db, ACCESSION, study_uid=STUDY)
    assert first.ok and again.ok and again.detail.startswith("已存在绑定")
    assert bindings_count(db) == 1
    assert first.binding_id == again.binding_id
