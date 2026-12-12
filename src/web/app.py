"""常驻服务与三栏实时页面（M6，Task 12/39/40/41）。

口径：
- 三栏布局（当日队列 / 条目与缩略图逐条对照 / 确认面板）+ 顶部四态计数条 + SSE 按事件刷新；
- 页面只出 160×120 缩略图，判定用元数据与原帧，两者不混用；
- 行标识一律用脱敏检查号占位，不落患者可识别明细；
- 确认动作只接受「待确认 → 已确认」的合法迁移，模型/规则结果不推进状态；
- 页面显式标出多报告版本歧义、图像包未到达、口径不符告警、未判定与回核失败，错误码与日志同源。

页面视觉按 docs/concepts/visual-target.md 与 uis/UI_BASELINE.md：令牌先行（static/tokens.css）、
四视口适配、焦点可见、prefers-reduced-motion 降级、不用 emoji 当图标。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src import errors
from src.engine import mapping
from src.listener import queue
from src.rules import gate
from src.state import models
from src.web import sse

LOG = logging.getLogger("ultrasound_qc.web")
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
THUMB_DIR = Path(os.environ.get("QC_THUMB_DIR") or "data/thumbnails")
DEFAULT_PORT = int(os.environ.get("QC_PORT", "8000"))

STATUS_ORDER = ("待对照", "待确认", "已确认", "已回写")


def create_app(conn=None) -> FastAPI:
    conn = conn or models.connect()
    models.init_schema(conn)
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    app = FastAPI(title="超声报告条目对照质控系统")
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    try:
        gate.sync_profile(conn)
    except errors.StoreError as exc:
        LOG.error("切面清单未装载 %s：%s", exc.code, exc.detail)

    # ---------------------------------------------------------------- 读侧装配
    def queue_rows() -> list:
        rows = models.query(
            conn,
            "SELECT e.event_id, e.event_type, e.accession, e.report_version_id, e.study_uid, e.received_at, "
            "e.source, e.status, e.processed_at, e.error_code FROM events e ORDER BY e.received_at",
        )
        for row in rows:
            counts = models.query(
                conn, "SELECT status, COUNT(*) AS n FROM report_entries WHERE accession = ? GROUP BY status",
                (row["accession"],),
            )
            by_status = {c["status"]: int(c["n"]) for c in counts}
            row["display_state"] = next(
                (state for state in STATUS_ORDER if by_status.get(state, 0) > 0), row["status"]
            )
            row["entry_total"] = sum(by_status.values())
            row["exam_type"] = (models.query(
                conn, "SELECT exam_type FROM exams WHERE accession = ?", (row["accession"],)
            ) or [{}])[0].get("exam_type") or "超声"
        return rows

    def status_counts() -> Dict[str, int]:
        counts = {state: 0 for state in STATUS_ORDER}
        counts["未判定"] = 0
        rows = models.query(conn, "SELECT status, COUNT(*) AS n FROM report_entries GROUP BY status")
        for row in rows:
            if row["status"] in counts:
                counts[row["status"]] = int(row["n"])
        return counts

    def entry_rows(accession: Optional[str] = None, version: Optional[str] = None) -> list:
        """逐条目读映射依据；缺项/告警/未判定/回核失败标记都从依据、告警与原文回核推出。"""
        sql = (
            "SELECT e.entry_id, e.accession, e.entry_kind, e.entry_text, e.entry_text AS entry_text_raw, "
            "e.status, e.text_offset, r.report_text, t.mapped_instance_uid, t.decision_source, "
            "t.confidence, t.basis FROM report_entries e "
            "LEFT JOIN tool_calls t ON t.entry_id = e.entry_id "
            "LEFT JOIN report_versions r ON r.report_version_id = e.report_version_id WHERE 1=1"
        )
        params: List[object] = []
        if accession:
            sql += " AND e.accession = ?"
            params.append(accession)
        if version:
            sql += " AND e.report_version_id = ?"
            params.append(version)
        sql += " ORDER BY e.text_offset"
        rows = models.query(conn, sql, tuple(params))
        out = []
        for row in rows:
            mapped = str(row.get("mapped_instance_uid") or "")
            basis = str(row.get("basis") or "")
            row["missing"] = mapping.is_missing_attribution(mapped, basis)
            row["gate_hold"] = mapped == errors.NO_MATCH and "暂不判定" in basis
            row["undecided"] = row["status"] == "未判定" or (
                not mapped and row["status"] in ("待对照", "待确认")
            )
            # 回核：text_offset 指向的原文片段必须包含条目开头，不一致显式标「回核失败」。
            text = str(row.get("report_text") or "")
            offset = int(row.get("text_offset") or 0)
            snippet = text[offset: offset + len(str(row.get("entry_text") or ""))]
            row["recheck_failed"] = bool(text) and bool(row.get("entry_text")) and (
                str(row["entry_text"])[:4] not in snippet
            )
            uid = str(row.get("mapped_instance_uid") or "")
            thumb = THUMB_DIR / (row["accession"] or "") / f"{uid}.png" if uid and uid != errors.NO_MATCH else None
            row["thumb"] = f"/thumbnails/{row['accession']}/{uid}.png" if thumb and thumb.exists() else None
            out.append(row)
        return out

    def entry_flags() -> list:
        """三类显式状态对应错误码，与日志/告警同源；含未判定与回核失败。"""
        flags: Dict[str, Dict[str, object]] = {}
        def flag(accession: str) -> Dict[str, object]:
            return flags.setdefault(accession, {
                "accession": accession, "ambiguous": "", "image_pending": False,
                "profile_hold": False, "undecided": 0, "recheck_failed": 0,
                "error_codes": [],
            })
        # 所有失败事件的错误码都在页面显式标出（歧义绑定、跨检查号引用等不静默合并）。
        for row in models.query(
            conn, "SELECT DISTINCT accession, error_code FROM events WHERE error_code IS NOT NULL"
        ):
            f = flag(row["accession"])
            codes = f["error_codes"]
            if row["error_code"] not in codes:
                codes.append(row["error_code"])
            if row["error_code"] == errors.AMBIGUOUS_REPORT_VERSION:
                f["ambiguous"] = errors.AMBIGUOUS_REPORT_VERSION
            if row["error_code"] == errors.IMAGE_PACKAGE_PENDING:
                f["image_pending"] = True
        for w in gate.warning_rows(conn):
            f = flag(w["accession"])
            f["profile_hold"] = f["profile_hold"] or w["warning_code"] == errors.PROFILE_COUNT_MISMATCH
        for row in models.query(
            conn, "SELECT accession, COUNT(*) AS n FROM report_entries WHERE status = '未判定' GROUP BY accession"
        ):
            flag(row["accession"])["undecided"] = int(row["n"])
        for row in entry_rows():
            if row["recheck_failed"]:
                flag(row["accession"])["recheck_failed"] = int(flag(row["accession"])["recheck_failed"]) + 1
        return [flags[k] for k in sorted(flags)]

    def render_index(accession: Optional[str] = None, version: Optional[str] = None) -> str:
        recent = models.query(conn, "SELECT received_at FROM events ORDER BY received_at DESC LIMIT 1")
        return env.get_template("workbench.html").render(
            rows=queue_rows(),
            entries=entry_rows(accession, version),
            entry_flags=entry_flags(),
            warnings=gate.warning_rows(conn),
            counts=status_counts(),
            selected_accession=accession or "",
            counts_table=models.entity_counts(conn),
            last_event_at=(recent[0]["received_at"] if recent else ""),
            pending_count=models.query(conn, "SELECT COUNT(*) AS n FROM events WHERE status = 'queued'")[0]["n"],
        )

    # ---------------------------------------------------------------- 页面与读接口
    @app.get("/", response_class=HTMLResponse)
    def index(accession: Optional[str] = None, report_version_id: Optional[str] = None):
        return render_index(accession, report_version_id)

    @app.get("/api/queue")
    def api_queue():
        return {"rows": queue_rows(), "warnings": gate.warning_rows(conn),
                "counts": models.entity_counts(conn), "status_counts": status_counts()}

    @app.get("/api/entries")
    def api_entries(accession: Optional[str] = None, report_version_id: Optional[str] = None):
        return {"rows": entry_rows(accession, report_version_id), "entries": entry_rows(accession, report_version_id)}

    @app.get("/api/export")
    def api_export(accession: str):
        from src.audit import records
        return {"rows": records.export_rows(conn, accession), "consistency": records.consistency(conn, accession)}

    @app.get("/thumbnails/{accession}/{filename}")
    def thumbnail(accession: str, filename: str):
        path = THUMB_DIR / accession / filename
        if not path.exists() or path.suffix.lower() != ".png":
            return PlainTextResponse("未脱敏，未生成", status_code=404)
        return StreamingResponse(path.open("rb"), media_type="image/png")

    # ---------------------------------------------------------------- 写接口
    def _publish(event_type: str, accession: Optional[str], entry_id: Optional[str],
                 extra: Optional[Dict[str, object]] = None) -> None:
        try:
            sse.publish(conn, event_type, accession, entry_id, extra)
        except Exception as exc:  # SSE 失败不能阻断业务确认
            LOG.warning("SSE 事件记录失败：%s", exc)

    @app.post("/confirm")
    @app.post("/api/confirm")
    def confirm(payload: dict, request: Request):
        """确认动作只调统一状态机（src.state.roles.confirm_entry），页面不重复实现状态推进。"""
        from src.state import roles
        entry_id = str(payload.get("entry_id") or "").strip()
        confirmer = str(payload.get("confirmer") or "").strip()
        role = str(payload.get("role") or "reporter").strip()
        outcome = roles.confirm_entry(conn, entry_id, confirmer, role=role, reason="报告医师在页面确认")
        if not outcome.get("ok"):
            return {"ok": False, "error_code": outcome.get("error_code"),
                    "detail": outcome.get("detail")}
        accession = models.query(
            conn, "SELECT accession FROM report_entries WHERE entry_id = ?", (entry_id,)
        )
        _publish("confirmed", accession[0]["accession"] if accession else None, entry_id, {"status": "已确认"})
        return {"ok": True, "entry_id": entry_id, "status": outcome["status"],
                "confirmer": outcome["confirmer"], "idempotency_key": outcome["idempotency_key"]}

    @app.post("/events/report")
    def inbound_event(payload: dict):
        """RIS 新报告事件入站：按正式字段规范入队，入站台账留痕，SSE 通知页面刷新。"""
        import hashlib
        import json as _json
        source_name = str(payload.get("source") or "http_callback")
        event_id = str(payload.get("event_id") or "<EXAMPLE_EVENT_ID>")
        digest = hashlib.sha256(_json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO inbound_receipts (event_id, source, received_at, payload_digest, "
            "payload_summary, error_code) VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, source_name, models.now_iso(), digest,
             _json.dumps(payload, ensure_ascii=False)[:500], None),
        )
        conn.commit()
        result = queue.enqueue(conn, payload)
        rows = models.query(conn, "SELECT receipt_id FROM inbound_receipts WHERE event_id = ? AND source = ?",
                            (event_id, source_name))
        receipt_id = rows[0]["receipt_id"] if rows else None
        _publish("event", str(payload.get("accession") or ""), None,
                 {"status": result["status"], "receipt_id": receipt_id})
        return {"result": result, "receipt_id": receipt_id, "error_code": result.get("error_code")}

    @app.get("/events")
    def events(request: Request):
        """SSE：按 Last-Event-ID 补发断线期间事件（去重由 seq 单调保证）。"""
        last = request.headers.get("last-event-id") or request.query_params.get("last_event_id") or "0"
        try:
            cursor = int(last)
        except ValueError:
            cursor = 0
        return StreamingResponse(
            sse.stream(conn, cursor), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    return app


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="ultrasound_report_qc", description="超声报告条目对照质控系统")
    parser.add_argument("--serve", action="store_true", help="启动常驻服务（默认形态）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    if not args.serve:
        parser.print_help()
        return 0
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
