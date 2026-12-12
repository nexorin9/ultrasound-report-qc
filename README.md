# 超声报告条目对照质控系统

> 报告医师打开浏览器看当日队列：报告条目与图像逐条对照、缺项标红，逐条确认后草稿写回 RIS 草稿区；采集技师第一次有了「切面齐不齐」的可核记录。

系统常驻在信息科服务器上，监听 RIS 的新报告事件，按报告条目逐条跑对照，结果落库并在页面按事件刷新。它不判诊断、不签发报告，只把「哪条条目对不上图像、缺了哪一项」摆到台面上，确认与签发仍由报告医师做。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|---|---|---|
| 超声报告医师 | 写报告前后回翻图像包（日频） | 当日队列逐条对照、缺项标红、逐条确认与草稿写回 |
| 采集技师 | 每台做完补切面、被追问「这条齐不齐」 | 按院内切面清单的可核记录：缺哪一项、哪条没有对应图像 |
| 质控员 / 科主任 | 月频抽查 | 逐条确认记录、缺项归因、可导出的月度台账 |
| 信息科 | 排查接口与数据问题 | 出站调用记录、错误码、按日运行摘要 |

## 能力要点

- **当日队列逐条对照**：一条检查的报告条目与图像包逐条对应，对不上的行标「无对应图像」——条目切分与语义对应由模型完成，自由文本里的器官、征象、测量值靠语义理解，规则做不了。
- **缺项按院内清单判定**：切面清单是可编辑配置，口径由科室确认；条目数与清单不符时显式告警，不静默通过。
- **确认动作推进状态**：只有报告医师在页面点确认，状态才从「待确认」变「已确认」；模型和规则只写判定来源，不推进业务状态。
- **确认后写回草稿区**：经 HL7 v2 或厂商 REST 草稿接口写回 RIS 草稿区，只写草稿、不签发、不代签。
- **逐条记录可查**：谁确认了哪条、何时确认、判定来源与写回结果逐条落库，按检查号可导出。
- **失败不静默改数据**：取图失败、模型不可达、返回不可解析时，该条目标「未判定」并保留原文，状态不被误推进。

## 快速开始

### 依赖

```text
Python 3.11+
fastapi / uvicorn / jinja2 / httpx / pydicom / Pillow / pytest
```

### 安装

```bash
pip install -r requirements.txt
# 启动常驻服务
python -m ultrasound_report_qc --serve
```

浏览器打开 `http://127.0.0.1:8000`，首屏是当日队列：左栏当日检查列表，中间栏报告条目与图像缩略图逐条对照，右栏确认面板；顶部一条心跳条显示监听在线与最近一次事件时间。

### 配置

凭据一律从环境变量读，不写进代码：

```bash
export PACS_BASE_URL="https://pacs.example.org/dicomweb"
export PACS_CLIENT_ID="ris-qc-reader"
export RIS_WRITE_TOKEN="<从密钥管理取>"
export MODEL_BASE_URL="https://model.example.org/v1"
export MODEL_API_KEY="<从密钥管理取>"
export MODEL_NAME="hospital-qc-model"
export MODEL_TIMEOUT="20"
export DB_PATH="sqlite:///qc.db"
```

切面清单在 `config/profile.yaml` 里改（`QC_PROFILE_PATH` / `QC_PROFILE_NAME` 可指向别的文件或指定生效口径），改完由服务重新加载。

### 构建与验证

```bash
pytest -q
# 用脱敏样例跑一条检查，页面出现该行
python -m ultrasound_report_qc run-sample --accession '<EXAMPLE_ACCESSION>'
```

验证判据：页面行状态、确认记录、出站请求日志三处一致，且写回只落草稿区。

### 主命令速查

| 命令 | 用途 |
|---|---|
| `python -m ultrasound_report_qc --serve` | 启动常驻服务与页面 |
| `... run-sample --accession <检查号>` | 用脱敏样例跑一条检查 |
| `... export --accession <检查号>` | 按检查号导出确认记录 |
| `... summary --date <日期>` | 看当日运行摘要 |
| `... monthly --month <月份>` | 生成月度台账 |

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 说明 | 来源 |
|---|---|---|
| `PACS_BASE_URL` | DICOMweb 服务地址 | 环境变量 |
| `PACS_CLIENT_ID` | 读取图像与元数据的客户端标识 | 环境变量 |
| `RIS_WRITE_TOKEN` | RIS 草稿区写入凭据 | 环境变量 |
| `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_NAME` / `MODEL_TIMEOUT` | 模型调用配置（单一 OpenAI-compatible 协议） | 环境变量 |
| `DB_PATH` | 状态与确认记录存储（默认 SQLite，可换 PostgreSQL） | 环境变量 |
| `config/profile.yaml` | 切面清单，可编辑，须科室确认（`QC_PROFILE_PATH` 换路径、`QC_PROFILE_NAME` 指定生效口径） | 配置文件 |

