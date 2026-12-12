"""Task 17 · 多序列逐帧解码与窗宽窗位。

验收点：
1. 同一 study 多序列逐 series、逐 instance 解码，计数可核对。
2. 缺 window_center / window_width 走默认 400/1600 并显式告警（日志 + warning_sink）。
3. 损坏帧返回 DECODE_FAILED，条目保留「待对照」，不推进状态。
4. 200+ instance 跑完，解码计数与告警计数一致（run_batch 汇总同源）。
5. 原帧供判定、缩略图供页面：判定帧是带 PixelData 的 Dataset，不是本地 PNG 路径。

测试替身只用于验证；产品默认走 WadoClient.fetch_instance 的真实出站调用。
"""

from __future__ import annotations

import pytest

from src import errors
from src.pacs import decode
from src.state import models

STUDY = "EXAMPLE_STUDY_UID"
ACCESSION = "<EXAMPLE_ACCESSION>"
ENTRY_ID = "<EXAMPLE_ENTRY_ID>"


class FakeFrame:
    """原帧替身：判定用的 Dataset（含像素），不写盘、不生成缩略图。"""

    def __init__(self, uid: str):
        self.SOPInstanceUID = uid
        self.PatientIdentityRemoved = "YES"
        self.PatientName = ""
        self.Rows = self.Columns = 4
        self.BitsStored = 8
        self.PixelRepresentation = 0
        self.PixelData = bytes(range(16))


class FakeClient:
    def __init__(self, series, package=None):
        self.study = {"package": package or {"study_uid": STUDY}, "series": series}

    def fetch_study(self, study_uid, declared_count=None):
        return self.study

    def fetch_instance(self, *args, **kwargs):
        raise AssertionError("测试应注入 frame_fetcher，不走真实出站")


def make_series(name, uids, *, with_window=True):
    instances = []
    for uid in uids:
        inst = {"instance_uid": uid}
        if with_window:
            inst["window_center"] = "600"
            inst["window_width"] = "1500"
        instances.append(inst)
    meta = {"window_center": "600", "window_width": "1500"} if with_window else {}
    return {"series_uid": name, "metadata": meta, "instances": instances}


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


def test_multi_series_decodes_every_instance_and_keeps_frames_for_decision():
    client = FakeClient([make_series("EXAMPLE_SERIES_1", ["UID_1", "UID_2"]),
                         make_series("EXAMPLE_SERIES_2", ["UID_3"])])
    result = decode.decode_study(client, STUDY, accession=ACCESSION,
                                 frame_fetcher=lambda s, se, u: FakeFrame(u))
    assert result["series_count"] == 2
    assert result["instance_count"] == 3
    assert result["decoded"] == 3 and result["failed"] == 0
    assert result["warning_count"] == 0
    assert result["decision_frame_uids"] == ["UID_1", "UID_2", "UID_3"]
    # 判定用原帧带像素；页面缩略图是另一个模块的本地 PNG，两者不混用。
    assert all(hasattr(f.dataset, "PixelData") for f in result["frames"])
    assert all(".png" not in str(f.original_url) for f in result["frames"])
    assert result["state_advanced"] is False


def test_missing_window_uses_defaults_and_warns(caplog):
    client = FakeClient([make_series("EXAMPLE_SERIES_1", ["UID_1"], with_window=False)])
    sink_calls = []
    result = decode.decode_study(client, STUDY, accession=ACCESSION,
                                 frame_fetcher=lambda s, se, u: FakeFrame(u),
                                 warning_sink=lambda *args: sink_calls.append(args))
    assert result["warning_count"] == 1
    frame = result["frames"][0]
    assert frame.used_default_window
    assert frame.window["window_center"] == 400
    assert frame.window["window_width"] == 1600
    assert "window_center" in caplog.text and "window_width" in caplog.text
    assert sink_calls and sink_calls[0][0] == decode.WINDOW_DEFAULT_WARNING


def test_corrupt_frame_is_decode_failed_and_state_unchanged(db):
    seed_entry(db)
    client = FakeClient([make_series("EXAMPLE_SERIES_1", ["UID_GOOD", "UID_BAD"])])

    def fetch(_study, _series, uid):
        if uid == "UID_BAD":
            raise errors.StoreError(errors.DECODE_FAILED, "损坏帧")
        return FakeFrame(uid)

    result = decode.decode_study(client, STUDY, accession=ACCESSION, frame_fetcher=fetch)
    assert result["decoded"] == 1
    assert result["failed"] == 1
    assert result["failures"][0]["code"] == errors.DECODE_FAILED
    assert entry_status(db) == "待对照"


def test_200_plus_instances_counts_are_consistent():
    uids = [f"EXAMPLE_INSTANCE_{i:03d}" for i in range(205)]
    series = []
    expected_warnings = 0
    for chunk in range(5):
        group = uids[chunk * 41:(chunk + 1) * 41]
        s = make_series(f"EXAMPLE_SERIES_{chunk}", group, with_window=False)
        for idx, inst in enumerate(s["instances"]):
            if idx % 5 == 0:  # 每 5 帧 1 帧缺窗宽窗位（实例与序列级都没有）
                expected_warnings += 1
            else:
                inst["window_center"] = "600"
                inst["window_width"] = "1500"
        series.append(s)
    client = FakeClient(series)
    fetcher = lambda s, se, u: FakeFrame(u)

    result = decode.decode_study(client, STUDY, accession=ACCESSION, frame_fetcher=fetcher)
    assert result["instance_count"] == 205
    assert result["decoded"] == 205
    assert result["decoded"] + result["failed"] == result["instance_count"]
    assert result["warning_count"] == expected_warnings
    assert len(result["frames"]) == result["decoded"]

    totals = decode.run_batch([(client, STUDY, ACCESSION)], frame_fetcher=fetcher)
    assert totals["studies"] == 1 and totals["series"] == 5
    assert totals["instances"] == 205 and totals["decoded"] == 205
    assert totals["warnings"] == result["warning_count"]
    assert totals["decoded"] + totals["failed"] == totals["instances"]
