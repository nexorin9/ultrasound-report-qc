"""CLI 运维与排障通道（Task 41）：status / reprocess / export。

与常驻服务共用同一状态库、同一状态机与同一确认记录表，不形成并列第二模式；
CLI 只读与补跑，确认动作仍只在页面由报告医师执行。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Dict, List, Optional

from src.audit import records
from src.state import models


def status(conn) -> Dict[str, object]:
    """队列深度与四态计数（与页面 /api/queue 同一张表、同一口径）。"""
    pending = int(models.query(conn, "SELECT COUNT(*) AS n FROM events WHERE status = 'queued'")[0]["n"])
    counts: Dict[str, int] = {}
    for row in models.query(conn, "SELECT status, COUNT(*) AS n FROM report_entries GROUP BY status"):
        counts[row["status"]] = int(row["n"])
    return {
        "queue_depth": pending,
        "counts": {state: counts.get(state, 0) for state in ("待对照", "待确认", "已确认", "已回写")},
        "undecided": counts.get("未判定", 0),
    }


def reprocess(conn, accession: Optional[str] = None) -> Dict[str, int]:
    """按幂等键补跑未判定条目：只补映射，不写确认记录、不产生重复 tool_calls。"""
    from src.engine import mapping
    rows = models.query(
        conn,
        "SELECT DISTINCT accession, report_version_id FROM report_entries "
        "WHERE status IN ('待对照', '未判定')" + (" AND accession = ?" if accession else ""),
        (accession,) if accession else (),
    )
    results = {"exams": len(rows), "mappings": 0, "duplicates": 0}
    for row in rows:
        packages = models.query(
            conn, "SELECT study_uid FROM image_packages WHERE accession = ?", (row["accession"],)
        )
        if not packages:
            continue
        records_before = int(models.query(conn, "SELECT COUNT(*) AS n FROM tool_calls")[0]["n"])
        mapping.run_exam(conn, row["accession"], row["report_version_id"], packages[0]["study_uid"])
        records_after = int(models.query(conn, "SELECT COUNT(*) AS n FROM tool_calls")[0]["n"])
        results["mappings"] += records_after - records_before
        if records_after == records_before:
            results["duplicates"] += 1
    return results


def export(conn, accession: str, out_path: Optional[str] = None) -> Path:
    target = out_path or f"reports/{accession.replace('<', '').replace('>', '')}-confirmations.csv"
    return records.export_csv(conn, accession, target)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ultrasound-report-qc", description="运维与排障通道（非主交付面）")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="队列深度与四态计数")
    p_re = sub.add_parser("reprocess", help="按幂等键补跑未判定条目")
    p_re.add_argument("--accession", help="只补跑指定检查号")
    p_ex = sub.add_parser("export", help="按检查号导出确认记录")
    p_ex.add_argument("--accession", required=True)
    p_ex.add_argument("--out", help="导出路径")
    return parser


def main(argv=None, conn=None) -> int:
    args = build_parser().parse_args(argv)
    conn = conn or models.connect()
    models.init_schema(conn)
    if args.command == "status":
        data = status(conn)
        print(f"队列深度：{data['queue_depth']}")
        for state, count in data["counts"].items():
            print(f"  {state}: {count}")
        print(f"  未判定: {data['undecided']}")
        return 0
    if args.command == "reprocess":
        result = reprocess(conn, args.accession)
        print(f"补跑完成：检查 {result['exams']}，新增映射 {result['mappings']}，幂等跳过 {result['duplicates']}")
        return 0
    if args.command == "export":
        target = export(conn, args.accession, args.out)
        rows = records.export_rows(conn, args.accession)
        print(f"导出 {len(rows)} 行：{target}")
        return 0
    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
