"""真实规模跑批与可度量性能（M3 核心 · Task 29）。

口径：

- 约 500 条目逐条跑，输出 **p95 延迟**、失败数、未判定数，写 `run_summaries` 运行摘要；
- **单条超时隔离**：单条执行超过 `timeout_seconds`（默认 60 秒）即标「未判定」并继续跑下一条，
  不拖垮整批；超时条目单独计数，可逐条导出；
- 超时 / 异常只影响该条：不写业务表、不写确认记录、不推进状态。

`--bench data/samples/bench_entries_500.json` 的调用入口是 `run_bench_cli`（见模块末尾），
CLI 只需把这个路径转交给它。
"""

from __future__ import annotations

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from src import errors
from src.engine import mapping
from src.state import models

DEFAULT_TIMEOUT_SECONDS = 60.0
SUMMARY_METRICS = ("batch_total", "batch_decided", "batch_undetermined",
                   "batch_timeouts", "batch_failed", "batch_p95_ms")


@dataclass
class EntryOutcome:
    """单条跑批结果（逐条可核对，失败/超时不写业务状态）。"""

    entry_id: str
    accession: str
    status: str                      # 已判定 / 未判定
    mapped_instance_uid: str = errors.NO_MATCH
    error_code: Optional[str] = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def p95(values: Sequence[float]) -> float:
    """最近秩 p95：固定、可复算；空输入返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    index = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[index]


def _decide(conn, entry: Dict[str, Any], decider: Callable) -> Dict[str, Any]:
    """执行一次判定（只本地记账，不写库）。"""
    started = time.perf_counter()
    try:
        decision = decider(conn, entry)
        if isinstance(decision, dict):
            mapped = str(decision.get("mapped_instance_uid") or errors.NO_MATCH)
        elif isinstance(decision, (tuple, list)) and decision:
            mapped = str(decision[0] or errors.NO_MATCH)
        else:
            raise errors.StoreError(errors.SCHEMA_INVALID, "判定结果不是结构化输出")
        return {"status": "已判定", "mapped_instance_uid": mapped, "error_code": None,
                "elapsed_ms": (time.perf_counter() - started) * 1000}
    except errors.StoreError as exc:
        return {"status": "未判定", "mapped_instance_uid": errors.NO_MATCH, "error_code": exc.code,
                "elapsed_ms": (time.perf_counter() - started) * 1000}
    except Exception:  # 单条异常不影响整批，显式记未判定（不静默吞掉：错误码可见）
        return {"status": "未判定", "mapped_instance_uid": errors.NO_MATCH,
                "elapsed_ms": (time.perf_counter() - started) * 1000,
                "error_code": errors.INTEGRITY_ERROR}


def run_batch(conn, entries: Sequence[Dict[str, Any]], decider: Callable, *,
              timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
              summary_date: Optional[str] = None,
              record_summary: bool = True) -> Dict[str, Any]:
    """逐条跑批 + 超时隔离；返回可核对摘要（不写业务表、不写确认记录）。"""
    outcomes: List[EntryOutcome] = []
    latencies: List[float] = []

    for entry in entries:
        # 每次单开一个 worker：某条超时/卡住时，后续条目不会排在它后面被拖垮。
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_decide, conn, entry, decider)
            try:
                result = future.result(timeout=timeout_seconds)
            except FutureTimeout:
                result = {"status": "未判定", "mapped_instance_uid": errors.NO_MATCH,
                          "error_code": errors.TIMEOUT, "elapsed_ms": int(timeout_seconds * 1000)}
                future.cancel()
            finally:
                pool.shutdown(wait=False)

        latencies.append(float(result["elapsed_ms"]))
        outcomes.append(EntryOutcome(
            entry_id=str(entry.get("entry_id") or ""),
            accession=str(entry.get("accession") or ""),
            status=result["status"], mapped_instance_uid=result["mapped_instance_uid"],
            error_code=result["error_code"], elapsed_ms=float(result["elapsed_ms"]),
        ))

    decided = sum(1 for o in outcomes if o.status == "已判定")
    undetermined = len(outcomes) - decided
    timeouts = sum(1 for o in outcomes if o.error_code == errors.TIMEOUT)
    failed = sum(1 for o in outcomes if o.error_code and o.error_code != errors.TIMEOUT)
    summary = {
        "total": len(outcomes),
        "decided": decided,
        "undetermined": undetermined,
        "timeouts": timeouts,
        "failed": failed,
        "p95_ms": p95(latencies),
        "outcomes": [o.to_dict() for o in outcomes],
    }
    if record_summary:
        day = summary_date or models.now_iso()[:10]
        values = {
            "batch_total": summary["total"], "batch_decided": decided,
            "batch_undetermined": undetermined, "batch_timeouts": timeouts,
            "batch_failed": failed, "batch_p95_ms": int(summary["p95_ms"]),
        }
        for metric in SUMMARY_METRICS:
            conn.execute(
                "INSERT OR REPLACE INTO run_summaries (summary_date, metric, value, created_at) "
                "VALUES (?, ?, ?, ?)", (day, metric, values[metric], models.now_iso()),
            )
        conn.commit()
    return summary


def run_bench_cli(sample_path: str, out_path: Optional[str] = None) -> int:
    """`--bench` 入口：把脱敏样例落成临时库 → 跑批 → 打印 p95 / 失败 / 未判定数。"""
    path = Path(sample_path)
    if not path.exists():
        print(f"跑批样例不存在：{sample_path}")
        return 1
    sample = json.loads(path.read_text(encoding="utf-8"))
    conn = models.connect(":memory:")
    models.init_schema(conn)
    accession = sample["accession"]
    rv_id = sample["report_version_id"]
    study_uid = sample["study_uid"]
    models.insert_exam(conn, {"accession": accession, "exam_type": "超声",
                              "reporter": "<EXAMPLE_REPORTER>"})
    text = "；".join(str(e.get("entry_text") or "") for e in sample["entries"])
    models.insert_report_version(conn, {"report_version_id": rv_id, "accession": accession,
                                        "report_text": text, "report_done_at": "<EXAMPLE_TIME>"})
    models.insert_image_package(conn, {"study_uid": study_uid, "accession": accession,
                                       "instance_count": len(sample["instances"])})
    for inst in sample["instances"]:
        models.insert_image_instance(conn, dict(inst, study_uid=study_uid))
    for item in sample["profile_items"]:
        models.insert_profile_item(conn, dict(item, profile_name=sample["profile_name"]))
    for row in sample["entries"]:
        raw = dict(row)
        raw.setdefault("accession", accession)
        raw.setdefault("report_version_id", rv_id)
        models.insert_report_entry(conn, raw, len(text))
    instances = models.query(conn, "SELECT * FROM image_instances WHERE study_uid = ?", (study_uid,))

    def decider(_conn, entry):
        return mapping.rule_decider(_conn, entry, instances)

    summary = run_batch(conn, sample["entries"], decider)
    lines = [
        f"跑批条目数: {summary['total']}",
        f"p95 延迟: {summary['p95_ms']:.2f} ms",
        f"失败数: {summary['failed']}",
        f"未判定数: {summary['undetermined']}（其中超时隔离 {summary['timeouts']}）",
        f"已判定数: {summary['decided']}",
    ]
    report = "\n".join(lines) + "\n"
    print(report, end="")
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(report, encoding="utf-8")
    conn.close()
    return 0
