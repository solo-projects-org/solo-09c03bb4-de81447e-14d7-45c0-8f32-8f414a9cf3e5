# 对开旧报 · 页缝登记与 OCR 归页服务

档案员给对开旧报（一张含左右两页的跨页扫描原图）修正了竖直页缝，而全文库仍会收到
**初次 OCR** 的结果。本服务用 FastAPI + SQLite 承接这条链路：

1. 登记原图尺寸与**初始竖直页缝**；**每张图只允许改缝一次**；
2. 按 **裁页版号 + 左右页** 接收整页文字与**页内像素框**，SQLite 事务留存；
3. 查询**现行两页**时：
   - 改缝后到达的**复扫**按整页替换该页（**空文本 + 空框也算一次有效复扫**）；
   - 未复扫的页沿用初次识别框——包括改缝/复扫之后才到的**迟到回传**；
   - 所有框**先还原到原图坐标**，再按**现行页缝归页**并**换算成现行页内坐标**；
   - 跨越现行缝的旧框进入 `pending_reocr` **单列待重识别**，直到**左右两页都收到复扫**才清空；
4. 一次查询在单个 SQLite 快照事务内完成，**只使用同一份已提交状态**（响应带 `state_version`）；
5. 查询路径只读、不写入；写入事务失败整体回滚，**已提交数据照常供数**。

### 读框与归页缓存（本次新增）

两个查询接口 `current-pages` 与 `pending-reocr` **复用同一份读框与归页结果**：

- 框在读取时一次性**还原为原图坐标并按图缓存**；改缝后重新归页直接复用这些原图框，
  只重新执行按新缝的**归页+换算**，不重复读框、不重复还原；
- 缓存框数有**可配置总上限** `OCR_BOX_CACHE_MAX_BOXES`（默认 50000，设 `0` 关闭）；
  单图框数超过上限时**不缓存、每次完整重读/换算，但仍完整出数**；多图超容量按 LRU 淘汰；
- 一张图查过之后**只回传一页**（复扫整页替换/迟到页）且缓存容得下整图时，重查
  **只从 SQLite 取回变化页的框**，其余页复用缓存（partial hit）；
- 同版本再查（含两个接口互相切换）为 full hit：**零 SQLite 读框、零重复换算**，
  连装配好的现行两页视图也按 `state_version` 绑定复用；
- 缓存项绑定 `state_version`：任何写入推进版本后，旧缓存自动走重建/增量合并，
  一次查询装配所用数据始终来自该次查询的同一个 SQLite 快照事务。

观测端点（只读，不写入）：`GET /api/_internal/box-cache/stats` 返回
`sqlite_box_reads`（实际读框行数）、`restorations`（还原次数）、`conversions`
（归页换算次数）、`full_hits/partial_hits/seam_reassign_hits/misses`、
`cached_images/cached_boxes_total/max_boxes` 等自测计数；另有
`POST .../reset-stats`、`POST .../clear`。

---

## 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、应用工厂 create_app
│   ├── schemas.py      # Pydantic 请求模型与坐标校验
│   ├── service.py      # 领域逻辑：改缝、留存、坐标流水线、现行两页装配
│   ├── cache.py        # 读框/归页缓存 BoxCache：原图框缓存、总上限、LRU、命中计数
│   └── db.py           # SQLite schema、事务/快照上下文、state_version、挂载 BoxCache
├── scripts/
│   ├── demo.sh         # curl 版演示请求序列（改缝 / 一页复扫 / 旧结果迟到…）
│   ├── demo.py         # 仅标准库的端到端演示，含 52 项断言（可在容器内运行）
│   ├── selftest_cache.py # 缓存自测：实测读框/还原/换算次数（56 项断言）
│   └── run_local.py    # 本地无 Docker 启动器
├── tests/              # pytest：核心流程、规则/容错/并发、缓存专项、交付物核对（27 项）
├── docs/
│   ├── openapi.json            # 导出的 OpenAPI 3 文档
│   └── example-current-pages.json  # 中间态（仅左页复扫）真实查询响应样例
├── data/               # 运行期 SQLite 与日志（gitignore，容器内挂载 /data 卷）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── pytest.ini
└── REPORT.md           # 完工报告：功能清单 / 实测结果 / 待完成项
```

## 快速开始（Docker Compose，推荐）

```bash
# 构建并后台启动 API（数据持久化到命名卷 newspaper-data → /data/newspaper.db）
docker compose up --build -d

