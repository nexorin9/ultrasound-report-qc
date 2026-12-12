"""Task 20 · 缓存幂等、最久未用淘汰与存储接口抽象。

验收点：
1. 按检查目录缓存、目标已存在即跳过；第二次运行生成计数为 0。
2. 达 THUMB_CACHE_MAX_MB 按最久未用淘汰：淘汰条数 == 日志行数（不静默删除），
   索引同步删除；淘汰后再次访问可重新生成。
3. 存储接口本地目录默认、对象存储同签名（方法签名逐一一致），可切换。

测试库走 conftest 的 db fixture（tmp_path），不连真实生产库/对象存储。
"""

from __future__ import annotations

import inspect
import logging
from pathlib import Path

import pytest

from src import errors
from src.pacs import storage
from src.pacs import thumbnail as thumb
from src.state import models

ACCESSION = "EXAMPLE_ACCESSION"


class FakeDataset:
    def __init__(self, instance_uid: str):
        self.SOPInstanceUID = instance_uid
        self.PatientIdentityRemoved = "YES"
        self.PatientName = ""
        self.StudyDate = ""
        self.Rows = self.Columns = 4
        self.BitsStored = 8
        self.PixelRepresentation = 0
        self.PixelData = bytes(range(16))
        self.WindowCenter = 400
        self.WindowWidth = 1600


def test_second_run_generates_zero(tmp_path):
    datasets = [FakeDataset("UID_1"), FakeDataset("UID_2")]
    first = thumb.render_for_package(tmp_path, ACCESSION, datasets)
    assert len(first["generated"]) == 2 and first["skipped"] == []
    second = thumb.render_for_package(tmp_path, ACCESSION, datasets)
    assert second["generated"] == []          # 第二次生成计数为 0
    assert len(second["skipped"]) == 2
    assert second["refused"] == []
    assert Path(second["cache_dir"]).parent == tmp_path
    assert Path(second["cache_dir"]).name == ACCESSION  # 按检查目录布局


def test_storage_backends_share_same_signatures(tmp_path):
    for method in ("save", "exists", "read", "delete", "size"):
        assert (inspect.signature(getattr(storage.LocalStorage, method))
                == inspect.signature(getattr(storage.ObjectStorage, method)))
    assert isinstance(storage.get_storage(env={}), storage.LocalStorage)
    assert isinstance(storage.get_storage(env={"PACS_STORAGE_BACKEND": "object"}), storage.ObjectStorage)
    with pytest.raises(errors.StoreError) as exc:
        storage.get_storage(env={"PACS_STORAGE_BACKEND": "bogus"})
    assert exc.value.code == storage.STORAGE_BACKEND_UNKNOWN

    obj = storage.ObjectStorage()
    p = tmp_path / "bucket" / "a.png"
    assert not obj.exists(p)
    obj.save(p, b"abc")
    assert obj.exists(p) and obj.read(p) == b"abc" and obj.size(p) == 3
    obj.delete(p)
    assert not obj.exists(p) and obj.size(p) == 0


def test_env_cache_limit_is_explicit(monkeypatch):
    assert thumb.thumb_cache_max_mb(env={}) == thumb.DEFAULT_THUMB_CACHE_MAX_MB
    monkeypatch.setenv("THUMB_CACHE_MAX_MB", "2")
    assert thumb.thumb_cache_max_mb() == 2.0
    monkeypatch.setenv("THUMB_CACHE_MAX_MB", "bad")
    with pytest.raises(errors.StoreError) as exc:
        thumb.thumb_cache_max_mb()
    assert exc.value.code == errors.INVALID_MEASURE


def test_eviction_count_matches_log_lines_and_can_regenerate(db, tmp_path, caplog):
    cache_dir = tmp_path / ACCESSION
    cache_dir.mkdir(parents=True)
    # 三条缓存，大小已知，最后使用时间不同（OLD 最久未用）
    for uid, ts in (("UID_OLD", "2020-01-01T00:00:00+00:00"),
                    ("UID_MID", "2021-01-01T00:00:00+00:00"),
                    ("UID_NEW", "2022-01-01T00:00:00+00:00")):
        path = cache_dir / f"{uid}.png"
        path.write_bytes(b"x" * 5000)
        thumb.touch_cache_index(db, ACCESSION, path, 5000)
        db.execute("UPDATE thumb_cache_index SET last_used_at = ? WHERE cache_path = ?", (ts, str(path)))
    db.commit()

    with caplog.at_level(logging.WARNING):
        result = thumb.enforce_cache_limit(db, cache_dir, max_mb=0.005)  # 约 5 KB，只容得下 1 条
    assert len(result["evicted"]) == 2
    assert not (cache_dir / "UID_OLD.png").exists()
    assert not (cache_dir / "UID_MID.png").exists()
    assert (cache_dir / "UID_NEW.png").exists()
    # 淘汰条数与日志行数一致（每淘汰一条恰好一条日志，不静默删除）
    log_lines = [r.getMessage() for r in caplog.records if "淘汰" in r.getMessage()]
    assert len(log_lines) == len(result["evicted"])
    assert all("最久未用" in line and "UID_NEW" not in line for line in log_lines)
    assert models.query(db, "SELECT COUNT(*) AS n FROM thumb_cache_index")[0]["n"] == 1

    # 淘汰后再次访问可重新生成
    again = thumb.render_thumbnail(FakeDataset("UID_OLD"), cache_dir / "UID_OLD.png", conn=db)
    assert again["generated"] is True
    assert (cache_dir / "UID_OLD.png").exists()
    assert models.query(db, "SELECT COUNT(*) AS n FROM thumb_cache_index")[0]["n"] == 2
