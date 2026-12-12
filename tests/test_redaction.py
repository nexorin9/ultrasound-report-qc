"""Task 18 · 像素内姓名/日期去除与拒绝路径。

验收点：
1. 无脱敏标记 / 含姓名像素的样例被拒：REDACTION_UNAVAILABLE，不写文件、不推进状态。
2. 脱敏成功样例：按元数据标记 + 像素区域擦除，输出中被擦除区域无可读姓名像素。
3. 显式 region 与默认边缘安全带两种口径均可核对。

样例编号为 <EXAMPLE_*> 占位；不连真实 PACS，测试库走 conftest 的 db fixture。
"""

from __future__ import annotations

import pytest
from PIL import Image

from src import errors
from src.pacs import redact
from src.state import models

ACCESSION = "EXAMPLE_ACCESSION"  # 占位标识；无尖括号以便作 Windows 缓存目录名
ENTRY_ID = "<EXAMPLE_ENTRY_ID>"
ROWS = COLS = 16


class FakeDataset:
    def __init__(self, *, redacted: bool = True, burned_in: bool = True):
        self.SOPInstanceUID = "EXAMPLE_INSTANCE_UID"
        self.PatientIdentityRemoved = "YES" if redacted else "NO"
        self.PatientName = "" if redacted else "<EXAMPLE_PATIENT_NAME>"
        self.StudyDate = "<EXAMPLE_STUDY_DATE>"
        self.Rows = ROWS
        self.Columns = COLS
        self.BitsStored = 8
        self.PixelRepresentation = 0
        pixels = bytearray((i % 251) + 1 for i in range(ROWS * COLS))
        if burned_in:
            for y in range(4):
                for x in range(COLS):
                    pixels[y * COLS + x] = 255  # 模拟 burned-in 的姓名像素
        self.PixelData = bytes(pixels)
        self.WindowCenter = 128
        self.WindowWidth = 256


def seed_entry(db):
    models.insert_exam(db, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<EXAMPLE_REPORTER>"})
    models.insert_report_version(db, {"report_version_id": "<EXAMPLE_REPORT_VERSION>",
                                      "accession": ACCESSION, "report_text": "肝回声均匀。",
                                      "report_done_at": "<EXAMPLE_TIME>"})
    models.insert_report_entry(db, {"entry_id": ENTRY_ID, "accession": ACCESSION,
                                    "report_version_id": "<EXAMPLE_REPORT_VERSION>",
                                    "entry_kind": "organ", "entry_text": "肝", "text_offset": 0},
                               report_text_len=6)


def entry_status(db):
    return models.query(db, "SELECT status FROM report_entries WHERE entry_id = ?", (ENTRY_ID,))[0]["status"]


def test_name_burned_in_without_flag_is_refused(tmp_path, db):
    seed_entry(db)
    ds = FakeDataset(redacted=False, burned_in=True)
    target = tmp_path / ACCESSION / "EXAMPLE_INSTANCE_UID.png"

    with pytest.raises(errors.StoreError) as exc:
        redact.render_redacted(ds, target, regions=(0, 0, COLS, 4))
    assert exc.value.code == errors.REDACTION_UNAVAILABLE
    assert "未脱敏" in exc.value.detail or "无脱敏标记" in exc.value.detail
    assert not target.exists()
    assert not target.parent.exists()  # 拒绝路径连检查目录都不创建
    assert entry_status(db) == "待对照"


def test_plan_without_flag_is_unavailable():
    plan = redact.build_plan(FakeDataset(redacted=False))
    assert plan.ok is False
    assert plan.code == errors.REDACTION_UNAVAILABLE
    assert plan.regions == []


def test_successful_redaction_removes_readable_name_pixels(tmp_path, db):
    seed_entry(db)
    ds = FakeDataset(redacted=True, burned_in=True)
    target = tmp_path / ACCESSION / "EXAMPLE_INSTANCE_UID.png"

    result = redact.render_redacted(ds, target, regions=[(0, 0, COLS, 4)])
    assert result["generated"] is True
    assert target.exists()
    assert result["plan"]["ok"] is True
    assert result["plan"]["basis"] == "metadata+explicit_regions"
    x0, y0, x1, y1 = result["regions"][0]
    with Image.open(target) as img:
        assert img.size == (160, 120)
        assert img.format == "PNG"
        px = img.load()
        assert all(px[x, 0] == 0 for x in range(160))  # 顶部原 burned-in 行已擦除，无可读姓名
    # 像素副本被擦除，但判定用 Dataset 的 PixelData 未被改写（原帧与显示像素分离）
    assert ds.PixelData[0] == 255
    assert entry_status(db) == "待对照"


def test_default_margin_regions_cover_edges():
    plan = redact.build_plan(FakeDataset(redacted=True))
    assert plan.ok is True
    assert plan.basis == "metadata+default_margin"
    assert len(plan.regions) == 4
    # 默认边缘安全带覆盖四边，顶部 burned-in 行落在第一个区域内
    x0, y0, x1, y1 = plan.regions[0]
    assert (x0, y0, x1, y1) == (0, 0, COLS, 4)
