# 完工报告：读框/归页缓存与两个查询接口复用

- 日期：2026-12-06
- 工作目录：`/workspace`（git 仓库；本轮在基线「对开旧报页缝登记与 OCR 归页服务」上增量改造，未代为提交）
- 技术栈：FastAPI 0.115.6 + Pydantic v2 + Uvicorn 0.34 + SQLite（标准库 `sqlite3`，WAL）+ Docker Compose

---

## 一、需求与落地对照

| # | 题目要求 | 实现位置 | 状态 |
|---|---|---|---|
| 1 | 全文库查现行两页、档案员查待重识别清单，**两接口复用读框和归页结果** | `service.get_current_pages/get_pending_reocr` 共用 `db.box_cache`（`app/cache.py`）；`pending-reocr` 内部复用同一份快照与已装配视图，同版本零额外读框/换算 | ✅ |
| 2 | 旧报只重传一页、两处查询仍要重读并换算整图 OCR 框的旧口径，改为复用 | 框在读取时一次性还原为**原图坐标并按图缓存**；装配只做归页+换算，未变页归页结果也按 `(页,框)` 缓存复用 | ✅ |
| 3 | 给缓存框数设**可配置总上限**，超上限的图也要**完整出数** | `OCR_BOX_CACHE_MAX_BOXES`（默认 50000，`0` 关闭）；超上限图不入缓存、每次整图重读/完整换算但响应完整；多图超容量按 LRU 淘汰 | ✅（实测 cap=2/cap=0） |
| 4 | 图查过后**只覆盖回传一页**且缓存容得下整图时，重查任一接口**只从 SQLite 取回并换算这一页的框** | `BoxCache.get_snapshot` 的 partial hit：只重读变化页框；`AssignmentReuse` 让未变化页零换算，仅变化页（实测 1 框）读框+还原+换算 | ✅（实测读框/换算计数） |
| 5 | **改缝后**直接用已缓存原图框按新缝重新归页 | seam reassign hit：页集合未变时零 SQLite 读框、零重复还原，所有框按新缝重新归页换算 | ✅（实测零读框、换算数=框数） |
| 6 | 沿用 API 格式，**空复扫也算整页替换** | 响应字段/错误体/路径全部不变；`rescanned_empty`、空复扫覆盖语义由基线测试与演示持续验证 | ✅ |
| 7 | 回传/改缝与查询**交错**时，现行两页、复扫覆盖、待重识别框须来自**该次查询的同一份已提交状态** | 缓存项按 `state_version` 绑定；`get_snapshot` 在单个 `BEGIN` 快照事务内读 meta 版本并比对，版本不一致即按同事务数据重建（seam/partial/miss），full hit 只在版本相等时复用；专项并发测试 8 写 8 读无异常、每响应自洽 | ✅ |
| 8 | **写入失败照旧供数** | 查询路径零写入；写事务异常整体回滚，缓存只读加速层不参与写；专项测试注入 500 后已提交数据仍 200 供数且缓存可命中 | ✅ |
| 9 | 用现有 Docker Compose 启动，附**覆盖回传和改缝**的 API 请求 | `docker-compose.yml`（注入 `OCR_BOX_CACHE_MAX_BOXES`）、`Dockerfile`（同变量默认值）；`scripts/demo.sh`、`scripts/demo.py`、`scripts/selftest_cache.py` 含改缝/一页复扫/迟到/空复扫请求 | ✅（沙箱无 Docker，见第四节） |
| 10 | 交付前核对改动，自测**查询结果与实际读框、换算次数**，写明已实现/已验证/待完成 | 28 项 pytest 全过；观测端点 + 57 项断言的缓存自测实测读框/还原/换算次数；本报告 | ✅ |

### 缓存四条命中路径（`app/cache.py`）

| 路径 | 触发条件 | SQLite 读框 | 还原 | 归页换算 |
|---|---|---|---|---|
| full hit | `state_version` 未变（含两接口互切） | 0 | 0 | 0（连装配视图按版本复用） |
| seam reassign | 仅改缝，OCR 页集合/页版本未变 | 0 | 0 | 全部框按新缝重算 |
| partial hit | 只回传/替换了部分页 | 仅变化页 | 仅变化页 | 仅变化页（未变页复用旧归页结果） |
| miss / oversize | 冷启动、被 LRU 淘汰、或框数超上限 | 整图 | 整图 | 整图（超上限不入缓存但完整出数） |

### 实测读框/换算数字（`scripts/selftest_cache.py`，单图 3→4→5 框剧情）

最终观测：`full_hits=4, partial_hits=3, seam_reassign_hits=1, misses=2,
sqlite_box_reads=7, restorations=7, conversions=9`。

- 冷启动整图读 3 框、还原 3、换算 3；同版本再查与切到待重识别接口均 0 读框 0 换算；
- 改缝后重查：读框 0、还原 0，2 个框按新缝各换算 1 次；
- 单页复扫（1 框）与迟到单页（1 框）：每次只读、还原、换算那 1 个框，其余复用；
- 对照：若不做归页结果复用，同剧情换算为 21 次；复用后降到 9 次。

---

## 二、改动清单

新增：

- `app/cache.py`：`BoxCache`（原图框缓存、可配置总上限、LRU、四条命中路径、
  `AssignmentReuse` 归页结果复用、自测计数）、`CacheApiError`、框还原自持实现；