### CLI 子命令 / 接口端点

CLI 只作运维与排障通道，与页面共用同一状态库。

| 端点 / 子命令 | 方向 | 说明 |
|---|---|---|
| `GET /` | 页面 | 当日队列三栏视图 |
| `GET /api/events` | 页面 | 按事件刷新（SSE） |
| `POST /api/confirm` | 页面 | 报告医师确认一条条目 |
| `GET /api/export?accession=` | 导出 | 按检查号导出确认记录 |
| `POST /events/report` | 接收 | RIS 新报告事件入队 |

`status / reprocess / export` 三个子命令与页面共用同一状态库与状态机（由 `src/cli.py` 提供），CLI 只读与补跑，不做确认：

```bash
python -m src.cli status                                    # 队列深度与四态计数
python -m src.cli reprocess --accession '<EXAMPLE_ACCESSION>'  # 按幂等键补跑未判定条目
python -m src.cli export --accession '<EXAMPLE_ACCESSION>' --out reports/export.csv
python -m ultrasound_report_qc --bench data/samples/bench_500.json          # 500 条检查/日规模
python -m ultrasound_report_qc --bench data/samples/bench_entries_500.json  # 500 条目/p95
```

页面接口：`GET /`（三栏工作台）、`GET /api/queue`（队列与告警）、`GET /api/entries?accession=`（逐条对照）、`GET /events`（SSE，按 `Last-Event-ID` 补发）、`POST /api/confirm`（报告医师确认）、`POST /events/report`（RIS 事件入站）、`GET /api/export?accession=`（确认记录导出）、`GET /static/tokens.css`（设计令牌）。凭据缺失或越权一律显式报错，不静默回退。

### 错误与降级

| 错误码 | 情形 | 系统行为 |
|---|---|---|
| `AMBIGUOUS_REPORT_VERSION` | 同一检查多个报告版本 | 拒绝合并，页面显式标出 |
| `NO_MATCH` | 条目找不到对应图像 | 该行标「无对应图像」，保留原文 |
| `MODEL_UNREACHABLE` | 模型不可达或超时 | 退避重试 3 次后显式失败，该条目标「未判定」，状态不推进 |
| `HALLUCINATED_UID` | 模型返回的图像标识不存在 | 拒绝采信，走规则守门 |
| `WRITEBACK_FAILED` | 草稿写回失败 | 不覆盖已有草稿，记录失败原因，可重放 |
| `EVENT_MISSING_FIELD` | 事件缺必备字段 | 拒绝入队并报错 |
| `DECODE_FAILED` | 图像帧解码失败 | 保留条目，页面标未判定 |
| `AUTH_FAILED` | 凭据缺失或失效 | 显式失败，不静默改状态 |

### 对接现有系统

读侧走 DICOMweb WADO-RS（读图像与元数据），写侧走 HL7 v2 ORU/RAD 或 RIS 厂商 REST 草稿接口（只写草稿区）。字段规范本轮落盘；脱敏样例与本地替身只用于验证，不是最终对接方式。

## 典型场景

### 超声报告医师：写报告前核对一条腹部检查

在当日队列点开该条检查，中间栏显示条目与缩略图逐条对照，胰那一行标红「无对应图像」。补切面后确认，该行状态从「待确认」变「已确认」，确认人与时间戳落库，草稿写回 RIS 草稿区。

```text
页面行：胰  | 无对应图像 | 判定来源 model | 置信 0.62 | 待确认
点确认 → 已确认 → 已回写（草稿区）
```

### 采集技师：被追问「这条齐不齐」

按 `config/profile.yaml` 的清单比对，页面直接给出缺哪一项、哪条没有对应图像，技师按清单补切面，记录留在系统里可回看。

```text
清单：肝胆胰脾（须科室确认）
缺项：胰（required）  |  条目数 4 / 图像包 3  → 显式告警
```

### 质控员：月频抽查并导出给科主任

按检查号导出确认记录，含确认前后状态与判定来源；月度台账汇总缺项归因，可导出给科主任。

```bash
python -m ultrasound_report_qc export --accession '<EXAMPLE_ACCESSION>'
python -m ultrasound_report_qc monthly --month 2026-09
```

## 输出样例

### 页面行片段

```text
检查号 <EXAMPLE_ACCESSION>   肝胆胰脾   12:41
  肝左叶   ✓ 对应   rule    已确认
  胰       ✗ 无对应图像  model  待确认   ← 缺项告警
```

### 确认记录导出片段

```csv
entry_id,entry_kind,mapped_instance_uid,decision_source,confidence,confirmer,confirmed_at,writeback_result
<EXAMPLE_ENTRY_ID>,organ,<EXAMPLE_SERIES_UID>,model,0.62,<CONFIRMER>,2026-09-15T10:12:03Z,draft_ok
```

