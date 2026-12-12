"""Task 5 · WADO-RS 客户端。

验收点：
1. 真实出站 httpx 请求（打到本地 WADO-RS 协议替身，替身按 DICOMweb 报文形状应答；
   产品代码里没有「只适配替身」的分支）。
2. 凭据从环境变量读（PACS_BASE_URL / PACS_CLIENT_ID）并随请求发出；缺凭据显式失败 AUTH_FAILED。
3. 连接类失败按退避重试 3 次后显式报错 RECONNECT_FAILED（注入 sleeper，测试不真的睡）。
4. 缺 window_center / window_width 走默认值并记显式告警。
5. 图像包声明数量与实际不符即显式告警。
6. 断网后条目状态仍为「待对照」：本层只读取，不推进状态。

替身说明：替身只是测试数据层（127.0.0.1 上的本地 HTTP 服务），不是最终对接方式；
真实 PACS 端点本轮未实连，条件为院内给出 PACS_BASE_URL 与 PACS_CLIENT_ID。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.filewriter import dcmwrite
from pydicom.uid import ImplicitVRLittleEndian

from src import errors
from src.pacs import client as pacs
from src.state import models

# 占位标识（不是真实 UID）。UID 会进 URL 路径：尖括号会被 httpx 百分号编码，故此处用无尖括号写法。
STUDY_UID = "EXAMPLE_STUDY_UID"
SERIES_UID = "EXAMPLE_SERIES_UID"
INSTANCE_UID = "EXAMPLE_INSTANCE_UID"
INSTANCE_UID_2 = "EXAMPLE_INSTANCE_UID_2"
TOKEN = "<EXAMPLE_PACS_CLIENT_ID>"
ACCESSION = "<EXAMPLE_ACCESSION>"


def make_dataset(instance_uid: str = INSTANCE_UID, *, redacted: bool = True) -> Dataset:
    ds = Dataset()
    ds.SOPClassUID = "1.2.840.10000.1.1"
    ds.SOPInstanceUID = instance_uid
    ds.PatientName = "" if redacted else "<EXAMPLE_PATIENT_NAME>"
    ds.PatientIdentityRemoved = "YES" if redacted else "NO"
    ds.StudyDate = "<EXAMPLE_STUDY_DATE>"
    ds.Rows, ds.Columns = 4, 4
    ds.BitsStored = 8
    ds.BitsAllocated = 8  # pydicom 3.x 写文件时要用它判定 OB/OW（ambiguous VR），缺则报错
    ds.PixelData = bytes(range(16))
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = ds.SOPClassUID
    meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    meta.TransferSyntaxUID = ImplicitVRLittleEndian
    ds.file_meta = meta
    return ds


def encode_dataset(ds: Dataset) -> bytes:
    from io import BytesIO

    buf = BytesIO()
    dcmwrite(buf, ds, write_like_original=False)
    return buf.getvalue()


def study_payload(*, instance_count_declared: int = 2) -> list:
    """DICOMweb WADO-RS study metadata 报文形状：tag 十六进制为键，值为单值数组。"""
    return [
        {
            "url": f"/studies/{STUDY_UID}/series/{SERIES_UID}",
            "metadata": {
                "0020000D": [STUDY_UID],
                "0020000E": [SERIES_UID],
                "00080021": ["<EXAMPLE_SERIES_DATE>"],
                "00100040": ["<EXAMPLE_DEVICE_MANUFACTURER>"],
                "00100050": ["<EXAMPLE_DEVICE_MODEL>"],
                "00300010": ["600"],
                "00300011": ["1500"],
            },
            "instances": [
                {"url": f"/studies/{STUDY_UID}/series/{SERIES_UID}/instances/{INSTANCE_UID}",
                 "metadata": {"00080018": [INSTANCE_UID]}},
                {"url": f"/studies/{STUDY_UID}/series/{SERIES_UID}/instances/{INSTANCE_UID_2}",
                 "metadata": {"00080018": [INSTANCE_UID_2]}},
            ],
        }
    ]


class StandInHandler(BaseHTTPRequestHandler):
    routes: dict = {}
    hits: list = []

    def do_GET(self):  # noqa: N802
        type(self).hits.append((self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
        status, ctype, body = self.routes.get(self.path, (404, "text/plain", b"not found"))
        if status == 0:
            # 断网：不回响应，直接收尾连接（httpx 侧表现为传输失败）
            self.close_connection = True
            return
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


@pytest.fixture()
def wado_server():
    StandInHandler.routes = {}
    StandInHandler.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), StandInHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join()


def base_url(srv) -> str:
    return f"http://127.0.0.1:{srv.server_port}"


def seed_entry(conn) -> str:
    models.insert_exam(conn, {"accession": ACCESSION, "exam_type": "超声", "reporter": "<REPORTER>"})
    models.insert_report_version(conn, {"report_version_id": "<EXAMPLE_REPORT_VERSION_ID>",
                                        "accession": ACCESSION, "report_text": "肝回声均匀。",
                                        "report_done_at": "<EXAMPLE_REPORT_DONE_AT>"})
    models.insert_report_entry(conn, {"entry_id": "<EXAMPLE_ENTRY_ID>", "accession": ACCESSION,
                                      "report_version_id": "<EXAMPLE_REPORT_VERSION_ID>",
                                      "entry_kind": "organ", "entry_text": "肝", "text_offset": 0},
                               report_text_len=6)
    return "<EXAMPLE_ENTRY_ID>"


def entry_status(conn, entry_id: str) -> str:
    return models.query(conn, "SELECT status FROM report_entries WHERE entry_id = ?", (entry_id,))[0]["status"]


def test_real_outbound_call_and_field_spec(wado_server, monkeypatch):
    """真实出站 httpx 调用：凭据位 + 字段规范（tag 十六进制 → 项目字段名）。"""
    monkeypatch.setenv("PACS_BASE_URL", base_url(wado_server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    StandInHandler.routes[f"/studies/{STUDY_UID}"] = (
        200, "application/json", json.dumps(study_payload()).encode("utf-8"))

    sleeper = []
    with pacs.build_client(sleeper=lambda s: sleeper.append(s)) as c:
        result = c.fetch_study(STUDY_UID)

    package = result["package"]
    assert package["study_uid"] == STUDY_UID
    assert package["series_uid"] == SERIES_UID
    assert package["instance_count"] == 2
    assert package["device_model"] == "<EXAMPLE_DEVICE_MODEL>"
    assert package["window_center"] == "600"
    assert result["series"][0]["instances"][0]["original_url"].endswith(f"/instances/{INSTANCE_UID}")
    # 凭据确实随请求发出（不是硬编码在代码里）
    path, auth, accept = StandInHandler.hits[0]
    assert path == f"/studies/{STUDY_UID}"
    assert auth == f"Bearer {TOKEN}"
    assert accept == pacs.ACCEPT_JSON
    assert sleeper == []  # 成功路径不触发退避


def test_missing_credentials_fail_explicitly_and_keep_state(monkeypatch, db):
    """无凭据即显式失败，条目状态保持「待对照」（本层不推进状态）。"""
    entry_id = seed_entry(db)
    monkeypatch.delenv("PACS_BASE_URL", raising=False)
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    with pytest.raises(errors.StoreError) as exc:
        pacs.build_client()
    assert exc.value.code == errors.AUTH_FAILED
    assert entry_status(db, entry_id) == "待对照"

    monkeypatch.setenv("PACS_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PACS_CLIENT_ID", raising=False)
    with pytest.raises(errors.StoreError) as exc:
        pacs.build_client()
    assert exc.value.code == errors.AUTH_FAILED
    assert entry_status(db, entry_id) == "待对照"


def test_401_is_auth_failure_not_retried(wado_server, monkeypatch):
    """401 属业务性失败：不重试，直接显式报错，状态不被推进。"""
    monkeypatch.setenv("PACS_BASE_URL", base_url(wado_server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    StandInHandler.routes[f"/studies/{STUDY_UID}"] = (401, "text/plain", b"unauthorized")
    with pacs.build_client(sleeper=lambda s: None) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_study(STUDY_UID)
    assert exc.value.code == errors.AUTH_FAILED
    assert len(StandInHandler.hits) == 1


def test_connection_failure_retries_three_times_then_explicit_error(wado_server, monkeypatch):
    """断网按退避重试 3 次（4 秒 / 4 秒），耗尽后显式报错 RECONNECT_FAILED。

    这里注入直连 transport：默认 httpx.Client 会读环境代理，代理把「服务端不回响应」
    转成 502（业务性 HTTP 错误），到不了传输失败分支；直连 transport 才核对真实断网口径。
    """
    monkeypatch.setenv("PACS_BASE_URL", base_url(wado_server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    StandInHandler.routes[f"/studies/{STUDY_UID}"] = (0, "text/plain", b"")
    sleeps = []
    with pacs.build_client(transport=httpx.HTTPTransport(), sleeper=lambda s: sleeps.append(s)) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_study(STUDY_UID)
    assert exc.value.code == errors.RECONNECT_FAILED
    assert sleeps == [4.0, 4.0]
    assert len(StandInHandler.hits) == 3


def test_missing_window_fields_use_defaults_with_warning(wado_server, monkeypatch, caplog):
    """缺可选字段走默认值并记显式告警（不静默）。"""
    monkeypatch.setenv("PACS_BASE_URL", base_url(wado_server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    payload = [{"url": f"/studies/{STUDY_UID}/series/{SERIES_UID}",
                "metadata": {"0020000D": [STUDY_UID], "0020000E": [SERIES_UID]},
                "instances": [{"metadata": {"00080018": [INSTANCE_UID]}}]}]
    StandInHandler.routes[f"/studies/{STUDY_UID}"] = (200, "application/json", json.dumps(payload).encode())
    with pacs.build_client(sleeper=lambda s: None) as c:
        result = c.fetch_study(STUDY_UID)
    window = pacs.resolve_window(result["series"][0]["metadata"], label=STUDY_UID)
    assert window == {"window_center": pacs.DEFAULT_WINDOW_CENTER,
                      "window_width": pacs.DEFAULT_WINDOW_WIDTH, "used_default": True}
    text = caplog.text
    assert "window_center" in text and "window_width" in text


def test_declared_count_mismatch_warns(wado_server, monkeypatch, caplog):
    """声明数量与实际不符即显式告警（对应源侧数量不符即告警的口径）。"""
    monkeypatch.setenv("PACS_BASE_URL", base_url(wado_server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    StandInHandler.routes[f"/studies/{STUDY_UID}"] = (200, "application/json",
                                                      json.dumps(study_payload()).encode())
    with pacs.build_client(sleeper=lambda s: None) as c:
        c.fetch_study(STUDY_UID, declared_count=3)
    assert "数量不符" in caplog.text
    assert "声明 3" in caplog.text and "实际 2" in caplog.text


def test_instance_decode_failure_is_explicit(wado_server, monkeypatch, db):
    """解不开即显式报错（对应源侧失败返回 None 的口径），状态仍「待对照」。"""
    entry_id = seed_entry(db)
    monkeypatch.setenv("PACS_BASE_URL", base_url(wado_server))
    monkeypatch.setenv("PACS_CLIENT_ID", TOKEN)
    StandInHandler.routes[f"/studies/{STUDY_UID}/series/{SERIES_UID}/instances/{INSTANCE_UID}"] = (
        200, "application/dicom", b"not a dicom file")
    with pacs.build_client(sleeper=lambda s: None) as c:
        with pytest.raises(errors.StoreError) as exc:
            c.fetch_instance(STUDY_UID, SERIES_UID, INSTANCE_UID)
        assert exc.value.code == errors.DECODE_FAILED
        assert entry_status(db, entry_id) == "待对照"
        # 能解开的样例走同一条路径（真实出站调用）
        StandInHandler.routes[f"/studies/{STUDY_UID}/series/{SERIES_UID}/instances/{INSTANCE_UID}"] = (
            200, "application/dicom", encode_dataset(make_dataset()))
        ds = c.fetch_instance(STUDY_UID, SERIES_UID, INSTANCE_UID)
        assert ds.SOPInstanceUID == INSTANCE_UID
        assert entry_status(db, entry_id) == "待对照"
