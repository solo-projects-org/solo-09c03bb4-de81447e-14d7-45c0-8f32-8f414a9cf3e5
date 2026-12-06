"""API 规则、错误路径、写入失败供数、事务回滚与坐标边界测试。"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app import service
from app.db import Database
from app.main import create_app
from app.schemas import BoxIn, OcrResultIn


def test_health_and_root(client):
    assert client.get("/healthz").json()["status"] == "ok"
    root = client.get("/").json()
    assert root["service"] == "newspaper-seam-ocr"
    assert root["docs"] == "/docs"


def test_image_registration_conflict_and_range(client):
    body = {"image_id": "img-a", "width": 2000, "height": 1500, "seam_x": 1000}
    r = client.post("/api/images", json=body)
    assert r.status_code == 201
    # 重复登记
    assert client.post("/api/images", json=body).status_code == 409
    # 缝位越界
    r2 = client.post("/api/images", json={
        "image_id": "img-b", "width": 1000, "height": 800, "seam_x": 1000})
    assert r2.status_code == 422 and r2.json()["error"]["code"] == "SEAM_OUT_OF_RANGE"
    # 尺寸非法（pydantic）
    r3 = client.post("/api/images", json={
        "image_id": "img-c", "width": 0, "height": 800, "seam_x": 10})
    assert r3.status_code == 422


def test_seam_change_rules(client):
    client.post("/api/images", json={"image_id": "img-seam", "width": 1200, "height": 900, "seam_x": 600})
    # 未知图
    assert client.post("/api/images/nope/seam", json={"seam_x": 500}).status_code == 404
    # 越界
    r = client.post("/api/images/img-seam/seam", json={"seam_x": 1200})
    assert r.status_code == 422 and r.json()["error"]["code"] == "SEAM_OUT_OF_RANGE"
    # 与现行相同
    r = client.post("/api/images/img-seam/seam", json={"seam_x": 600})
    assert r.status_code == 422 and r.json()["error"]["code"] == "SEAM_SAME_AS_CURRENT"
    # 正常改一次
    assert client.post("/api/images/img-seam/seam", json={"seam_x": 590}).status_code == 200
    # 第二次拒绝
    r = client.post("/api/images/img-seam/seam", json={"seam_x": 580})
    assert r.status_code == 409 and r.json()["error"]["code"] == "SEAM_CHANGE_ALREADY_USED"
    detail = client.get("/api/images/img-seam").json()
    assert len(detail["seam_changes"]) == 1
    assert detail["image"]["seam_x"] == 590


def test_box_shape_validation(client):
    client.post("/api/images", json={"image_id": "img-box", "width": 1000, "height": 800, "seam_x": 500})
    client.post("/api/crop-versions", json={
        "crop_version": "cv-box", "image_id": "img-box", "seam_x": 500})
    bad = client.post("/api/ocr-results", json={
        "crop_version": "cv-box", "side": "left",
        "boxes": [{"x1": 100, "y1": 100, "x2": 100, "y2": 200}],
    })
    assert bad.status_code == 422  # x2 <= x1


def test_ocr_requires_geometry_for_unknown_crop(client):
    client.post("/api/images", json={"image_id": "img-g", "width": 1000, "height": 800, "seam_x": 500})
    r = client.post("/api/ocr-results", json={
        "crop_version": "cv-unknown", "side": "left", "text": "x", "boxes": []})
    assert r.status_code == 422 and r.json()["error"]["code"] == "CROP_GEOMETRY_REQUIRED"


def test_box_out_of_crop_rejected(client):
    client.post("/api/images", json={"image_id": "img-oob", "width": 1000, "height": 800, "seam_x": 500})
    client.post("/api/crop-versions", json={
        "crop_version": "cv-oob", "image_id": "img-oob", "seam_x": 500})
    # 左页裁宽 500，框 x2=501 越界
    r = client.post("/api/ocr-results", json={
        "crop_version": "cv-oob", "side": "left",
        "boxes": [{"x1": 400, "y1": 10, "x2": 501, "y2": 60}],
    })
    assert r.status_code == 422 and r.json()["error"]["code"] == "BOX_OUT_OF_CROP"
    # 右页裁宽 = 1000-500 = 500，页内 x2=500 恰好合法
    ok = client.post("/api/ocr-results", json={
        "crop_version": "cv-oob", "side": "right",
        "boxes": [{"x1": 0, "y1": 10, "x2": 500, "y2": 60}],
    })
    assert ok.status_code == 201, ok.text


def test_same_crop_side_redelivery_replaces(client):
    client.post("/api/images", json={"image_id": "img-red", "width": 1000, "height": 800, "seam_x": 500})
    cr = client.post("/api/crop-versions", json={
        "crop_version": "cv-red", "image_id": "img-red", "seam_x": 500, "kind": "initial"})
    assert cr.status_code in (200, 201), cr.text
    payload = {"crop_version": "cv-red", "side": "left", "text": "第一版",
               "boxes": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}]}
    assert client.post("/api/ocr-results", json=payload).status_code == 201
    payload["text"] = "第二版整页"
    payload["boxes"] = [{"x1": 3, "y1": 3, "x2": 9, "y2": 9}]
    r = client.post("/api/ocr-results", json=payload)
    assert r.status_code == 201 and r.json()["replaced_existing_page"] is True
    pages = client.get("/api/ocr-results", params={"crop_version": "cv-red"}).json()["ocr_pages"]
    assert len(pages) == 1
    assert pages[0]["text"] == "第二版整页"
    assert len(pages[0]["boxes"]) == 1
    assert (pages[0]["boxes"][0]["x1"], pages[0]["boxes"][0]["x2"]) == (3, 9)


def test_write_failure_still_serves_committed_data(tmp_path, monkeypatch):
    """写入路径整体失败时，查询仍照常返回已提交数据（写入失败照旧供数）。"""
    app = create_app(tmp_path / "resilience.db")
    with TestClient(app, raise_server_exceptions=False) as client:
        iid = "img-resilient"
        assert client.post("/api/images", json={
            "image_id": iid, "width": 1000, "height": 800, "seam_x": 500}).status_code == 201

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated write failure")

        monkeypatch.setattr(service, "ingest_ocr", _boom)
        r = client.post("/api/ocr-results", json={
            "crop_version": "cv-bad", "side": "left", "text": "x", "boxes": []})
        assert r.status_code == 500

        # 读取路径不依赖任何写入，已提交的登记数据照常供数
        g = client.get(f"/api/images/{iid}/current-pages")
        assert g.status_code == 200, g.text
        assert g.json()["image"]["seam_x"] == 500
        assert client.get("/api/images").json()["count"] == 1


def test_write_transaction_rolls_back_on_error(tmp_path):
    db = Database(tmp_path / "rollback.db")
    with pytest.raises(RuntimeError):
        with db.write_tx() as conn:
            conn.execute(
                "INSERT INTO images(image_id, width, height, initial_seam_x, seam_x, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("img-rollback", 100, 100, 50, 50, "t", "t"),
            )
            raise RuntimeError("mid-write failure")
    with db.read_tx() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM images").fetchone()["c"]
        version = db.current_state_version(conn)
    assert count == 0
    assert version == 0


def test_concurrent_ingest_and_query(tmp_path):
    db = Database(tmp_path / "concurrent.db")
    service.register_image(db, service.ImageCreate(
        image_id="img-conc", width=2000, height=1000, seam_x=1000))
    errors: list[Exception] = []

    def writer(i: int) -> None:
        try:
            service.ingest_ocr(db, OcrResultIn(
                crop_version=f"cv-conc-{i}", side="left", text=f"t{i}",
                boxes=[BoxIn(x1=0, y1=0, x2=10 + i, y2=20)],
                image_id="img-conc", crop_seam_x=1000, kind="initial",
            ))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            view = service.get_current_pages(db, "img-conc")
            assert view["image_id"] == "img-conc"
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    readers = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads + readers:
        t.start()
    for t in threads + readers:
        t.join(timeout=30)
    assert errors == [], errors
    detail = service.get_image_detail(db, "img-conc")
    assert len(detail["crop_versions"]) == 6


def test_coordinate_boundary_semantics():
    s = 100
    # 框右边恰好落缝 -> 左页
    bucket, cur = service.assign_and_convert(
        {"x1": 80, "y1": 0, "x2": 100, "y2": 10}, s)
    assert bucket == "left" and cur["x2"] == 100
    # 框左边恰好落缝 -> 右页，换算后 x1=0
    bucket, cur = service.assign_and_convert(
        {"x1": 100, "y1": 0, "x2": 140, "y2": 10}, s)
    assert bucket == "right" and cur == {"x1": 0, "y1": 0, "x2": 40, "y2": 10}
    # 严格跨越 -> cross
    bucket, cur = service.assign_and_convert(
        {"x1": 99, "y1": 0, "x2": 101, "y2": 10}, s)
    assert bucket == "cross" and cur is None