# 查看健康检查与日志
curl http://localhost:8000/healthz
docker compose logs -f api

# 运行自带演示（宿主机需 curl + python3）
bash scripts/demo.sh

# 或在容器内运行带断言的 Python 演示（无需宿主机依赖）
docker compose --profile demo up --build demo
```

打开交互式文档：<http://localhost:8000/docs>（Swagger UI），OpenAPI 见
<http://localhost:8000/openapi.json>。

停止 / 清理：

```bash
docker compose down          # 停止，保留数据卷
docker compose down -v       # 停止并删除 SQLite 数据
```

## 本地运行（无 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python scripts/run_local.py          # 等价于 uvicorn app.main:app --host 0.0.0.0 --port 8000
# 自定义：PORT=9000 DB_PATH=./data/x.db python scripts/run_local.py
```

## 演示剧情（`scripts/demo.sh` / `demo.py`）

固定构造一张 `2400×1800` 原图，初始缝 `seam_x=1200`，档案员改为 `1180`（左移 20px）：

| 步骤 | 请求 | 验证点 |
|---|---|---|
| 1 | `POST /api/images` | 登记尺寸与初始缝 1200 → 201 |
| 2 | `POST /api/crop-versions` + `POST /api/ocr-results`（`cv-init`/left） | 初次左页 3 个框：干净框 A、跨缝框 C `[1160,500,1200,560]`、窄条框 B `[1185,700,1198,740]` |
| 3 | `POST /api/images/{id}/seam` `{seam_x:1180}` | 改缝成功；**再改一次 → 409 `SEAM_CHANGE_ALREADY_USED`** |
| 4 | `POST /api/ocr-results`（新版 `cv-rescan-left`/left，缝 1180） | **一页复扫**，左页整页替换 |
| 5 | `POST /api/ocr-results`（旧版 `cv-init`/right，缝 1200） | **旧结果迟到**，仍被留存并参与归页 |
| 6 | `GET /api/images/{id}/current-pages` | 左=`rescanned`；右=`initial_remapped`，旧右框换算为 `(70,300,320,360)`；B 归右页换算 `(5,700,18,740)`；C 进入 `pending_reocr`；覆盖 `{left:true,right:false}` |
| 7 | 另一张图提交 `text:"",boxes:[]` 复扫 | 空结果也算 → `rescanned_empty`、覆盖为 true |
| 8 | 补齐右页复扫 | `reocr_status=resolved`、`pending_reocr=[]`（跨缝计数仍保留审计） |

完整请求序列见 `scripts/demo.sh`；带断言的可执行版本见 `scripts/demo.py`
（`BASE_URL` 可指向任意运行实例，退出码 0 即全部通过）。

## API 参考

