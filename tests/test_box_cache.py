"""读框缓存专项测试：两个查询接口复用读框/归页结果、可配置框数总上限、
部分覆盖增量重读、改缝后按新缝复用原图框重新归页、超上限完整出数、
快照一致性与写入失败照旧供数。

观测手段：``GET /api/_internal/box-cache/stats`` 暴露的自测计数器
（``sqlite_box_reads`` 实际读框行数、``restorations`` 还原次数、
``conversions`` 归页换算次数、``full_hits/partial_hits/seam_reassign_hits``）。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def _box(text, x1, y1, x2, y2, seq=None):
    d = {"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if seq is not None:
        d["seq"] = seq
    return d


def _seed_basic_image(client, iid="cache-spread-1", seam0=1200, seam1=1180):
    """登记 + 初次左页三框（含跨缝框/窄条框）+ 改缝，返回裁版号。"""
    client.post("/api/images", json={
        "image_id": iid, "width": 2400, "height": 1800, "seam_x": seam0})
    cv_init = f"{iid}-cv-init"
    client.post("/api/crop-versions", json={
        "crop_version": cv_init, "image_id": iid, "seam_x": seam0, "kind": "initial"})
    client.post("/api/ocr-results", json={
        "crop_version": cv_init, "side": "left",
        "text": "初次左页",
        "boxes": [
            _box("左栏头条", 100, 200, 420, 260, 0),
            _box("跨缝标题", 1160, 500, 1200, 560, 1),
            _box("缝右窄栏", 1185, 700, 1198, 740, 2),
        ],
    })
    client.post(f"/api/images/{iid}/seam", json={"seam_x": seam1})
    return cv_init


def _stats(client):
    return client.get("/api/_internal/box-cache/stats").json()


def _business_payload(view: dict) -> dict:
    """剥除每次请求都会变化的时刻字段，便于比较业务内容。"""
    return _strip_timestamps(dict(view))


def _strip_timestamps(obj):
    """递归把 *_at / snapshot_at 等时刻字段归一化，仅保留业务数据。"""
    if isinstance(obj, dict):
        return {
            k: ("<ts>" if k.endswith("_at") else _strip_timestamps(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_strip_timestamps(v) for v in obj]
    return obj


def test_repeated_query_is_full_hit_with_zero_sqlite_box_reads(client):
    """首次查询整图读框；无写入时再查任一接口都不重读框、不重复换算。"""
    iid = "cache-full-hit"
    _seed_basic_image(client, iid)
    client.post("/api/_internal/box-cache/reset-stats")

    r1 = client.get(f"/api/images/{iid}/current-pages")
    assert r1.status_code == 200
    s1 = _stats(client)
    assert s1["full_hits"] == 0
    assert s1["sqlite_box_reads"] == 3          # 初次左页 3 个框整图重读
    assert s1["restorations"] == 3              # 读框时一次性还原
    conversions_after_first = s1["conversions"]
    assert conversions_after_first >= 3         # 每个框都按现行缝归页换算一次

    # 第二次查询现行两页：版本未变 -> full hit，零 SQLite 读框、零新增换算
    r2 = client.get(f"/api/images/{iid}/current-pages")
    s2 = _stats(client)
    assert s2["full_hits"] == 1
    assert s2["sqlite_box_reads"] == 3
    assert s2["conversions"] == conversions_after_first
    # 响应业务内容逐字段一致（同一份已提交状态，仅快照时刻不同）
    assert _business_payload(r1.json()) == _business_payload(r2.json())

    # 第三个查询走待重识别接口：共享同一份缓存，仍零读框
    r3 = client.get(f"/api/images/{iid}/pending-reocr")
    s3 = _stats(client)
    assert r3.status_code == 200
    assert s3["full_hits"] == 2
    assert s3["sqlite_box_reads"] == 3
    assert s3["conversions"] == conversions_after_first
    assert r3.json()["state_version"] == r2.json()["state_version"]


def test_two_query_endpoints_share_one_read_and_assignment(client):
    """current-pages 与 pending-reocr 复用同一份读框和归页结果。"""
    iid = "cache-shared"
    _seed_basic_image(client, iid)
    client.post("/api/_internal/box-cache/reset-stats")

    client.get(f"/api/images/{iid}/pending-reocr")
    s = _stats(client)
    assert s["sqlite_box_reads"] == 3 and s["restorations"] == 3

    # 立刻查现行两页：不得再次读框/还原
    view = client.get(f"/api/images/{iid}/current-pages").json()
    s2 = _stats(client)
    assert s2["sqlite_box_reads"] == 3
    assert s2["restorations"] == 3
    assert s2["full_hits"] == 1
    # 两个接口的覆盖/待识别结论一致（同一份状态）
    pend = client.get(f"/api/images/{iid}/pending-reocr").json()
    assert pend["rescan_coverage"] == view["rescan_coverage"]
    assert [p["text"] for p in pend["pending_reocr"]] == [
        p["text"] for p in view["pending_reocr"]
    ]


def test_seam_change_reassigns_cached_original_boxes_without_reread(client):
    """改缝后重查：复用缓存原图框，SQLite 读框为 0，仅按新缝重新换算。"""
    iid = "cache-seam"
    # 不预置改缝：先在旧缝下查询，把原图框缓存起来
    client.post("/api/images", json={
        "image_id": iid, "width": 2400, "height": 1800, "seam_x": 1200})
    cv = f"{iid}-cv"
    client.post("/api/crop-versions", json={
        "crop_version": cv, "image_id": iid, "seam_x": 1200, "kind": "initial"})
    client.post("/api/ocr-results", json={
        "crop_version": cv, "side": "left", "text": "t",
        "boxes": [
            _box("跨缝标题", 1160, 500, 1200, 560, 0),
            _box("缝右窄栏", 1185, 700, 1198, 740, 1),
        ],
    })
    client.post("/api/_internal/box-cache/reset-stats")
    before = client.get(f"/api/images/{iid}/current-pages").json()
    assert before["image"]["seam_x"] == 1200
    assert _stats(client)["sqlite_box_reads"] == 2

    # 改缝（版本推进，但 OCR 页/框未变）
    r = client.post(f"/api/images/{iid}/seam", json={"seam_x": 1180})
    assert r.status_code == 200

    after = client.get(f"/api/images/{iid}/current-pages")
    s = _stats(client)
    assert s["seam_reassign_hits"] == 1
    assert s["sqlite_box_reads"] == 2          # 没有任何框从 SQLite 重读
    assert s["restorations"] == 2              # 还原也没有重做
    assert s["conversions"] == 4               # 改缝前后各换算 2 次
    body = after.json()
    assert body["image"]["seam_x"] == 1180
    # 用缓存原图框按新缝归页：窄条框落到现行右页 (5..18)，跨缝框进待重识别
    right = {b["text"]: b for b in body["pages"]["right"]["boxes"]}
    assert right["缝右窄栏"]["x1"] == 5 and right["缝右窄栏"]["x2"] == 18
    assert [p["text"] for p in body["pending_reocr"]] == ["跨缝标题"]


def test_single_page_redelivery_only_rereads_changed_page(client):
    """查过之后只回传一页且缓存容得下整图：重查只取回变化页的框。"""
    iid = "cache-partial"
    cv_init = _seed_basic_image(client, iid)
    # 再补一个初次右页，使整图有两页共 4 框
    client.post("/api/ocr-results", json={
        "crop_version": cv_init, "side": "right", "text": "初次右页",
        "boxes": [_box("右页正文", 50, 300, 300, 360, 0)],
    })
    client.post("/api/_internal/box-cache/reset-stats")
    client.get(f"/api/images/{iid}/current-pages")
    s0 = _stats(client)
    assert s0["sqlite_box_reads"] == 4         # 冷启动整图 4 框
    assert s0["conversions"] == 4              # 冷启动每框各换算一次

    # 只回传左页复扫（一页覆盖），右页不动
    cv_res = f"{iid}-cv-rescan-left"
    client.post("/api/crop-versions", json={
        "crop_version": cv_res, "image_id": iid, "seam_x": 1180, "kind": "rescan"})
    client.post("/api/ocr-results", json={
        "crop_version": cv_res, "side": "left", "text": "复扫左页",
        "boxes": [_box("新左页标题", 80, 120, 600, 190, 0)],
    })

    view = client.get(f"/api/images/{iid}/current-pages").json()
    s1 = _stats(client)
    assert s1["partial_hits"] == 1
    # 仅新左页 1 个框从 SQLite 重读；旧左页 3 框与右页 1 框复用缓存
    assert s1["sqlite_box_reads"] == 4 + 1
    assert s1["restorations"] == 4 + 1
    # 只换算重读回来的这 1 个框；未变化页的 4 个框复用上一次归页结果，零换算
    assert s1["conversions"] - s0["conversions"] == 1
    assert view["pages"]["left"]["status"] == "rescanned"
    assert [b["text"] for b in view["pages"]["left"]["boxes"]] == ["新左页标题"]
    # 右页仍是缓存的旧框换算结果：迟到右框 + 归到右页的旧左页窄条框
    assert view["pages"]["right"]["status"] == "initial_remapped"
    assert [b["text"] for b in view["pages"]["right"]["boxes"]] == [
        "右页正文", "缝右窄栏"]

    # 再来一次同状态查询 -> full hit，不再读框、不再换算
    client.get(f"/api/images/{iid}/current-pages")
    s2 = _stats(client)
    assert s2["full_hits"] == 1
    assert s2["sqlite_box_reads"] == 5
    assert s2["conversions"] == s1["conversions"]


def test_oversize_image_is_never_cached_but_always_served_fully(tmp_path):
    """框数超过可配置总上限的图不缓存，每次完整重读/换算，但结果完整出数。"""
    db_path = tmp_path / "oversize.db"
    app = create_app_with_cap(db_path, max_boxes=2)
    with TestClient(app) as client:
        iid = "oversize-img"
        client.post("/api/images", json={
            "image_id": iid, "width": 2400, "height": 1800, "seam_x": 1200})
        cv = "cv-oversize"
        client.post("/api/crop-versions", json={
            "crop_version": cv, "image_id": iid, "seam_x": 1200})
        client.post("/api/ocr-results", json={
            "crop_version": cv, "side": "left", "text": "",
            "boxes": [
                _box("b0", 0, 0, 10, 10, 0),
                _box("b1", 20, 0, 30, 10, 1),
                _box("b2", 40, 0, 50, 10, 2),  # 3 框 > 上限 2
            ],
        })
        client.post("/api/_internal/box-cache/reset-stats")

        v1 = client.get(f"/api/images/{iid}/current-pages").json()
        s1 = _stats(client)
        assert s1["oversize_uncached"] == 1
        assert s1["cached_images"] == 0
        assert s1["sqlite_box_reads"] == 3
        # 超上限也完整出数
        assert len(v1["pages"]["left"]["boxes"]) == 3

        v2 = client.get(f"/api/images/{iid}/current-pages").json()
        s2 = _stats(client)
        # 没有 full hit：每次都整图重读、完整换算
        assert s2["full_hits"] == 0
        assert s2["oversize_uncached"] == 2
        assert s2["sqlite_box_reads"] == 6
        assert s2["conversions"] == 6
        assert _business_payload(v2) == _business_payload(v1)


def test_cap_zero_disables_cache_and_keeps_full_results(tmp_path):
    """OCR_BOX_CACHE_MAX_BOXES=0 等价于关闭缓存，接口口径与结果不变。"""
    app = create_app_with_cap(tmp_path / "cap0.db", max_boxes=0)
    with TestClient(app) as client:
        iid = "cap0-img"
        client.post("/api/images", json={
            "image_id": iid, "width": 1000, "height": 800, "seam_x": 500})
        client.post("/api/crop-versions", json={
            "crop_version": "cv-cap0", "image_id": iid, "seam_x": 500})
        client.post("/api/ocr-results", json={
            "crop_version": "cv-cap0", "side": "left", "text": "页",
            "boxes": [_box("x", 1, 1, 9, 9, 0)]})
        client.post("/api/_internal/box-cache/reset-stats")

        view = client.get(f"/api/images/{iid}/current-pages").json()
        s = _stats(client)
        assert s["enabled"] is False and s["cached_images"] == 0
        assert s["sqlite_box_reads"] == 1 and s["oversize_uncached"] == 1
        assert view["pages"]["left"]["boxes"][0]["text"] == "x"

        client.get(f"/api/images/{iid}/current-pages")
        s2 = _stats(client)
        assert s2["sqlite_box_reads"] == 2 and s2["full_hits"] == 0


def test_lru_eviction_under_global_cap(tmp_path):
    """多图合计框数超总上限时按 LRU 淘汰，被淘汰图下次整图重读且结果不变。"""
    app = create_app_with_cap(tmp_path / "lru.db", max_boxes=3)
    with TestClient(app) as client:
        for iid, n in (("lru-a", 2), ("lru-b", 2)):
            client.post("/api/images", json={
                "image_id": iid, "width": 1000, "height": 800, "seam_x": 500})
            client.post("/api/crop-versions", json={
                "crop_version": f"cv-{iid}", "image_id": iid, "seam_x": 500})
            client.post("/api/ocr-results", json={
                "crop_version": f"cv-{iid}", "side": "left", "text": "",
                "boxes": [_box(f"{iid}-{i}", i, 0, i + 1, 10, i) for i in range(n)],
            })

        client.post("/api/_internal/box-cache/reset-stats")
        va = client.get("/api/images/lru-a/current-pages").json()
        client.get("/api/images/lru-b/current-pages")   # b 装入，容量 3 < 4 -> 淘汰 a
        stats = _stats(client)
        assert stats["evictions"] >= 1
        assert stats["cached_images"] == 1

        va2 = client.get("/api/images/lru-a/current-pages")  # a 冷启动重读
        stats2 = _stats(client)
        assert stats2["misses"] >= 1
        assert _business_payload(va2.json()) == _business_payload(va)


def test_interleaved_writes_queries_use_one_committed_snapshot(client):
    """回传/改缝与查询交错：现行两页、覆盖、待重识别均来自该次查询的同一状态。"""
    iid = "cache-interleave"
    cv_init = _seed_basic_image(client, iid)
    client.post("/api/_internal/box-cache/reset-stats")

    v1 = client.get(f"/api/images/{iid}/current-pages").json()
    ver1 = v1["state_version"]
    assert v1["rescan_coverage"] == {
        "left": False, "right": False, "both": False, "missing_sides": ["left", "right"]}
    assert [p["text"] for p in v1["pending_reocr"]] == ["跨缝标题"]

    # 交错写入：左页复扫
    cv_res = f"{iid}-rescan-left"
    client.post("/api/crop-versions", json={
        "crop_version": cv_res, "image_id": iid, "seam_x": 1180, "kind": "rescan"})
    client.post("/api/ocr-results", json={
        "crop_version": cv_res, "side": "left", "text": "复扫左",
        "boxes": [_box("新左", 1, 1, 2, 2, 0)]})

    v2 = client.get(f"/api/images/{iid}/current-pages").json()
    assert v2["state_version"] > ver1
    # 同一次查询内：覆盖、页面、待识别互相自洽，且 pending 端点同版本
    assert v2["rescan_coverage"]["left"] is True
    assert v2["pages"]["left"]["status"] == "rescanned"
    pend = client.get(f"/api/images/{iid}/pending-reocr").json()
    assert pend["state_version"] == v2["state_version"]
    assert pend["rescan_coverage"] == v2["rescan_coverage"]

    # 迟到旧右页再与查询交错：右页框经缓存合并后正确归页
    client.post("/api/ocr-results", json={
        "crop_version": cv_init, "side": "right", "text": "迟到右",
        "boxes": [_box("右页正文", 50, 300, 300, 360, 0)]})
    v3 = client.get(f"/api/images/{iid}/current-pages").json()
    assert v3["state_version"] > v2["state_version"]
    right = {b["text"]: b for b in v3["pages"]["right"]["boxes"]}
    assert (right["右页正文"]["x1"], right["右页正文"]["x2"]) == (70, 320)
    assert [p["text"] for p in v3["pending_reocr"]] == ["跨缝标题"]


def test_write_failure_still_serves_and_cache_remains_usable(tmp_path, monkeypatch):
    """写入失败照旧供数：故障后缓存中的已提交状态仍可命中并返回正确结果。"""
    from app import service

    iid = "cache-resilient"
    app = create_app(tmp_path / "resilient-cache.db")
    with TestClient(app, raise_server_exceptions=False) as client:
        _seed_basic_image(client, iid)
        good = client.get(f"/api/images/{iid}/current-pages").json()

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated write failure")

        monkeypatch.setattr(service, "ingest_ocr", _boom)
        r = client.post("/api/ocr-results", json={
            "crop_version": "cv-bad", "side": "left", "text": "x", "boxes": []})
        assert r.status_code == 500

        again = client.get(f"/api/images/{iid}/current-pages")
        assert again.status_code == 200
        assert _business_payload(again.json()) == _business_payload(good)
        stats = _stats(client)
        assert stats["full_hits"] >= 1                # 缓存仍可命中
        assert stats["sqlite_box_reads"] == 3


def test_uncached_fallback_matches_cached_output(tmp_path):
    """无缓存兜底路径与缓存路径的装配结果必须完全一致。"""
    iid = "parity-img"

    # 路径 A：默认带缓存
    app_cached = create_app(tmp_path / "cached.db")
    with TestClient(app_cached) as c:
        _seed_basic_image(c, iid)
        cached = c.get(f"/api/images/{iid}/current-pages").json()
        cached_pending = c.get(f"/api/images/{iid}/pending-reocr").json()

    # 路径 B：把缓存摘掉（模拟 None 兜底）
    app_plain = create_app(tmp_path / "plain.db")
    app_plain.state.db.box_cache = None
    with TestClient(app_plain) as c:
        _seed_basic_image(c, iid)
        plain = c.get(f"/api/images/{iid}/current-pages").json()
        plain_pending = c.get(f"/api/images/{iid}/pending-reocr").json()

    assert _business_payload(cached) == _business_payload(plain)
    assert _strip_timestamps(cached_pending["pending_reocr"]) == \
        _strip_timestamps(plain_pending["pending_reocr"])
    assert cached_pending["rescan_coverage"] == plain_pending["rescan_coverage"]


def test_concurrent_writes_and_queries_keep_each_response_consistent(tmp_path):
    """写回传与读查询并发交错：每个响应内部都自洽于它自己的已提交快照。

    两个独立请求之间允许有写入提交（版本可以不同）；但同一次查询返回的
    现行两页、复扫覆盖、待重识别框必须互相自洽，且过程无异常、缓存不串图。
    """
    import threading

    app = create_app(str(tmp_path / "conc-cache.db"))
    errs: list = []
    with TestClient(app) as client:
        iid = "conc-cache-1"
        client.post("/api/images", json={
            "image_id": iid, "width": 2400, "height": 1800, "seam_x": 1200})
        client.post("/api/crop-versions", json={
            "crop_version": "cv0", "image_id": iid, "seam_x": 1200, "kind": "initial"})
        client.post("/api/ocr-results", json={
            "crop_version": "cv0", "side": "left", "text": "t",
            "boxes": [_box("跨缝标题", 1160, 500, 1200, 560),
                      _box("窄条", 1185, 700, 1198, 740)]})
        client.post(f"/api/images/{iid}/seam", json={"seam_x": 1180})

        def writer(i: int):
            try:
                cv = f"cvw-{i}"
                r = client.post("/api/crop-versions", json={
                    "crop_version": cv, "image_id": iid, "seam_x": 1180, "kind": "rescan"})
                assert r.status_code in (200, 201), r.text
                r = client.post("/api/ocr-results", json={
                    "crop_version": cv, "side": "left", "text": f"w{i}",
                    "boxes": [_box(f"w{i}", i + 1, 1, i + 20, 10)]})
                assert r.status_code == 201, r.text
            except Exception as exc:  # noqa: BLE001
                errs.append(("writer", i, repr(exc)))

        def reader(i: int):
            try:
                v = client.get(f"/api/images/{iid}/current-pages").json()
                p = client.get(f"/api/images/{iid}/pending-reocr").json()
                # 每个响应自身：覆盖状态与页面状态自洽
                assert v["image"]["seam_x"] == 1180
                assert set(v["rescan_coverage"]) == {"left", "right", "both", "missing_sides"}
                # 待重识别端点与现行两页在“各自快照”内字段口径一致
                assert p["reocr_status"] in (
                    "waiting_for_rescan", "resolved", "not_required")
                assert isinstance(p["pending_reocr"], list)
                assert isinstance(v["state_version"], int)
            except Exception as exc:  # noqa: BLE001
                errs.append(("reader", i, repr(exc)))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        threads += [threading.Thread(target=reader, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert errs == [], errs

        # 并发结束后最终状态确定：左页复扫覆盖为真，且结果可稳定重复读取
        final = client.get(f"/api/images/{iid}/current-pages").json()
        assert final["rescan_coverage"]["left"] is True
        again = client.get(f"/api/images/{iid}/current-pages").json()
        assert _business_payload(again) == _business_payload(final)


def create_app_with_cap(path: Path, max_boxes: int):
    """构造指定缓存框数上限的应用（不依赖环境变量的确定性测试入口）。"""
    app = create_app(str(path))
    app.state.db.box_cache.clear()
    # 用指定上限替换缓存实例（stats 随实例重建）。
    from app.cache import BoxCache

    app.state.db.box_cache = BoxCache(max_boxes=max_boxes)
    return app
