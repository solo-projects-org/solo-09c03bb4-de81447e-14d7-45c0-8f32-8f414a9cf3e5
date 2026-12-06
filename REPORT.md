# 完工报告：对开旧报页缝登记与 OCR 归页服务

- 日期：2026-12-05
- 工作目录：`/workspace`（git 仓库，基线提交 `1e60328` 为空树；本次所有产物均在工作区，未代为提交）
- 技术栈：FastAPI 0.115.6 + Pydantic v2 + Uvicorn 0.34 + SQLite（标准库 `sqlite3`，WAL）+ Docker Compose

---

## 一、任务要求与落地对照

| # | 题目要求 | 实现位置 | 状态 |
|---|---|---|---|
| 1 | FastAPI 登记原图尺寸和竖直页缝 | `POST /api/images`（`app/main.py`、`app/service.py: register_image`）；校验 `0<seam_x<width`，重复 ID 409 | ✅ |
| 2 | 每张图可改缝一次 | `POST /api/images/{id}/seam`；`seam_changes` 表以 `image_id` 为主键（每图至多一行），第二次改缝返回 **409 `SEAM_CHANGE_ALREADY_USED`**；同值/越界 422 | ✅ |
| 3 | 按裁页版号和左右页接收整页文字与页内像素框，SQLite 留存 | `POST /api/ocr-results`，表 `crop_versions / ocr_pages(UNIQUE(crop_version,side)) / ocr_boxes`；整页文字与逐框（含框文字、序号）事务落盘；同键重传整页替换 | ✅ |
| 4 | 查询现行两页；复扫按整页替换，空结果也算 | `GET /api/images/{id}/current-pages`；改缝后同现行缝的回传即复扫，整页采用其 `text+boxes`；`text=""且boxes=[]` 落库为有效复扫，状态 `rescanned_empty` 并计入覆盖 | ✅ |
| 5 | 其余页可沿用初次识别框，包括迟到回传 | 未复扫侧从全部旧世代框池装配；迟到的旧裁版 `(cv-init,right)` 在改缝/左页复扫后到达仍被接收、还原、归页、换算（演示阶段 5） | ✅ |
| 6 | 框先还原到原图，再按现行页缝归页并换算坐标 | `restore_to_original → assign_and_convert`（`app/service.py`）：左原点 `(0,0)`、右原点 `(crop_seam,0)`；归页后右页 `x'=X-seam`；边界 `X2==s` 归左、`X1==s` 归右、严格跨越才判 cross | ✅ |
| 7 | 跨缝旧框单列待重识别，直到两页都收到复扫 | 响应 `pending_reocr`（含原图坐标、来源裁版/侧/旧缝）；`rescan_coverage.both` 为真时 `reocr_status=resolved`、活动队列清空；`cross_seam_old_box_count` 与 `cross_seam_boxes_all` 保留审计；另有 `GET /api/images/{id}/pending-reocr` | ✅ |
| 8 | 一次查询只用同一份已提交状态 | 查询在单个 `BEGIN` 只读事务内读完所有表再做纯函数装配；WAL 一致性快照；响应回带单调递增 `state_version`（`meta` 表，每次写事务同提交 +1） | ✅ |
| 9 | 写入失败照旧供数 | 查询路径零写入；写事务 `BEGIN IMMEDIATE` 异常整体回滚；专项测试模拟 `ingest_ocr` 故障返回 500 后 `current-pages`/列表仍 200 供数；另有事务回滚测试与 6 写 4 读并发测试 | ✅ |
| 10 | Docker Compose 启动 + 三组演示请求 | `Dockerfile`（python:3.11-slim、健康检查、`uvicorn app.main:app`、`/data` 卷）、`docker-compose.yml`（`api` + 可选 `demo` profile 服务、健康依赖、命名卷）；`scripts/demo.sh`（curl 全序列，含**改缝 / 一页复扫 / 旧结果迟到**三段中文标记）与 `scripts/demo.py`（52 项断言，纯标准库，可在容器内跑） | ✅（compose 未在本沙箱实际执行，见第四节） |
| 11 | 完工前核对改动、自测关键流程、写清功能/实测/待办 | 16 项 pytest 全过；真实 Uvicorn + 两个演示脚本实跑；本报告 | ✅ |

### 坐标流水线的实测数字（演示构造：原图 2400×1800，旧缝 1200 → 新缝 1180）

