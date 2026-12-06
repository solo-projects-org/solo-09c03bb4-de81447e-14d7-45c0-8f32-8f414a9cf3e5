"""FastAPI 入口：对开旧报页缝登记 / OCR 回传留存 / 现行两页查询。

启动（本地，先 `pip install -r requirements.txt`）：
    DB_PATH=data/newspaper.db uvicorn app.main:app --host 0.0.0.0 --port 8000
或直接 ``python scripts/run_local.py``。

容器：``docker compose up --build``（见 docker-compose.yml）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__, service
from .cache import CacheApiError
from .db import Database
from .schemas import CropVersionCreate, ImageCreate, OcrResultIn, SeamChangeIn


def create_app(db_path: str | Path | None = None) -> FastAPI:
    """应用工厂；测试可传入临时 SQLite 路径。"""
    resolved = db_path or os.environ.get("DB_PATH", "data/newspaper.db")
    db = Database(resolved)

    app = FastAPI(
        title="对开旧报 · 页缝登记与 OCR 归页服务",
        description=(
            "登记对开旧报原图尺寸与竖直页缝（每张图可改缝一次）；"
            "按裁页版号 + 左右页接收整页文字与页内像素框并以 SQLite 留存；"
            "查询现行两页时执行 框→原图→现行缝归页→页内换算，"
            "复扫整页替换（空结果也算），跨缝旧框单列待重识别直到两页复扫到齐；"
            "一次查询只读取同一份已提交快照。"
        ),
        version=__version__,
    )
    app.state.db = db
    app.state.db_path = db.path

    @app.exception_handler(service.ApiError)
    async def _api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(CacheApiError)
    async def _cache_api_error_handler(_: Request, exc: CacheApiError) -> JSONResponse:
        # 缓存读快照抛出的领域异常与 service.ApiError 同构，返回统一错误体。
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.get("/", tags=["meta"], summary="服务信息")
    def root() -> dict[str, Any]:
        return {
            "service": "newspaper-seam-ocr",
            "version": __version__,
            "docs": "/docs",
            "health": "/healthz",
            "demo": "scripts/demo.py / scripts/demo.sh",
        }

    @app.get("/healthz", tags=["meta"], summary="健康检查")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "newspaper-seam-ocr", "version": __version__}

    # ---------------- 读框缓存观测（只读，不触碰 SQLite 写入） ----------------

    @app.get(
        "/api/_internal/box-cache/stats",
        tags=["读框缓存"],
        summary="OCR 框读缓存的命中/读框/换算计数与容量观测",
    )
    def box_cache_stats() -> dict[str, Any]:
        return app.state.db.box_cache.snapshot_stats()

    @app.post(
        "/api/_internal/box-cache/reset-stats",
        tags=["读框缓存"],
        summary="清零缓存自测计数器（不清除已缓存框）",
    )
    def box_cache_reset_stats() -> dict[str, Any]:
        return app.state.db.box_cache.reset_stats()

    @app.post(
        "/api/_internal/box-cache/clear",
        tags=["读框缓存"],
        summary="清空读框缓存（下一次查询整图重读）",
    )
    def box_cache_clear() -> dict[str, Any]:
        app.state.db.box_cache.clear()
        return {"cleared": True, "stats": app.state.db.box_cache.snapshot_stats()}

    # ---------------- 原图与页缝 ----------------

    @app.post(
        "/api/images",
        status_code=201,
        tags=["原图与页缝"],
        summary="登记原图尺寸和竖直页缝",
    )
    def create_image(payload: ImageCreate) -> dict[str, Any]:
        return service.register_image(app.state.db, payload)

    @app.get("/api/images", tags=["原图与页缝"], summary="列出已登记原图")
    def list_images() -> dict[str, Any]:
        return service.list_images(app.state.db)

    @app.get("/api/images/{image_id}", tags=["原图与页缝"], summary="原图详情（改缝记录/裁版/OCR 页）")
    def get_image(image_id: str) -> dict[str, Any]:
        return service.get_image_detail(app.state.db, image_id)

    @app.post(
        "/api/images/{image_id}/seam",
        tags=["原图与页缝"],
        summary="档案员改缝（每张图仅可改一次）",
    )
    def change_seam(image_id: str, payload: SeamChangeIn) -> dict[str, Any]:
        return service.change_seam(app.state.db, image_id, payload)

    @app.get(
        "/api/images/{image_id}/current-pages",
        tags=["现行两页查询"],
        summary="查询现行左右两页（快照装配 + 坐标流水线）",
    )
    def current_pages(image_id: str) -> dict[str, Any]:
        return service.get_current_pages(app.state.db, image_id)

    @app.get(
        "/api/images/{image_id}/pending-reocr",
        tags=["现行两页查询"],
        summary="跨缝旧框待重识别队列",
    )
    def pending_reocr(image_id: str) -> dict[str, Any]:
        return service.get_pending_reocr(app.state.db, image_id)

    # ---------------- 裁页版号与 OCR 回传 ----------------

    @app.post(
        "/api/crop-versions",
        tags=["裁页版号与OCR"],
        summary="登记裁页版号及其切页缝位（重复且一致时幂等返回 200）",
    )
    def create_crop_version(payload: CropVersionCreate) -> JSONResponse:
        result = service.register_crop_version(app.state.db, payload)
        status_code = 201 if result["created"] else 200
        return JSONResponse(status_code=status_code, content=result)

    @app.post(
        "/api/ocr-results",
        status_code=201,
        tags=["裁页版号与OCR"],
        summary="按裁页版号和左右页接收整页文字与页内像素框",
    )
    def submit_ocr(payload: OcrResultIn) -> dict[str, Any]:
        return service.ingest_ocr(app.state.db, payload)

    @app.get("/api/ocr-results", tags=["裁页版号与OCR"], summary="留存的 OCR 页（含框）")
    def list_ocr(image_id: str | None = None, crop_version: str | None = None) -> dict[str, Any]:
        return service.list_ocr_results(app.state.db, image_id, crop_version)

    return app


# 模块级 app，供 `uvicorn app.main:app` 与 Docker CMD 使用。
app = create_app()
