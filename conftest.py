"""pytest 装配。

测试库一律指向 tmp_path（通过 DB_PATH），不连真实生产库；
测试替身只用于验证，不代表最终对接方式。
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from src.state import models


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "qc_test.db"))
    conn = models.connect()
    models.init_schema(conn)
    yield conn
    conn.close()
