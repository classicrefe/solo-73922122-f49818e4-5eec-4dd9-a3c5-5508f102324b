# 骑马钉返印 API

印房返印骑马钉小册时复用旧印张的排程服务。提交新版页序和旧印张，服务自动拼版、
择优分配旧纸、生成返印单，并支持派工确认完工与报废重排。

- FastAPI + SQLite（标准库 `sqlite3`，JSON 存嵌套数据）
- 纯 Python 精确求解分配（位掩码 DP），无外部求解器

## 业务规则

**拼版**：新版页序在末尾补白凑足 4 的倍数，再按骑马钉从外到内拼版。
第 `i` 张（`i` 从 0 开始，0 为最外，页码从 1 开始，共 `N` 页）：

| | 左页 | 右页 |
|---|---|---|
| 正面（折后外侧） | `N-2i` | `2i+1` |
| 背面 | `2i+2` | `N-2i-1` |

**旧纸复用**：旧纸按原朝向使用（正反面、左右不可对调），每张至多一次；
已印面的左右页须与该位置新版拼版完全一致，未印面不限、按新版内容补印；
纯空白面免印。

**优化目标**：先尽量少用新纸（尽量多复用）；新纸用量相同时，选待印面总数
最少的方案。重排时在目标值相同的情况下尽量不动原安排。

**派工与完工**：每个位置签发一个派工号；完工凭该位置当前有效派工确认
（重复确认幂等）。报废未完工的旧纸后自动重排：已完工的纸留在原位；被改派
位置的旧派工退回（再凭它确认返回 409），并签发新派工；未改派位置保留原
派工，仍可按原安排确认。

**用纸识别（`NEW` 同名问题）**：`NEW` 是「领新纸」的 `use` 哨兵值，但旧纸
编号允许取任意非空字符串，包括 `"NEW"`。因此每个位置另有来源标记
`paper_source`：`"old"` 表示复用旧纸（此时 `use` 为旧纸编号，可能也是
`"NEW"`），`"new"` 表示领新纸（`use="NEW"`）。`summary.old_sheets_used` /
`summary.new_paper` 按 `paper_source` 统计实际来源。来源持久化在
`positions.paper_source` 列，重启（含 Compose 命名卷重新挂载）后仍可区分。

**升级前历史工单**：旧库的 `positions` 没有来源列，启动时自动加列并回填：
编号不是 `NEW` 的记录回填为 `old`；工单未提交过编号 `NEW` 的旧纸时，
`NEW` 标记回填为 `new`。若工单确实录入过编号 `NEW` 的旧纸、且仍存在
`assignment='NEW'` 的升级前记录，则两种来源无法考证：查询保留原始记录，
同时返回 `needs_review: true`、`review` 与含「待核对」的 `warnings`/
`warning`；核对完成前该单的确认与报废一律 `409`。其余历史工单回填后按原
派工继续处理。人工核对可直接更新该列：
`UPDATE positions SET paper_source='old' /* 或 'new' */ WHERE work_order_id=? AND pos_index=?;`
全部存疑行补齐后 `needs_review` 自动消失。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# API: http://localhost:8000  文档: http://localhost:8000/docs
```

SQLite 数据落在命名卷 `reprint-data`（容器内 `/data/app.db`）。

### 本地开发

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # 数据在 ./data/app.db（可用 DB_PATH 覆盖）
pytest                               # 运行测试
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/work-orders` | 提交新版页序与旧印张，生成返印单（201） |
| `GET` | `/work-orders` | 工单列表（含汇总） |
| `GET` | `/work-orders/{oid}` | 工单当前状态 / 返印单 |
| `POST` | `/work-orders/{oid}/positions/{i}/confirm` | 凭派工号确认位置 `i` 完工 |
| `POST` | `/work-orders/{oid}/scrap` | 报废旧印张并重排 |

### 创建工单

```bash
curl -X POST http://localhost:8000/work-orders \
  -H 'Content-Type: application/json' -d '{
  "pages": ["COVER", "P2", "P3", "P4", "P5"],
  "old_sheets": [
    {"id": "S1", "front": {"left": null, "right": "COVER"}, "back": null},
    {"id": "S2", "front": null, "back": {"left": "P4", "right": "P5"}},
    {"id": "S3", "front": {"left": "OLD", "right": "STUFF"}, "back": null}
  ]}'
```

