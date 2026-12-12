"""Task 30 · 切面清单 schema 校验：重复项拒绝、空清单只提示、非法 organ 拒绝。

校验失败只落告警行（gate_warnings），不写缺项判定、不写 profile_items。
编号一律 <EXAMPLE_*> 占位；测试库走 db fixture。
"""

from src import errors
from src.rules import gate, profile
from src.state import models

DUP_YAML = """\
profile_name: 超声腹部常规
version: "示例 v1"
effective_from: "2020-01-01T00:00:00+00:00"
items:
  - profile_item: 肝
    organ: 肝
    required: true
  - profile_item: 肝
    organ: 肝
    required: true
"""

EMPTY_YAML = """\
profile_name: 超声腹部常规
version: "示例 v1"
items: []
"""

ORGAN_YAML = """\
profile_name: 超声腹部常规
version: "示例 v1"
items:
  - profile_item: 肝
    organ: "<INVALID_ORGAN>"
    required: true
"""

NONAME_YAML = """\
items:
  - profile_item: 肝
    organ: 肝
    required: true
"""


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_duplicate_profile_item_rejected(db, tmp_path):
    """重复 profile_item → PROFILE_DUPLICATE_ITEM，拒绝且不落条目。"""
    path = write(tmp_path, "dup.yaml", DUP_YAML)
    results = profile.load_and_validate(path)

    assert len(results) == 1
    assert errors.PROFILE_DUPLICATE_ITEM in results[0].codes
    assert results[0].ok is False

    summary = profile.sync_validated(db, path)
    assert summary["inserted"] == 0
    assert errors.PROFILE_DUPLICATE_ITEM in summary["warning_codes"]
    assert models.query(db, "SELECT * FROM profile_items") == []
    codes = [r["warning_code"] for r in gate.warning_rows(db)]
    assert errors.PROFILE_DUPLICATE_ITEM in codes


def test_empty_profile_only_prompts_no_missing_judgment(db, tmp_path):
    """空清单 → PROFILE_EMPTY 提示；没有缺项判定行、没有确认记录。"""
    path = write(tmp_path, "empty.yaml", EMPTY_YAML)
    results = profile.load_and_validate(path)

    assert results[0].codes == [errors.PROFILE_EMPTY]
    assert results[0].items == []

    summary = profile.sync_validated(db, path)
    assert summary["inserted"] == 0
    assert summary["warning_codes"] == [errors.PROFILE_EMPTY]
    codes = [r["warning_code"] for r in gate.warning_rows(db)]
    assert codes == [errors.PROFILE_EMPTY]
    assert errors.PROFILE_COUNT_MISMATCH not in codes
    assert models.query(db, "SELECT * FROM confirmations") == []


def test_invalid_organ_rejected(db, tmp_path):
    """非法 organ → PROFILE_INVALID_ORGAN，整份清单拒绝，不落条目。"""
    path = write(tmp_path, "organ.yaml", ORGAN_YAML)
    results = profile.load_and_validate(path)

    assert errors.PROFILE_INVALID_ORGAN in results[0].codes
    assert results[0].items == []
    summary = profile.sync_validated(db, path)
    assert summary["inserted"] == 0
    codes = [r["warning_code"] for r in gate.warning_rows(db)]
    assert errors.PROFILE_INVALID_ORGAN in codes


def test_missing_profile_name_rejected(tmp_path):
    """schema 缺 profile_name → PROFILE_CONFIG_INVALID。"""
    path = write(tmp_path, "noname.yaml", NONAME_YAML)
    results = profile.load_and_validate(path)
    assert errors.PROFILE_CONFIG_INVALID in results[0].codes


def test_valid_profile_loads_from_config(tmp_path):
    """合法清单逐条文法条目进 items，required 归一化。"""
    path = write(tmp_path, "ok.yaml", """\
profile_name: 超声腹部常规
version: "示例 v1"
effective_from: "2020-01-01T00:00:00+00:00"
items:
  - profile_item: 肝
    organ: 肝
    required: true
  - profile_item: 胰
    organ: 胰
    required: false
""")
    results = profile.load_and_validate(path)
    assert results[0].ok
    assert [i["profile_item"] for i in results[0].items] == ["肝", "胰"]
    assert [i["required"] for i in results[0].items] == [1, 0]