### 每日运行摘要

```text
2026-09-15  事件 47 / 处理 46 / 未判定 1 / 写回失败 0
p95 单条耗时 3.4s   状态分布：待对照 12 待确认 9 已确认 20 已回写 6
```

实测证据（均为真实运行产物，非概念图）：

```text
docs/screenshots/terminal-session.txt   # 真实终端会话：主干命令输出 + 测试计数
docs/screenshots/page-render.html        # 真实页面渲染：三栏工作台 + 四态计数条
docs/screenshots/sse-event.txt           # 真实 SSE 事件行（确认后 refresh 事件）
docs/screenshots/ledger-sample.csv       # 真实导出的确认记录片段（含 NO_MATCH 与未判定行）
```

## 概念 / 实测对照

### 视觉目标

见 `docs/concepts/visual-target.md`：三状态（空队列 + 心跳条 / 一行对照 + 一行标红 + 确认面板 / 约 20 行按风险排序 + 顶部四个状态计数条），配色 `#F4F6F8` / `#FFFFFF` / `#1B2733`，状态色 `#8A94A0` / `#E8A33D` / `#2E7D5B` / `#1F5FBF` / `#C0392B`。本环境无图像生成能力，只有结构化目标卡，没有概念图。

### 实测证据

`docs/screenshots/` 的四份产物都是真实运行采集，逐项对应：

- `terminal-session.txt`：真实执行 `python -m ultrasound_report_qc --sample data/samples/one_exam.json` —— 条目 3 / 映射 2 / NO_MATCH 1 / 落库 `events=1 tool_calls=3`，以及收窄测试 12 passed。
- `page-render.html`：常驻服务（`--serve`）真实渲染的三栏工作台，四态计数条 `待对照 / 待确认 / 已确认 / 已回写` 均在 DOM 中，页面行标识为 `<EXAMPLE_ACCESSION>` 占位。
- `sse-event.txt`：`POST /api/confirm` 真实确认后，`GET /events?last_event_id=0` 补发出的 `event: refresh` 行（含 `seq`、`event_type: confirmed`、`accession`）。
- `ledger-sample.csv`：按检查号真实导出的确认记录，含一条已确认、一条 NO_MATCH（待确认）、一条待确认测量条目，字段与 spec 对齐。

诚实标注：视觉目标（`docs/concepts/visual-target.md`）是设计意图，实测是真实产物，两者不保证一致。差距明确写在实测侧：目标卡描述「约 20 行按风险排序 + 底部运行摘要」，当前实测样例只有 3 条条目、页面按 `text_offset` 排序而非按风险排序；缩略图在无脱敏标记的样例下显示「未脱敏，未生成」而非真实影像；状态色与三栏骨架来自令牌文件，实际观感以 `page-render.html` 为准。

## 架构与数据流

```text
RIS 新报告事件
      │
      ▼
┌───────────────┐    读 WADO-RS     ┌──────────────┐
│ 事件监听与绑定 │◄─────────────────│   PACS       │
│ (检查号权威键) │                  └──────────────┘
      │
      ▼
┌───────────────┐   结构化输出      ┌──────────────┐
│ 条目抽取与映射 │◄─────────────────│ ModelGateway │
│ (语义对应)     │                  └──────────────┘
      │
      ▼
┌───────────────┐  清单与计数守门   ┌──────────────┐
│ 规则守门层     │◄─────────────────│ 切面清单配置 │
└───────────────┘                  └──────────────┘
      │
      ▼
┌───────────────┐   报告医师确认    ┌──────────────┐
│ 确认状态机     │──────────────────►│ 实时页面(SSE) │
│ 幂等键         │                   └──────────────┘
      │
      ▼
┌───────────────┐   只写草稿区      ┌──────────────┐
│ 草稿写回       │──────────────────►│ RIS 草稿区   │
└───────────────┘                   └──────────────┘
      │
      ▼
  确认记录 / 审计 / 月度台账
```

### 关键不变量

- 幂等键 = 检查号 + 报告版本 + 条目 id，重复到达不重复写。
- 状态只能按 待对照 → 待确认 → 已确认 → 已回写 推进，非法转换被拒并报错。
- 模型输出与规则结果都不推进业务状态，只有报告医师的确认动作推进。
- 失败显式报错并保留原条目，不静默改数据；歧义实体拒绝合并。
- 不落患者可识别明细，样例数据用占位标识。

## 安全与合规边界