所有业务接口返回 JSON；错误体统一为
`{"error":{"code":"...","message":"...","details":{...}}}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查（Compose healthcheck 使用） |
| POST | `/api/images` | 登记原图 `{image_id,width,height,seam_x,title?}`；`seam_x` 须 `0<seam_x<width`；重复 `image_id` → 409 |
| GET | `/api/images` | 原图列表（含改缝次数、现行帧页覆盖数、`state_version`） |
| GET | `/api/images/{image_id}` | 详情：原图、改缝记录、裁页版号、全部 OCR 页（含框数/全文） |
| POST | `/api/images/{image_id}/seam` | 改缝 `{seam_x,reason?}`；**每图仅一次**，第二次 → 409；同值/越界 → 422 |
| GET | `/api/images/{image_id}/current-pages` | **核心查询**：现行左右两页 + 覆盖状态 + 待重识别队列 |
| GET | `/api/images/{image_id}/pending-reocr` | 跨缝旧框队列（活动队列 + 跨缝全集审计） |
| POST | `/api/crop-versions` | 登记裁页版号 `{crop_version,image_id,seam_x,kind?}`；重复且一致幂等 200，冲突 409 |
| POST | `/api/ocr-results` | 接收 OCR：`{crop_version,side:"left"|"right",text,boxes:[{seq?,text?,x1,y1,x2,y2}]}` |
| GET | `/api/ocr-results?image_id=&crop_version=` | 查询已留存 OCR 页（含全部框） |
| GET | `/api/_internal/box-cache/stats` | 读框缓存观测：命中分类、实际读框/还原/换算次数、容量（自测用） |
| POST | `/api/_internal/box-cache/reset-stats` | 清零缓存自测计数器（不清缓存框） |
| POST | `/api/_internal/box-cache/clear` | 清空读框缓存（下次查询整图重读） |

`POST /api/ocr-results` 的裁版几何有两种提供方式：

- 先 `POST /api/crop-versions` 登记 `crop_version → image_id + seam_x`（推荐，
  `kind:"initial"|"rescan"|"unknown"` 标记世代）；
- 或在 OCR 回传中内嵌 `image_id` 与 `crop_seam_x`，服务端在同一事务内补登裁版
  （适配“OCR 回调先到、裁版登记后补”的真实链路）；两者都没有 → 422
  `CROP_GEOMETRY_REQUIRED`。

同一 `(crop_version, side)` 重复回传按**整页替换**（文字与框在一个事务内重建）。
框必须落在该裁页范围内（左页宽 `seam_x`，右页宽 `width-seam_x`，高 `height`），
否则 422 `BOX_OUT_OF_CROP`。

### 坐标约定与换算

```
原图坐标 O=(X,Y)：原点左上角，x 向右、y 向下。
初始/某裁版缝位 c：
  左页裁切原点 (0,0)      ：O_x = page_x + 0
  右页裁切原点 (c,0)       ：O_x = page_x + c
查询时现行缝 s（= images.seam_x）：
  O_x <= s            → 现行左页，page_x' = O_x
  O_x >= s            → 现行右页，page_x' = O_x - s
  O_x < s < O_x       → 跨缝 → pending_reocr（边界：X2==s 归左，X1==s 归右）