| 框（来源） | 页内坐标 | 还原原图坐标 | 现行归页 | 现行页内坐标 |
|---|---|---|---|---|
| 「右页正文」旧 cv-init/right，迟到 | `(50,300)-(300,360)` | `(1250,300)-(1500,360)` | 右 | `(70,300)-(320,360)` |
| 「缝右窄栏」旧 cv-init/left | `(1185,700)-(1198,740)` | `(1185,700)-(1198,740)` | 跨缝边界右侧→**右** | `(5,700)-(18,740)` |
| 「跨缝标题」旧 cv-init/left | `(1160,500)-(1200,560)` | `(1160,500)-(1200,560)` | **跨越 1180** | 不分配，进 `pending_reocr` |
| 「新左页标题」复扫 cv-rescan-left | `(80,120)-(600,190)` | 同左（缝相同恒等） | 左（整页替换） | `(80,120)-(600,190)` |

中间态查询的真实完整响应样例：`docs/example-current-pages.json`。

---

## 二、交付物清单

```
app/
  __init__.py        版本
  db.py              SQLite schema、Database、write_tx/read_tx 快照、state_version
  schemas.py         ImageCreate / SeamChangeIn / CropVersionCreate / OcrResultIn / BoxIn
  service.py         登记、改缝一次、裁版/回传留存、坐标流水线、current-view 纯装配
  main.py            create_app 工厂 + 11 个端点（9 个路径模板）+ 统一 ApiError JSON 处理
tests/
  conftest.py                    临时库 + TestClient 夹具
  test_core_flow.py              题目主剧情全链路（含精确坐标断言、空复扫、队列开闭）
  test_api_rules.py              规则/校验/幂等/容错/回滚/并发/边界（11 项）
  test_delivery_artifacts.py     Dockerfile/compose/演示脚本交付核对（3 项）
scripts/
  demo.sh            curl 演示序列（18 个请求，状态码逐条核对，可重复运行）
  demo.py            标准库端到端演示（52 项断言，退出码 0/1/2）
  run_local.py       无 Docker 本地启动器
docs/
  openapi.json                       导出的 OpenAPI（9 个路径、11 个操作）
  example-current-pages.json          中间态真实响应样例
  self-test-pytest.txt                pytest -v 完整输出
  self-test-demo-py.log               demo.py 实跑完整日志（52 断言）
  self-test-demo-sh.log               demo.sh 实跑日志（18/18 状态符合）
Dockerfile  docker-compose.yml  .dockerignore  requirements.txt  requirements-dev.txt
pytest.ini  README.md  REPORT.md  data/.gitkeep
```

接口一览（均带中文 summary，Swagger `/docs` 可交互）：
`GET /healthz`、`GET /`、`POST/GET /api/images`、`GET /api/images/{id}`、
`POST /api/images/{id}/seam`、`GET /api/images/{id}/current-pages`、
`GET /api/images/{id}/pending-reocr`、`POST /api/crop-versions`、
`POST/GET /api/ocr-results`。

---

## 三、实测结果（本沙箱真实执行，2026-12-05）

> 沙箱为 Linux + Python 3.11.2，**无 Docker CLI/daemon、无 root、系统 Python 无 pip**；
> 我在 `/tmp/venv` 用 get-pip 引导出独立虚拟环境并安装
> `fastapi==0.115.6 / uvicorn[standard]==0.34.0 / pydantic 2.14.4 / httpx 0.28.1 / pytest 8.3.4 / PyYAML`
> （与 `requirements.txt` 锁定版本一致），所有自测均在该环境完成。

1. **单元/集成测试：16 passed**（`PYTHONPATH=. python -m pytest -v`，证据
   `docs/self-test-pytest.txt`）。覆盖：
   - 主剧情：登记→初次左框（含跨缝/窄条）→改缝→二次改缝 409→左页复扫替换→
     迟到右页→查询坐标/归页/队列断言→空右复扫后队列 resolved；
   - 空复扫独立用例（空白文本 + 零框也标记覆盖、状态 `rescanned_empty`）；
   - 重复登记 409、缝位越界/同值/未知图、框矩形校验、框越出裁页 422；
   - 未知裁版无几何 → 422；内嵌 `image_id+crop_seam_x` 自动补登成功；
   - 同 `(crop_version,side)` 重传整页替换；
   - `test_write_failure_still_serves_committed_data`：注入写入故障致 POST 500 后，
     `current-pages` 与 `/api/images` 仍 200 且数据正确；
   - 写事务中途异常回滚、`state_version` 不增长；
   - 6 并发写入 + 4 并发读取无错误（SQLite WAL + busy_timeout）；
   - 缝边界等值语义（X2==s 归左、X1==s 归右、严格跨越 cross）；
   - Dockerfile/compose/演示脚本内容核对。
