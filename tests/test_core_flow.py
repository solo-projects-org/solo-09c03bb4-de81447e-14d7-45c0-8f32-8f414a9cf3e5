"""关键流程端到端测试：改缝一次、一页复扫替换、迟到旧结果、
框还原→现行缝归页→坐标换算、跨缝旧框单列直到两页复扫到齐、空复扫也算。"""

from __future__ import annotations

import pytest

from app import service
from app.schemas import OcrResultIn


IMG = "flow-spread-1"
W, H = 2400, 1800
S0, S1 = 1200, 1180
CV_INIT = "cv-init-flow"
CV_RES_L = "cv-rescan-left-flow"
CV_RES_R = "cv-rescan-right-flow"


def _register_image(client):
    r = client.post("/api/images", json={
        "image_id": IMG, "width": W, "height": H, "seam_x": S0,
        "title": "对开旧报·核心流程",
    })
    assert r.status_code == 201, r.text
    return r.json()


def _register_crop(client, cv, seam, kind):
    r = client.post("/api/crop-versions", json={
        "crop_version": cv, "image_id": IMG, "seam_x": seam, "kind": kind,
    })
    assert r.status_code in (200, 201), r.text
    return r.json()


def _submit(client, cv, side, text="", boxes=None):
    r = client.post("/api/ocr-results", json={
        "crop_version": cv, "side": side, "text": text, "boxes": boxes or [],
    })
    assert r.status_code == 201, r.text
    return r.json()