```

`current-pages` 中每个页面框同时给出：

- 顶层 `x1,y1,x2,y2`：**现行页内坐标**（直接可用于当前裁页图像）；
- `restored_original_box`：还原后的**原图坐标**；
- `provenance`：来源（`rescan_callback` / `initial_ocr`、裁版号、源左右页、旧缝位）。

### `current-pages` 响应要点

```jsonc
{
  "image_id": "...",
  "state_version": 31,                 // 本次读取的已提交状态版本
  "image": { "width": 2400, "height": 1800,
             "initial_seam_x": 1200, "seam_x": 1180, "seam_changed": true,
             "seam_change": {"from_seam_x": 1200, "to_seam_x": 1180, ...} },
  "pages": {
    "left":  { "status": "rescanned",            // rescanned | rescanned_empty
               "whole_page_replaced": true, "text": "...", "boxes": [...] },
    "right": { "status": "initial_remapped",      // 未复扫：旧框流水线归页
               "text": "由框文字按阅读顺序拼装", "boxes": [...],
               "legacy_full_texts": [ ... ] }
  },
  "rescan_coverage": {"left": true, "right": false, "both": false,
                      "missing_sides": ["right"]},
  "pending_reocr": [ /* 跨缝旧框，仅 waiting 时非空 */ ],
  "cross_seam_old_box_count": 1,                   // 审计计数（队列清空后仍保留）
  "cross_seam_boxes_all": [ /* 全部跨缝框 */ ],
  "reocr_status": "waiting_for_rescan",            // waiting_for_rescan | resolved | not_required
  "message": "..."
}
```

页面 `status` 取值：`rescanned` / `rescanned_empty`（复扫整页替换，空结果有效）、
`initial_registered` / `initial_empty`（图未改缝，登记缝即现行缝，初次结果原样沿用）、
`initial_remapped`（改缝后该页未复扫，沿用初次框经坐标流水线归页）、
`no_available_boxes`（既无复扫也无可归页旧框）。

## 持久化与一致性

SQLite 表：`images`、`seam_changes`（`image_id` 主键即每图至多一条改缝记录）、
`crop_versions`、`ocr_pages`（`UNIQUE(crop_version,side)`）、`ocr_boxes`，
外加 `meta(state_version)`。连接启用 WAL、外键、`busy_timeout`。

- **写入**：每请求一个 `BEGIN IMMEDIATE` 事务，登记/改缝/回传与 `state_version+1`
  同事务提交；异常回滚，不会留下半页框。
- **查询**：一个 `BEGIN` 只读事务读完图、改缝、裁版、全部 OCR 页与框，再做纯函数装配；
  WAL 快照保证一次查询内所有数据来自同一已提交版本。
- **写入失败照旧供数**：`GET current-pages` 等读接口不产生任何写操作；
  即使写入路径故障（见测试 `test_write_failure_still_serves_committed_data`），
  已提交数据仍正常返回。
- **读框缓存一致性**：缓存是进程内只读加速层（`app/cache.py` 的 `BoxCache`），
  不参与任何写事务。缓存项按 `state_version` 绑定，读快照事务内先比对版本：
  版本未变才整项复用（full hit），版本变化则按同事务数据重建（seam reassign /
  partial / miss），因此缓存不会让一次查询读到跨版本的拼接状态。

## 测试

```bash
pip install -r requirements-dev.txt   # 含 pytest、httpx、PyYAML
PYTHONPATH=. python -m pytest -q
python scripts/run_local.py &
python scripts/demo.py
bash scripts/demo.sh
```

当前 **27 项测试全部通过**，覆盖：核心剧情全链路与精确坐标断言、空复扫计数、
改缝一次/冲突/越界、框校验与裁页范围、重复回传整页替换、未知裁版几何补登、
写入故障后仍供数、写事务回滚、6 写 + 4 读并发、坐标边界语义、
**读框缓存（full/partial/seam-reassign 命中、超上限完整出数、LRU、并发自洽、
有/无缓存结果等价，11 项）**、Docker Compose/Dockerfile/演示脚本交付物核对。

另附针对运行实例的缓存自测脚本 `scripts/selftest_cache.py`（纯标准库，56 项断言）：

```bash
python scripts/run_local.py &        # 或 docker compose up --build -d
python scripts/selftest_cache.py     # 实测读框/还原/换算次数与各命中路径
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `DB_PATH` | `data/newspaper.db`（容器内 `/data/newspaper.db`） | SQLite 数据库文件路径 |
| `OCR_BOX_CACHE_MAX_BOXES` | `50000`（容器内同值，可经 compose 覆盖） | 读框缓存的**框数总上限**（全库缓存项合计）；`0` 关闭缓存；超上限的图不缓存但完整出数 |
| `HOST` / `PORT`（仅 `scripts/run_local.py`） | `0.0.0.0` / `8000` | 本地启动监听 |
| `BASE_URL`（演示脚本） | `http://127.0.0.1:8000` | demo/selftest 请求目标 |

> Compose 支持 `OCR_BOX_CACHE_MAX_BOXES=10000 docker compose up --build -d`
> 这样在宿主机覆盖容器内上限，无需改镜像。
