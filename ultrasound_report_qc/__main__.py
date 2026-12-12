"""命令行入口：跑通主干（事件 → 一条检查 → 逐条目映射 → 可核对记录）。

用法：
  python -m ultrasound_report_qc --sample data/samples/one_exam.json
  python -m ultrasound_report_qc --compare           # 引擎 vs 纯关键词基线命中率对照
  python -m ultrasound_report_qc --serve            # 常驻服务（默认交付形态）

凭据一律从环境变量读（DB_PATH / QC_PORT；对接层用 PACS_BASE_URL、PACS_CLIENT_ID、RIS_WRITE_TOKEN）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from src.engine import compare
from src.listener import queue
from src.state import models

DEFAULT_COMPARE_SAMPLE = "data/samples/compare_samples.json"
DEFAULT_COMPARE_REPORT = "reports/compare.md"


def run_sample(sample_path: str) -> int:
    path = Path(sample_path)
    if not path.exists():
        print(f"样例文件不存在：{sample_path}", file=sys.stderr)
        return 1
    sample = json.loads(path.read_text(encoding="utf-8"))

    conn = models.connect()
    models.init_schema(conn)

    ingested = queue.ingest_sample(conn, sample)
    enqueued = queue.enqueue(conn, sample["event"])
    results = queue.drain(conn)

    entry_count = sum(r["entry_count"] for r in results)
    mapping_count = sum(r["mapping_count"] for r in results)
    no_match_count = sum(r["no_match_count"] for r in results)
    counts = models.entity_counts(conn)

    print(f"事件 {enqueued['event_id']}：{enqueued['status']}（{enqueued['detail']}）")
    for r in results:
        print(f"  处理 {r['event_id']}：条目 {r['entry_count']} / 映射 {r['mapping_count']} / NO_MATCH {r['no_match_count']}")
    for row in models.query(conn, "SELECT entry_id, mapped_instance_uid, decision_source, confidence FROM tool_calls ORDER BY entry_id"):
        print(f"  {row['entry_id']} -> {row['mapped_instance_uid']} ({row['decision_source']} {row['confidence']:.2f})")

    print(f"条目数: {entry_count}")
    print(f"映射数: {mapping_count}")
    print(f"NO_MATCH 行数: {no_match_count}")
    print(f"落库记录数: events={counts['events']} tool_calls={counts['tool_calls']} "
          f"confirmations={counts['confirmations']} rejected={counts['rejected_rows']}")
    print(f"样例入库: exams={ingested['exams']} report_versions={ingested['report_versions']} "
          f"image_packages={ingested['image_packages']} image_instances={ingested['image_instances']} "
          f"profile_items={ingested['profile_items']} report_entries={ingested['report_entries']}")
    return 0


def run_compare(sample_path=None, out_path: str = DEFAULT_COMPARE_REPORT) -> int:
    """引擎 ↔ 纯关键词基线对照（只读：走内存库，不碰业务库、不推进任何状态）。

    对照结果写 Markdown 报告，便于报告医师与信息科复核「多出来的那部分值多少命中率」。
    """
    path = Path(sample_path or DEFAULT_COMPARE_SAMPLE)
    if not path.exists():
        print(f"对照样例集不存在：{path}", file=sys.stderr)
        return 1
    fixture = json.loads(path.read_text(encoding="utf-8"))

    conn = models.connect(":memory:")
    models.init_schema(conn)
    for item in fixture["profile_items"]:
        models.insert_profile_item(conn, dict(item, profile_name=fixture["profile_name"]))

    result = compare.run(conn, fixture)
    target = compare.write_report(conn, fixture, out_path)
    for label, score in result["results"].items():
        print(f"{label}：映射命中率 {compare.pct(score['mapping_hit_rate'])} / "
              f"缺项归因 {compare.pct(score['missing_hit_rate'])} / "
              f"整体正确 {compare.pct(score['overall_accuracy'])}")
    print(f"样例集: {path}（{fixture['counts']['segments']} 段 / 计分 {fixture['counts']['scored']} 段）")
    print(f"报告: {target}")
    return 0


def run_bench(sample_path: str) -> int:
    """真实规模跑批：按样例形状分派到「事件规模」（500 检查/日）或「条目规模」（500 条目/p95）。"""
    payload = json.loads(Path(sample_path).read_text(encoding="utf-8"))
    if "events" in payload:
        import os
        from src.listener.source import run_bench as run_event_bench
        # 演练隔离：跑批默认落独立库，不写业务库；显式设 BENCH_DB_PATH 可指定。
        bench_db = os.environ.get("BENCH_DB_PATH") or "data/bench-run.db"
        result = run_event_bench(sample_path, db_path=bench_db, redeliver=True, quiet=True)
        print(f"投递数: {result['delivered']}")
        print(f"已处理数: {result['processed']}")
        print(f"失败数: {result['failed']}")
        print(f"队列深度: {result['queue_depth']}")
        print(f"每条平均耗时: {result['avg_ms_per_event']:.3f} ms")
        print(f"处理速率: {result['events_per_sec']:.1f} 条/秒")
        print(f"入站接收记录: {result['receipts']}（运行摘要 {result['summary_date']}，表 run_summaries）")
        return 0
    from src.engine.batch import run_bench_cli
    return run_bench_cli(sample_path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ultrasound_report_qc", description="超声报告条目对照质控系统")
    parser.add_argument("--sample", help="脱敏样例投递 JSON（本轮事件源，仅用于验证）")
    parser.add_argument("--bench", metavar="SAMPLE", help="真实规模跑批（500 条事件或 500 条条目）")
    parser.add_argument("--compare", nargs="?", const=DEFAULT_COMPARE_SAMPLE, metavar="SAMPLE",
                        help="跑引擎 vs 纯关键词基线命中率对照并写 reports/compare.md")
    parser.add_argument("--out", default=DEFAULT_COMPARE_REPORT, help="对照报告输出路径")
    parser.add_argument("--serve", action="store_true", help="启动常驻服务（默认交付形态）")
    parser.add_argument("--port", type=int, help="服务端口（默认读 QC_PORT）")
    args = parser.parse_args(argv)

    if args.sample:
        return run_sample(args.sample)
    if args.bench:
        return run_bench(args.bench)
    if args.compare:
        return run_compare(args.compare, args.out)
    if args.serve:
        from src.web import app as web_app

        return web_app.main(["--serve", "--port", str(args.port or web_app.DEFAULT_PORT)])
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