- 只做条目对照与缺项提示，不输出诊断或治疗建议，不自动签名、不代签。
- 写回只落 RIS 草稿区，签发权与判定责任留在报告医师。
- 凭据从环境变量读，测试不连真实生产库；脱敏样例只在测试数据层。
- 页面与导出不含患者可识别明细，像素内姓名与日期在生成缩略图前去除。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|---|---|---|
| 主干端到端 | `python -m ultrasound_report_qc run-sample --accession '<EXAMPLE_ACCESSION>'` | 页面出现该行并产出可核对记录 |
| 歧义拒绝合并 | `pytest tests/test_binding.py -q` | 歧义样例不产生合并记录，返回显式错误码 |
| 非法状态转换 | `pytest tests/test_state_machine.py -q` | 已回写 → 待确认 被拒并报错 |
| 幂等 | `pytest tests/test_idempotency.py -q` | 重复投递后库中只有一条确认记录 |
| 模型不可达降级 | `pytest tests/test_degradation.py -q` | 状态保持「待对照」或「待确认」，未被推进 |
| 出站写回 | `pytest tests/test_writeback.py -q` | 请求体字段规范与凭据位可核对 |
| 三处一致性 | `pytest tests/test_consistency.py -q` | 状态 / 确认记录 / 出站日志差异可导出 |
| 实时页面与 SSE | `pytest tests/test_web.py tests/test_sse_reconnect.py -q` | 三栏计数条与库一致、断线补发不重复 |
| 真实规模跑批 | `python -m ultrasound_report_qc --bench data/samples/bench_500.json` | 投递数 = 已处理 + 失败；p95 输出 |
| 全文 | `pytest -q` | 全部通过 |
| 文档丰度 | `grep -c '^## ' README.md` | ≥ 10 |

## 项目结构

```text
ultrasound-report-qc/
├── src/
│   ├── listener/      # RIS 事件规范、来源适配、入队与实体绑定（检查号权威键）
│   │   ├── queue.py / binding.py / retry.py   # 入队续跑 / 权威键绑定 / 退避
│   │   ├── event_schema.py / source.py        # 字段规范 / 事件源适配与 500 条跑批
│   │   └── rebind.py                          # 迟到图像包按检查号再绑定
│   ├── pacs/          # WADO-RS 读取与显示图分离
│   │   ├── client.py / decode.py              # 出站客户端 / 多序列逐帧解码
│   │   ├── thumbnail.py / redact.py           # 160×120 缩略图与缓存 / 像素脱敏门禁
│   │   └── storage.py                         # 本地目录 / 对象存储同一接口
│   ├── engine/        # 条目抽取与映射引擎（核心差异化）
│   │   ├── extract.py / normalize.py          # 切分与边界 / 编码与脏行
│   │   ├── mapping.py / schema.py             # 语义映射 / 结构化输出契约
│   │   ├── baseline.py / compare.py           # 纯规则基线 / 可复现对照
│   │   ├── confidence.py / batch.py           # 阈值只标不写回 / 500 条与 p95
│   ├── gateway/       # 单一 ModelGateway（OpenAI-compatible 一种协议）
│   │   └── gateway.py / audit.py              # 出站调用 / 按检查号调用轨迹
│   ├── rules/         # 规则守门层（只告警不判定）
│   │   ├── gate.py / profile.py               # 计数与日志 / 清单校验与版本窗口
│   │   └── measure.py                         # 测量值与单位合法性（展示归一不改写原文）
│   ├── state/         # 确认状态机与回写（核心差异化）
│   │   ├── models.py / schema.sql             # 五类实体与表结构（DB_PATH）
│   │   ├── machine.py / transitions.py        # 四态迁移 / 追加式迁移链
│   │   ├── idempotency.py / roles.py          # 幂等与重放 / 角色与并发冲突
│   │   ├── writeback.py / writeback_rest.py   # HL7 草稿 / REST 草稿（同字段来源）
│   │   └── consistency.py                     # 状态 / 确认记录 / 出站日志三处核对
│   ├── audit/records.py   # 逐条确认记录按检查号导出 CSV
│   ├── web/           # 实时三栏工作台
│   │   ├── app.py / sse.py                    # FastAPI 端点 / SSE 断线补发
│   │   ├── templates/workbench.html           # 三栏 + 四态计数 + 显式的错误码标记
│   │   └── static/tokens.css                  # 设计令牌（颜色/字号/间距/动效）
│   ├── report/monthly.py      # 月度台账与确认记录一致性核对
│   ├── observability/logging.py  # 按日轮转日志、错误码表、每日运行摘要
│   └── cli.py         # 运维与排障通道（status / reprocess / export）
├── config/            # 可编辑切面清单（version / effective_from；口径须科室确认）
├── data/samples/      # 脱敏样例（<EXAMPLE_*> 占位，含两份 500 条跑批样例）
├── docs/
│   ├── concepts/visual-target.md   # 视觉目标卡（设计意图）
│   └── screenshots/                # 真实终端 / 页面 / SSE / CSV 证据
├── requirements.txt / .gitignore / qrcode.jpg
└── README.md
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)