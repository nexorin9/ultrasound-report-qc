"""Task 5 · 缩略图（160×120 PNG，按检查缓存，脱敏门禁）。

验收点：
1. 幂等：同一检查同一实例第二次运行不重复生成（对应源侧 save_figure「目标已存在即跳过」）。
2. 脱敏：优先读元数据脱敏标记；不可用时拒绝生成并显式报错 REDACTION_UNAVAILABLE，且不写文件。
3. 尺寸 160×120（Pillow 打开可核对）。
4. 缺 window_center / window_width 走默认值并记显式告警。
5. 非法窗宽、像素长度不足即显式错误码，不静默产出半成品图。
6. 显示图路径是本地缓存文件，与判定用原图 URL 不混用。

样例数据为脱敏测试替身（占位标识），不是真实患者数据。
占位标识写成 EXAMPLE_… 而非 <EXAMPLE_…>：检查号与实例 UID 会作为缓存目录名/文件名，
尖括号在 Windows 路径中非法。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from src import errors
from src.pacs import thumbnail as thumb
from src.state import models


class FakeDataset:
    """测试替身：只带缩略图会用到的字段，不连真实 PACS。"""

    def __init__(self, instance_uid: str, *, redacted: bool = True, rows: int = 4, cols: int = 4,
                 pixel: bytes = bytes(range(16)), window_center=None, window_width=None):
        self.SOPInstanceUID = instance_uid
        self.PatientIdentityRemoved = "YES" if redacted else ""
        self.PatientName = "" if redacted else "<EXAMPLE_PATIENT_NAME>"
        self.StudyDate = "" if redacted else "<EXAMPLE_STUDY_DATE>"
        self.Rows = rows
        self.Columns = cols
        self.BitsStored = 8
        self.PixelRepresentation = 0
        self.PixelData = pixel
        self.WindowCenter = window_center
        self.WindowWidth = window_width


def test_idempotent_cache_skips_second_run(tmp_path):
    ds = FakeDataset("EXAMPLE_INSTANCE_UID")
    target = thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "EXAMPLE_INSTANCE_UID")
    first = thumb.render_thumbnail(ds, target)
    assert first["generated"] is True and not first["skipped"]
    size1 = target.stat().st_size
    second = thumb.render_thumbnail(ds, target)
    assert second["generated"] is False and second["skipped"] is True
    assert target.stat().st_size == size1  # 第二次没有重写文件


def test_cache_is_per_accession_and_size_is_160x120(tmp_path):
    ds = FakeDataset("EXAMPLE_INSTANCE_UID")
    result = thumb.render_thumbnail(ds, thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION",
                                                             "EXAMPLE_INSTANCE_UID"))
    out = Path(result["path"])
    assert out.parent == thumb.cache_dir_for(tmp_path, "EXAMPLE_ACCESSION")
    with Image.open(out) as img:
        assert img.size == (thumb.THUMB_WIDTH, thumb.THUMB_HEIGHT)
        assert img.format == "PNG"
    # 显示路径是本地文件，不是 WADO-RS 原图 URL（两者不混用）
    assert not out.as_uri().startswith("http")


def test_missing_redaction_flag_refuses_and_writes_nothing(tmp_path):
    ds = FakeDataset("EXAMPLE_INSTANCE_UID", redacted=False)
    target = thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "EXAMPLE_INSTANCE_UID")
    with pytest.raises(errors.StoreError) as exc:
        thumb.render_thumbnail(ds, target)
    assert exc.value.code == errors.REDACTION_UNAVAILABLE
    assert "患者姓名" in exc.value.detail
    assert not target.exists()
    assert list(thumb.cache_dir_for(tmp_path, "EXAMPLE_ACCESSION").glob("*.png")) == []


def test_batch_refuses_bad_instance_but_keeps_good_one(tmp_path):
    good = FakeDataset("EXAMPLE_INSTANCE_UID")
    bad = FakeDataset("EXAMPLE_INSTANCE_UID_2", redacted=False)
    result = thumb.render_for_package(tmp_path, "EXAMPLE_ACCESSION", [good, bad])
    assert len(result["generated"]) == 1
    assert len(result["refused"]) == 1 and result["refused"][0]["code"] == errors.REDACTION_UNAVAILABLE
    # 第二次跑：已生成的走跳过，被拒绝的仍被拒绝（幂等 + 不静默）
    again = thumb.render_for_package(tmp_path, "EXAMPLE_ACCESSION", [good, bad])
    assert again["generated"] == [] and len(again["skipped"]) == 1 and len(again["refused"]) == 1


def test_window_defaults_warn_explicitly(tmp_path, caplog):
    ds = FakeDataset("EXAMPLE_INSTANCE_UID")
    thumb.render_thumbnail(ds, thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION",
                                                    "EXAMPLE_INSTANCE_UID"))
    assert "window_center" in caplog.text and "window_width" in caplog.text


def test_invalid_window_width_and_short_pixel_are_explicit_errors(tmp_path):
    ds = FakeDataset("EXAMPLE_INSTANCE_UID", window_center=400, window_width=0)
    with pytest.raises(errors.StoreError) as exc:
        thumb.render_thumbnail(ds, thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "EXAMPLE_INSTANCE_UID"))
    assert exc.value.code == errors.INVALID_MEASURE

    short = FakeDataset("EXAMPLE_INSTANCE_UID_2", rows=4, cols=4, pixel=b"\x01\x02")
    with pytest.raises(errors.StoreError) as exc:
        thumb.render_thumbnail(short, thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "EXAMPLE_INSTANCE_UID"))
    assert exc.value.code == errors.DECODE_FAILED

    empty = FakeDataset("EXAMPLE_INSTANCE_UID_3", pixel=b"")
    with pytest.raises(errors.StoreError) as exc:
        thumb.render_thumbnail(empty, thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "EXAMPLE_INSTANCE_UID"))
    assert exc.value.code == errors.IMAGE_PACKAGE_EMPTY


def test_windowing_matches_source_formula():
    """与源侧 _apply_windowing 同口径：clip 到 [center±width/2] 后线性拉伸到 0–255。"""
    # 16 位无符号：0 / 64 / 300 / 128，窗口 [0,256] → 0 / 64 / 255 / 128（300 被 clip 到上界）
    raw = b"\x00\x00\x40\x00\x2c\x01\x80\x00"
    assert thumb.apply_windowing(raw, 1, 4, 128, 256, bits_stored=16) == bytes([0, 64, 255, 128])
    # 16 位有符号：-1 / 3，窗口 [-2,2] → 64 / 255（3 被 clip）
    signed_raw = b"\xff\xff\x03\x00"
    assert thumb.apply_windowing(signed_raw, 1, 2, 0, 4, bits_stored=16, signed=True) == bytes([64, 255])


def test_empty_accession_or_uid_is_explicit(tmp_path):
    with pytest.raises(errors.StoreError) as exc:
        thumb.cache_dir_for(tmp_path, "")
    assert exc.value.code == errors.EMPTY_FIELD
    with pytest.raises(errors.StoreError) as exc:
        thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "")
    assert exc.value.code == errors.EMPTY_FIELD


def test_pacs_layer_does_not_advance_state(db, tmp_path):
    """本层只读取：生成缩略图前后条目状态不变（状态由报告医师确认推进）。"""
    models.insert_exam(db, {"accession": "EXAMPLE_ACCESSION", "exam_type": "超声", "reporter": "<REPORTER>"})
    models.insert_report_version(db, {"report_version_id": "<EXAMPLE_REPORT_VERSION_ID>",
                                      "accession": "EXAMPLE_ACCESSION", "report_text": "肝回声均匀。",
                                      "report_done_at": "<EXAMPLE_REPORT_DONE_AT>"})
    models.insert_report_entry(db, {"entry_id": "<EXAMPLE_ENTRY_ID>", "accession": "EXAMPLE_ACCESSION",
                                    "report_version_id": "<EXAMPLE_REPORT_VERSION_ID>",
                                    "entry_kind": "organ", "entry_text": "肝", "text_offset": 0},
                               report_text_len=6)
    sql = "SELECT status FROM report_entries WHERE entry_id = ?"
    before = models.query(db, sql, ("<EXAMPLE_ENTRY_ID>",))[0]["status"]
    thumb.render_thumbnail(FakeDataset("EXAMPLE_INSTANCE_UID"),
                           thumb.thumbnail_path(tmp_path, "EXAMPLE_ACCESSION", "EXAMPLE_INSTANCE_UID"))
    after = models.query(db, sql, ("<EXAMPLE_ENTRY_ID>",))[0]["status"]
    assert before == "待对照" and after == "待对照"