- `tests/test_box_cache.py`：11 项缓存专项测试；
- `scripts/selftest_cache.py`：面向运行实例的缓存自测（纯标准库，57 项断言）。

修改：

- `app/service.py`：快照加载改为原图框口径并接入缓存；新增 `_assign_box`
  统一归页入口（复用/现场换算+计数）；`build_current_view` 消费原图框与归页复用表；
  两个查询入口共享 `db.box_cache`，full hit 复用装配视图；
- `app/db.py`：`Database` 挂载 `BoxCache`（构造参数 `box_cache_max`，默认读环境变量）；
- `app/main.py`：新增 3 个只读缓存观测端点与 `CacheApiError` 统一错误处理；
- `Dockerfile` / `docker-compose.yml`：新增 `OCR_BOX_CACHE_MAX_BOXES`（默认 50000，compose 可覆盖）；
- `tests/test_delivery_artifacts.py`：补缓存配置/模块/自测脚本交付断言；
- `README.md`、`docs/openapi.json`、`docs/example-current-pages.json`、`docs/self-test-*.log/txt`。

API 路径与既有响应/错误格式保持不变，仅新增 `/api/_internal/box-cache/*` 观测端点
（OpenAPI 由 9 路径增至 12 路径）。

---

## 三、实测结果（本沙箱真实执行，2026-12-06）

> 沙箱 Linux + Python 3.11.2，**无 Docker CLI/daemon**；系统 Python 无 pip/venv 模块，
> 用 `python -m venv --without-pip` + get-pip 在 `/tmp/venv` 引导出与
> `requirements.txt` 同版本的运行时（fastapi 0.115.6 / uvicorn 0.34 / pydantic 2.x /
> pytest 8.3.4 / httpx 0.28.1 / PyYAML）。

1. **pytest：28 passed**（基线 16 项零回归 + 缓存专项 11 项 + 交付物新增 1 项），
   日志 `docs/self-test-pytest.txt`。覆盖：full/partial/seam-reassign 命中、
   超上限完整出数不缓存、cap=0 关闭、LRU 淘汰、并发 8 写 8 读自洽、写入失败照旧供数、
   有/无缓存结果逐字段等价，以及基线全部坐标/事务/容错用例。
2. **真实 Uvicorn（命令同容器 CMD）端到端**：
   - `scripts/selftest_cache.py` → 退出码 0，**57 项断言全过**（`docs/self-test-cache.log`）；
   - `scripts/demo.py` → 退出码 0（基线 52 项断言全过，`docs/self-test-demo-py.log`）；
   - `scripts/demo.sh` → 退出码 0（18 请求状态码全符合，`docs/self-test-demo-sh.log`）。
3. **可配置上限实测**：另起实例 `OCR_BOX_CACHE_MAX_BOXES=2`，3 框图两次查询都完整返回
   3 框、`oversize_uncached=2、full_hits=0、sqlite_box_reads=6、conversions=6、cached_images=0`；
   `=0` 时 `enabled=false`、每次整图重读但结果完整。
4. **一致性**：缓存只在只读快照事务内读取且按 `state_version` 绑定，不产生任何写入；
   `docs/example-current-pages.json` 用最新实例重建，中间态（左 rescanned /
   右 initial_remapped `(70..320)` / 跨缝标题 pending）与文档一致。

复现命令：

```bash
# Docker（评审环境）
docker compose up --build -d
OCR_BOX_CACHE_MAX_BOXES=10000 docker compose up --build -d   # 覆盖上限示例
bash scripts/demo.sh
python scripts/selftest_cache.py                              # 宿主机有 python3
docker compose --profile demo up --build demo

# 本地 Python
pip install -r requirements-dev.txt
PYTHONPATH=. python -m pytest -q
python scripts/run_local.py &
python scripts/selftest_cache.py && python scripts/demo.py && bash scripts/demo.sh
```

---

## 四、环境限制（如实说明）

- **本沙箱没有 Docker**（无 `docker`/`docker-compose`/dockerd，无 sudo），
  未能实际执行 `docker compose build/up`。等价验证：镜像基础镜像与依赖版本同自测环境，
  容器 CMD 即我实跑的 `uvicorn app.main:app --host 0.0.0.0 --port 8000`，
  compose/Dockerfile 的缓存变量与结构由 `tests/test_delivery_artifacts.py` 强制核对。
- 缓存为**单进程内**加速；若未来多副本/多进程水平扩展，进程间缓存不共享，
  各自从 SQLite 冷启动（正确性不受影响，仅命中率下降）。SQLite 数据本身仍是唯一事实源。

## 五、待完成项 / 后续建议

1. 在具备 Docker 的环境执行一次 `docker compose up --build` 与
   `docker compose --profile demo up --build demo`，补齐容器侧实测。
2. 缓存观测端点 `/api/_internal/box-cache/*` 当前无鉴权（仅返回聚合计数、不返回业务数据）；
   生产暴露前建议加内网限制或鉴权。
3. 归页结果复用键为 `(ocr_page_id, seq)`，依赖页内 `seq` 在一页内稳定（schema 有
   `UNIQUE(ocr_page_id, seq)`）；若允许同页重复 seq，需要改为行级 id 键。
4. 后续可把缓存命中率/容量接入指标系统（Prometheus），并按实际框规模调优默认上限。
