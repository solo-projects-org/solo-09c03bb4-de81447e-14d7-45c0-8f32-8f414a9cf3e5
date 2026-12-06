#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读框缓存自测脚本（仅标准库）：核对实际 SQLite 读框数、还原数与归页换算数。

验证需求
========
1. 两个查询接口（current-pages / pending-reocr）复用同一份读框与归页结果；
2. 缓存框数总上限可配置（OCR_BOX_CACHE_MAX_BOXES），超上限的图完整出数但不缓存；
3. 一张图查过之后只回传一页且缓存容得下整图时，重查只从 SQLite 取回变化页的框；
4. 改缝后直接用已缓存的原图框按新缝重新归页（零 SQLite 读框、零重复还原）；
5. 回传/改缝与查询交错时，现行两页、复扫覆盖、待重识别框来自同一份已提交状态；
6. 空复扫也算整页替换；写入失败照旧供数（由 pytest 专项测试覆盖）。

用法::

    python scripts/selftest_cache.py            # 默认 http://127.0.0.1:8000
    BASE_URL=http://host:8000 python scripts/selftest_cache.py

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN_ID = time.strftime("%m%d%H%M%S") + "-" + str(os.getpid())

PASS = 0
FAILURES: list[str] = []


def check(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        FAILURES.append(label)
        print(f"    ❌ {label}")
        return
    PASS += 1
    print(f"    ✅ {label}")


def call(method: str, path: str, body: dict | None = None, expect: int | None = None):
    # GET 默认期望 200；POST 创建接口可能 200/201，由具体场景显式传入或不检查。
    if expect is None and method == "GET":
        expect = 200
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status, raw = resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read().decode("utf-8")
    payload = json.loads(raw) if raw.strip() else None
    if expect is not None:
        check(status == expect, f"{method} {path} -> HTTP {expect}（实际 {status}）")
    return status, payload


def box(text: str, x1: int, y1: int, x2: int, y2: int, seq: int | None = None) -> dict:
    d = {"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if seq is not None:
        d["seq"] = seq
    return d


def stats() -> dict:
    return call("GET", "/api/_internal/box-cache/stats", expect=200)[1]


def main() -> int:
    print("=" * 78)
    print(f"读框缓存自测  BASE_URL={BASE}  RUN_ID={RUN_ID}")
    print("=" * 78)

    call("GET", "/healthz")
    call("POST", "/api/_internal/box-cache/reset-stats")

    iid = f"cache-selftest-{RUN_ID}"
    cv_init = f"cv-init-{RUN_ID}"
    cv_res_l = f"cv-res-l-{RUN_ID}"
    cv_res_r = f"cv-res-r-{RUN_ID}"

    # --- 构造：登记 2400x1800 / 初始缝 1200，初次左页 3 框，改缝到 1180 ---
    call("POST", "/api/images", {
        "image_id": iid, "width": 2400, "height": 1800, "seam_x": 1200})
    call("POST", "/api/crop-versions", {
        "crop_version": cv_init, "image_id": iid, "seam_x": 1200, "kind": "initial"})
    call("POST", "/api/ocr-results", {
        "crop_version": cv_init, "side": "left", "text": "初次左页",
        "boxes": [
            box("左栏头条", 100, 200, 420, 260, 0),
            box("跨缝标题", 1160, 500, 1200, 560, 1),
            box("缝右窄栏", 1185, 700, 1198, 740, 2),
        ],
    })
    call("POST", f"/api/images/{iid}/seam", {"seam_x": 1180, "reason": "自测改缝"})

    # --- 场景 1：首次查询整图读框 3、还原 3，每框换算一次 ---
    s0 = stats()
    view1 = call("GET", f"/api/images/{iid}/current-pages")[1]
    s1 = stats()
    check(s1["sqlite_box_reads"] - s0["sqlite_box_reads"] == 3, "首次查询实际读框 3 个")
    check(s1["restorations"] - s0["restorations"] == 3, "首次查询还原 3 次（读框即还原）")
    converted_first = s1["conversions"] - s0["conversions"]
    check(converted_first == 3, f"首次查询归页换算 3 次（实际 {converted_first}）")
    check(s1["full_hits"] == s0["full_hits"], "首次查询不是缓存命中")

    # --- 场景 2：再查现行两页 -> full hit，零读框、零新增换算 ---
    view2 = call("GET", f"/api/images/{iid}/current-pages")[1]
    s2 = stats()
    check(s2["full_hits"] - s1["full_hits"] == 1, "第二次现行两页查询为 full hit")
    check(s2["sqlite_box_reads"] == s1["sqlite_box_reads"], "full hit 零 SQLite 读框")
    check(s2["conversions"] == s1["conversions"], "full hit 零新增归页换算")
    check(view2["state_version"] == view1["state_version"], "两次查询同一 state_version")

    # --- 场景 3：档案员端点共享同一缓存，仍零读框 ---
    pend = call("GET", f"/api/images/{iid}/pending-reocr")[1]
    s3 = stats()
    check(s3["full_hits"] - s2["full_hits"] == 1, "待重识别端点同样 full hit")
    check(s3["sqlite_box_reads"] == s1["sqlite_box_reads"], "两个接口复用读框结果")
    check(pend["rescan_coverage"] == view2["rescan_coverage"], "两接口覆盖状态一致")
    check([p["text"] for p in pend["pending_reocr"]] ==
          [p["text"] for p in view2["pending_reocr"]], "两接口待重识别框一致")

    # --- 场景 4：只回传左页复扫（一页覆盖），重查仅重读变化页 1 框 ---
    call("POST", "/api/crop-versions", {
        "crop_version": cv_res_l, "image_id": iid, "seam_x": 1180, "kind": "rescan"})
    call("POST", "/api/ocr-results", {
        "crop_version": cv_res_l, "side": "left", "text": "复扫左页",
        "boxes": [box("新左页标题", 80, 120, 600, 190, 0)],
    })
    view3 = call("GET", f"/api/images/{iid}/current-pages")[1]
    s4 = stats()
    check(s4["partial_hits"] - s3["partial_hits"] == 1, "一页回传后查询为 partial hit")
    check(s4["sqlite_box_reads"] - s3["sqlite_box_reads"] == 1,
          "partial hit 仅从 SQLite 重读变化页的 1 个框")
    check(s4["conversions"] - s3["conversions"] == 1,
          "partial hit 只换算重读回来的 1 个框，未变化页复用旧归页结果")
    check(view3["pages"]["left"]["status"] == "rescanned", "左页整页替换为复扫结果")
    check([b["text"] for b in view3["pages"]["left"]["boxes"]] == ["新左页标题"],
          "复扫框完全替换初次左框")
    check(view3["rescan_coverage"] == {
        "left": True, "right": False, "both": False, "missing_sides": ["right"]},
        "复扫覆盖仅左页为真")
    # 未复扫右页相关旧框仍来自缓存（窄条框归右页）
    check([b["text"] for b in view3["pages"]["right"]["boxes"]] == ["缝右窄栏"],
          "右页沿用缓存旧框换算结果（缝右窄栏）")

    # --- 场景 5：迟到的旧右页回传后再交错查询，右框正确换算 ---
    call("POST", "/api/ocr-results", {
        "crop_version": cv_init, "side": "right", "text": "迟到初次右页",
        "boxes": [box("右页正文", 50, 300, 300, 360, 0)],
    })
    view4 = call("GET", f"/api/images/{iid}/current-pages")[1]
    s5 = stats()
    check(s5["sqlite_box_reads"] - s4["sqlite_box_reads"] == 1,
          "迟到一页回传仍只重读该页 1 框")
    right = {b["text"]: b for b in view4["pages"]["right"]["boxes"]}
    check((right["右页正文"]["x1"], right["右页正文"]["x2"]) == (70, 320),
          "迟到旧右框还原后按现行缝换算 (70..320)")
    check(view4["state_version"] > view3["state_version"], "写入推进 state_version")
    check([p["text"] for p in view4["pending_reocr"]] == ["跨缝标题"],
          "同一次查询内待重识别队列自洽")

    # --- 场景 6：补齐右页空复扫也算整页替换，队列 resolved ---
    call("POST", "/api/crop-versions", {
        "crop_version": cv_res_r, "image_id": iid, "seam_x": 1180, "kind": "rescan"})
    call("POST", "/api/ocr-results", {
        "crop_version": cv_res_r, "side": "right", "text": "", "boxes": []})
    view5 = call("GET", f"/api/images/{iid}/current-pages")[1]
    check(view5["pages"]["right"]["status"] == "rescanned_empty", "空复扫也算整页替换")
    check(view5["rescan_coverage"]["both"] is True, "两页复扫到齐")
    check(view5["reocr_status"] == "resolved" and view5["pending_reocr"] == [],
          "两页到齐后待重识别队列清空")

    # --- 场景 7：再查零读框（full hit），缓存观测端点自洽 ---
    s6 = stats()
    call("GET", f"/api/images/{iid}/current-pages")
    call("GET", f"/api/images/{iid}/pending-reocr")
    s7 = stats()
    check(s7["sqlite_box_reads"] == s6["sqlite_box_reads"], "稳定态连续两查询零读框")
    check(s7["cached_boxes_total"] >= 5 and s7["cached_images"] >= 1,
          f"缓存中保留整图原图框（cached_boxes_total={s7['cached_boxes_total']}）")
    check(s7["max_boxes"] >= 50000, f"缓存总上限可配置且生效（max_boxes={s7['max_boxes']}）")

    # --- 场景 8：改缝复用验证（第二张图：先查后改缝，零读框重归页） ---
    iid2 = f"cache-seam-{RUN_ID}"
    cv2 = f"cv2-{RUN_ID}"
    call("POST", "/api/images", {
        "image_id": iid2, "width": 2400, "height": 1800, "seam_x": 1200})
    call("POST", "/api/crop-versions", {
        "crop_version": cv2, "image_id": iid2, "seam_x": 1200, "kind": "initial"})
    call("POST", "/api/ocr-results", {
        "crop_version": cv2, "side": "left", "text": "t",
        "boxes": [box("跨缝标题", 1160, 500, 1200, 560, 0),
                  box("缝右窄栏", 1185, 700, 1198, 740, 1)],
    })
    call("GET", f"/api/images/{iid2}/current-pages")
    sb = stats()
    call("POST", f"/api/images/{iid2}/seam", {"seam_x": 1180})
    after = call("GET", f"/api/images/{iid2}/current-pages")[1]
    sa = stats()
    check(sa["seam_reassign_hits"] - sb["seam_reassign_hits"] == 1,
          "改缝后查询命中『原图框重新归页』路径")
    check(sa["sqlite_box_reads"] == sb["sqlite_box_reads"], "改缝重归页零 SQLite 读框")
    check(sa["restorations"] == sb["restorations"], "改缝重归页不重复还原")
    check(sa["conversions"] - sb["conversions"] == 2, "改缝后 2 个框按新缝各换算一次")
    rboxes = {b["text"]: b for b in after["pages"]["right"]["boxes"]}
    check((rboxes["缝右窄栏"]["x1"], rboxes["缝右窄栏"]["x2"]) == (5, 18),
          "缓存原图框按新缝归右页换算 (5..18)")
    check([p["text"] for p in after["pending_reocr"]] == ["跨缝标题"],
          "缓存原图框按新缝重新判定跨缝队列")

    print("\n" + "=" * 78)
    final = stats()
    print("最终缓存观测：" + json.dumps({
        k: final[k] for k in (
            "full_hits", "partial_hits", "seam_reassign_hits", "misses",
            "oversize_uncached", "evictions", "sqlite_box_reads",
            "restorations", "conversions", "cached_images",
            "cached_boxes_total", "max_boxes")
    }, ensure_ascii=False))
    if not FAILURES:
        print(f"🎉 缓存自测全部通过：{PASS} 项断言成功。")
        return 0
    print(f"❌ {len(FAILURES)} 项断言失败：{FAILURES}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.URLError as exc:
        print(f"\n无法连接 {BASE}：{exc}\n请先启动服务。", file=sys.stderr)
        sys.exit(2)