def _box(text, x1, y1, x2, y2, seq=None):
    d = {"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if seq is not None:
        d["seq"] = seq
    return d


def test_full_seam_change_rescan_late_old_and_pending_queue(client):
    # 1) 登记原图尺寸与初始缝
    _register_image(client)

    # 2) 登记初次裁版（旧缝 1200），先到左页初次 OCR：
    #    A 干净左框；C 跨新缝的框；B 落在新缝右侧窄条的旧左框。
    _register_crop(client, CV_INIT, S0, "initial")
    _submit(client, CV_INIT, "left", text="初次左页整版文字", boxes=[
        _box("左栏头条", 100, 200, 420, 260, seq=0),
        _box("跨缝标题", 1160, 500, 1200, 560, seq=1),
        _box("缝右窄栏", 1185, 700, 1198, 740, seq=2),
    ])

    # 3) 档案员改缝 1200 -> 1180（仅一次）
    r = client.post(f"/api/images/{IMG}/seam", json={"seam_x": S1, "reason": "档案员复核页缝"})
    assert r.status_code == 200, r.text
    assert r.json()["seam_change"]["from_seam_x"] == S0
    assert r.json()["seam_change"]["to_seam_x"] == S1

    # 第二次改缝必须被拒
    r2 = client.post(f"/api/images/{IMG}/seam", json={"seam_x": 1190})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "SEAM_CHANGE_ALREADY_USED"

    # 4) 一页复扫：左页按新缝 1180 裁版回传，整页替换
    _register_crop(client, CV_RES_L, S1, "rescan")
    _submit(client, CV_RES_L, "left", text="复扫左页整版文字\n新左页标题", boxes=[
        _box("新左页标题", 80, 120, 600, 190, seq=0),
        _box("新左页正文", 80, 220, 1100, 400, seq=1),
    ])

    # 5) 旧结果迟到：初次裁版的右页 OCR 在改缝、左页复扫之后才到达
    _submit(client, CV_INIT, "right", text="初次右页整版文字", boxes=[
        _box("右页正文", 50, 300, 300, 360, seq=0),
    ])

    # 6) 查询现行两页（同一快照）
    g = client.get(f"/api/images/{IMG}/current-pages")
    assert g.status_code == 200, g.text
    view = g.json()
    assert view["image"]["seam_x"] == S1
    assert view["image"]["initial_seam_x"] == S0
    assert view["image"]["seam_changed"] is True
    state_version = view["state_version"]
    assert isinstance(state_version, int) and state_version >= 5

    cov = view["rescan_coverage"]
    assert cov == {"left": True, "right": False, "both": False, "missing_sides": ["right"]}

    left = view["pages"]["left"]
    assert left["status"] == "rescanned"
    assert left["whole_page_replaced"] is True
    assert left["crop_version"] == CV_RES_L
    assert left["text"].startswith("复扫左页整版文字")
    assert [b["text"] for b in left["boxes"]] == ["新左页标题", "新左页正文"]
    # 复扫框已是现行左页坐标，统一流水线后坐标恒等
    assert (left["boxes"][0]["x1"], left["boxes"][0]["y1"],
            left["boxes"][0]["x2"], left["boxes"][0]["y2"]) == (80, 120, 600, 190)
    assert left["boxes"][0]["restored_original_box"] == {"x1": 80, "y1": 120, "x2": 600, "y2": 190}
    # 整页替换：初次左框不得残留
    assert all(b["text"] not in ("左栏头条", "跨缝标题", "缝右窄栏") for b in left["boxes"])

    right = view["pages"]["right"]
    assert right["status"] == "initial_remapped"
    assert right["rescan_received"] is False
    assert right["contributing_crop_versions"] == [CV_INIT]
    by_text = {b["text"]: b for b in right["boxes"]}
    # 迟到的旧右框：页内 (50..300) + 旧缝 1200 还原 -> 原图 (1250..1500)
    # 再按新缝 1180 换算 -> 现行右页 (70..320)
    d = by_text["右页正文"]
    assert (d["x1"], d["y1"], d["x2"], d["y2"]) == (70, 300, 320, 360)
    assert d["restored_original_box"] == {"x1": 1250, "y1": 300, "x2": 1500, "y2": 360}
    assert d["provenance"]["origin"] == "initial_ocr"
    assert d["provenance"]["source_side"] == "right"
    # 旧左页中落在新缝右侧窄条的框，被归到现行右页并换算：1185-1180=5
    b = by_text["缝右窄栏"]
    assert (b["x1"], b["y1"], b["x2"], b["y2"]) == (5, 700, 18, 740)
    assert b["restored_original_box"] == {"x1": 1185, "y1": 700, "x2": 1198, "y2": 740}
    assert b["provenance"]["source_side"] == "left"
    # 阅读顺序：y=300 的右页正文在 y=700 的窄栏之前
    assert [x["text"] for x in right["boxes"]] == ["右页正文", "缝右窄栏"]
    assert "右页正文" in right["text"]

    # 跨缝旧框单列待重识别
    assert view["reocr_status"] == "waiting_for_rescan"
    assert view["cross_seam_old_box_count"] == 1
    pending = view["pending_reocr"]
    assert len(pending) == 1
    p = pending[0]
    assert p["text"] == "跨缝标题"
    assert p["restored_original_box"] == {"x1": 1160, "y1": 500, "x2": 1200, "y2": 560}
    assert p["current_seam_x"] == S1
    assert p["source"]["crop_version"] == CV_INIT
    assert p["source"]["source_side"] == "left"
    assert p["source_page_local_box"] == {"x1": 1160, "y1": 500, "x2": 1200, "y2": 560}

    # 快照版本在同一次查询中一致（响应字段自洽）
    again = client.get(f"/api/images/{IMG}/current-pages").json()
    assert again["state_version"] == state_version  # 其间无写入

    # 7) 右页空复扫也算：空文本 + 空框 = 有效复扫，两页到齐 -> 队列清空
    _register_crop(client, CV_RES_R, S1, "rescan")
    r = client.post("/api/ocr-results", json={
        "crop_version": CV_RES_R, "side": "right", "text": "", "boxes": [],
    })
    assert r.status_code == 201 and r.json()["box_count"] == 0
    view2 = client.get(f"/api/images/{IMG}/current-pages").json()
    assert view2["rescan_coverage"]["both"] is True
    assert view2["rescan_coverage"]["missing_sides"] == []
    assert view2["reocr_status"] == "resolved"
    assert view2["pending_reocr"] == []
    assert view2["cross_seam_old_box_count"] == 1  # 审计计数仍保留
    assert len(view2["cross_seam_boxes_all"]) == 1
    rpage = view2["pages"]["right"]
    assert rpage["status"] == "rescanned_empty"
    assert rpage["text"] == "" and rpage["boxes"] == []
    assert rpage["whole_page_replaced"] is True

    # 待重识别专用端点同步反映队列清空，但跨缝全集仍可查
    pend = client.get(f"/api/images/{IMG}/pending-reocr").json()
    assert pend["reocr_status"] == "resolved"
    assert pend["pending_reocr"] == []
    assert len(pend["cross_seam_boxes_all"]) == 1


def test_empty_rescan_alone_marks_coverage(client):
    """空结果复扫独立场景：空回传必须被当作一次复扫。"""
    iid = "empty-rescan-img"
    client.post("/api/images", json={"image_id": iid, "width": 1000, "height": 800, "seam_x": 500})
    client.post(f"/api/images/{iid}/seam", json={"seam_x": 490})
    # 直接以内嵌几何提交空复扫裁版（未预先登记 crop-version）
    r = client.post("/api/ocr-results", json={
        "crop_version": "cv-empty", "side": "left", "text": "   ", "boxes": [],
        "image_id": iid, "crop_seam_x": 490, "kind": "rescan",
    })
    assert r.status_code == 201, r.text
    view = client.get(f"/api/images/{iid}/current-pages").json()
    assert view["rescan_coverage"]["left"] is True
    assert view["pages"]["left"]["status"] == "rescanned_empty"
    assert view["pages"]["left"]["text"] == "   "  # 原样留存；空判定看 strip+无框