2. **真实 HTTP 端到端（Uvicorn 起在 127.0.0.1:8000，最终代码）**：
   - `python scripts/demo.py` → **退出码 0，52 项断言全部 ✅**
     （`docs/self-test-demo-py.log` 末尾：`🎉 演示全部通过：52 项断言成功。`）；
   - `bash scripts/demo.sh` → **退出码 0，18 个请求状态码全部符合期望**
     （200/201/409 序列，`docs/self-test-demo-sh.log` 末尾
     `演示请求序列完成：所有状态码符合预期 ✅`）；
   - `GET /docs` → 200；`/openapi.json` 导出 9 个路径、11 个操作；服务日志无任何
     error/traceback/500。
3. **SQLite 留存核对**：一轮双脚本运行后库内 `images=4、seam_changes=4、
   crop_versions=8、ocr_pages=10、ocr_boxes=14`，`meta.state_version` 单调
   递增到 24（每次提交 +1），证明登记/改缝/回传均事务落盘。
4. **静态校验**：`bash -n scripts/demo.sh` 通过；`docker-compose.yml` 经
   PyYAML 解析通过且结构断言进入 pytest；`python -m compileall app scripts tests` 通过。

复现命令：

```bash
# 方式 A：Docker（评审/目标环境）
docker compose up --build -d
bash scripts/demo.sh                         # 宿主机有 curl/python3
docker compose --profile demo up --build demo # 或容器内跑带断言 demo

# 方式 B：本地 Python
pip install -r requirements-dev.txt
PYTHONPATH=. python -m pytest -q
python scripts/run_local.py &
python scripts/demo.py
bash scripts/demo.sh
```

---

## 四、环境限制（如实说明）

- **本构建沙箱没有 Docker**：无 `docker`/`docker-compose`/`podman` 等 CLI，
  也没有 `/var/run/docker.sock` 与 dockerd，且当前用户无 sudo。因此
  **未能在本机实际执行 `docker compose build/up`**。已做的等价验证：
  Dockerfile 基础镜像与依赖版本（Python 3.11 + 同一 `requirements.txt`）与
  自测环境一致；容器启动命令即我实跑的 `python -m uvicorn app.main:app
  --host 0.0.0.0 --port 8000`；compose YAML 与 Dockerfile 关键配置由
  `tests/test_delivery_artifacts.py` 强制核对。目标环境执行
  `docker compose up --build` 应可直接启动；若构建环境无法访问 PyPI 需配置镜像源。
- 沙箱系统 Python 缺 pip/ensurepip，自测用的是 `/tmp/venv`（工作区外），
  不影响交付代码与镜像构建。
- 演示脚本每次用时间戳+PID 生成唯一 ID，可反复运行不冲突；未提供
  `POST /admin/reset` 之类清库接口（避免误删），容器侧可用
  `docker compose down -v` 清空演示数据。

## 五、待完成项 / 后续建议

1. 在具备 Docker 的评审环境执行一次 `docker compose up --build` 与
   `docker compose --profile demo up --build demo`，补齐容器侧实测记录
   （本报告的应用逻辑已在同版本运行时与真实 HTTP 下验证）。
2. 生产化补强：API 鉴权与操作审计（改缝是高风险一次性操作，建议加操作者身份/
   审批）、请求速率限制、SQLite 定期备份与迁移版本表（当前 schema 为
   `CREATE TABLE IF NOT EXISTS` 初始化）。
3. 坐标能力扩展：目前框为整数轴对齐矩形、竖缝为单一 x 坐标且裁页按整高裁切；
   若旧报存在倾斜/双缝/非矩形框，需要多边形框与仿射变换。
4. 复扫选择策略目前为“同一现行缝下取 `state_version` 最新一条/侧”，
   且改缝额度严格一次；若业务允许档案员二次复核改缝，需要引入缝版本链与
   多代复扫覆盖规则（表结构已预留 `seam_changes` 单行约束，放开即可演进）。
5. 未做图片二进制与裁图产物管理——本服务只登记尺寸/缝位与坐标数据，
   不存储原图/裁页图像文件；如需在查询响应中返回裁页图片 URL，需对接对象存储。
6. 装配出的未复扫页 `text` 由框文字按阅读顺序拼装（框内带 text 时）；
   若 OCR 框不带文字而只有整页 `text`，当前保留在 `legacy_full_texts`/
   `/api/images/{id}` 详情中，后续可做整页文本到新版面的切分对齐。