- `pages`：1–48 项，内容编号可重复；`null` 表示空白页；数字编号会规整为字符串。
- `old_sheets`：至多 40 张；`front`/`back` 为折后外侧正面与背面，`null` 表示该面未印。

响应（节选）：`positions` 从外到内列出每个位置——`use` 为旧纸编号或 `NEW`
（领新纸），`paper_source` 为规范来源字段（`old` 复用旧纸 / `new` 领新纸；
升级前存疑记录为 `null`，其 `source` 为 `unknown`、位置级
`needs_review=true`、`paper_source_label="待核对"`）。同时附 `source`、
`kind`、`paper_type`、`use_type`、中文标签 `paper_source_label`/
`source_label` 以及 `is_old_sheet`/`is_new_paper` 等同义标记；
`faces_to_print` 为还要印的面，`dispatch_id` 为该位置派工号；`summary`
给出按实际来源统计的新纸用量与待印面数。

> 旧纸编号可以是 `"NEW"`：此时 `use` 同样显示 `"NEW"`，但
> `paper_source="old"`，不会被算成新纸。报废该纸后该位置改为
> `paper_source="new"`、重列待印面并换发派工号。

### 确认完工

```bash
curl -X POST http://localhost:8000/work-orders/$OID/positions/0/confirm \
  -H 'Content-Type: application/json' -d '{"dispatch_id": "<位置0的dispatch_id>"}'
```

### 报废重排

```bash
curl -X POST http://localhost:8000/work-orders/$OID/scrap \
  -H 'Content-Type: application/json' -d '{"sheet_ids": ["S2"]}'
```

响应中的 `returned_dispatches` 列出被改派位置及其已退回的旧派工号。
注意旧纸编号与领新纸哨兵都可能显示为 `"NEW"`，是否真的换纸要结合位置上的
`paper_source` 判断（例如旧纸 `NEW` 报废后：`old="NEW"`、`new="NEW"`，
但来源已由 `old` 变 `new`，派工号也已换发）。

### 错误码

`404` 工单/位置/派工/旧印张不存在；`409` 派工不属于该位置、旧派工已退回、
报废已完工或已报废的旧纸、或工单为升级前来源存疑（`needs_review` 待核对，
核对前拒绝确认与报废）；`422` 请求体校验失败（页数/张数超限、编号重复等）。

## 演示

启动服务后执行（需本机有 `python3` 解析 JSON）：

```bash
./demo.sh                  # 或 ./demo.sh http://localhost:8000
```

演示完整流程：建单 → 位置 0 派工确认 → 报废 S2 重排 → 旧派工确认被退回（409）
→ 新派工确认 → 纯空白面免印；随后演示编号恰为 `NEW` 的旧纸：建单即识别为
复用旧纸 → 报废后待印面重列、派工换发 → 原号确认 409、新号确认 200 →
已完工的同名旧纸报废被 409 拒绝。

升级前历史工单（存疑待核对 / 无同名旧纸可正常继续两种）另有脚本：

```bash
./demo_legacy.sh                              # Compose：经 docker compose exec 播种
./demo_legacy.sh --local ./data/app.db http://localhost:8000   # 本机直接播种
```

## 结构

```
app/
  imposition.py          补白 + 骑马钉拼版
  planner.py             旧纸分配优化（位掩码 DP：先最少新纸，再最少待印面）
  service.py             建单 / 确认 / 报废重排 / 历史工单核对业务逻辑
  db.py                  SQLite 连接、建表与升级迁移回填
  schemas.py             请求校验（Pydantic）
  main.py                FastAPI 路由
  seed_legacy_demo.py    构造升级前历史工单的演示/核对辅助脚本
tests/                   pytest（拼版、优化器、用纸识别、端到端 API）
demo.sh                  报废/确认（含 NEW 同名旧纸）API 演示
demo_legacy.sh           升级前存疑工单待核对演示
```

## 限制

- 单进程 SQLite，适合单店/单机等场景；未做鉴权。
- 内容编号按字符串精确匹配（数字会规整为字符串，如 `1` 与 `"1"` 视为同一编号）。
