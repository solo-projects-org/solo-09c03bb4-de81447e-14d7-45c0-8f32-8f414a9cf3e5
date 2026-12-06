#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对开旧报页缝服务 · 端到端演示（仅使用 Python 标准库）。

演示剧情（与 scripts/demo.sh 的 curl 请求一一对应）：
  阶段 0  健康检查
  阶段 1  登记原图尺寸(2400x1800)与初始竖直页缝 1200
  阶段 2  登记初次裁页版号 cv-init（缝 1200），回传【左页】初次 OCR，
          其中刻意放入：干净框 A、跨越新缝的旧框 C、落入新缝右侧窄条的旧左框 B
  阶段 3  档案员改缝 1200 -> 1180（每张图仅一次；再改一次预期 409）
  阶段 4  【一页复扫】：新裁版 cv-rescan-left（缝 1180）回传左页整页文字与框，
          查询时整页替换初次左页
  阶段 5  【旧结果迟到】：初次裁版 cv-init 的【右页】OCR 在改缝、左页复扫之后才到达
  阶段 6  查询现行两页：核对复扫整页替换、迟到旧框的还原→归页→换算、
          跨缝旧框 C 单列 pending_reocr、覆盖状态 left=True/right=False
  阶段 7  附加：空复扫（空文本+空框）也算有效复扫（第二张图）
  阶段 8  补齐右页复扫后，两页到齐，跨缝队列清空（resolved）

用法：
  python scripts/demo.py                # 默认 http://127.0.0.1:8000
  BASE_URL=http://host:8000 python scripts/demo.py
  docker compose --profile demo up --build demo   # 容器内运行（BASE_URL 已指向 api）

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

IMG = f"demo-spread-{RUN_ID}"
IMG2 = f"demo-empty-{RUN_ID}"
CV_INIT = f"cv-init-{RUN_ID}"
CV_RES_L = f"cv-rescan-left-{RUN_ID}"
CV_RES_R = f"cv-rescan-right-{RUN_ID}"

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        raise AssertionError(f"断言失败：{label}")
    PASS += 1
    print(f"    ✅ {label}")


def call(method: str, path: str, body: dict | None = None, expect: int | None = None):
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    print(f"\n── $ {method} {path}")
    if body is not None:
        print("   请求体: " + json.dumps(body, ensure_ascii=False))
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        payload = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        payload = raw
    print(f"   HTTP {status} 响应:")
    if isinstance(payload, (dict, list)):
        print(json.dumps(payload, ensure_ascii=False, indent=2)
              if len(json.dumps(payload, ensure_ascii=False)) < 4000
              else json.dumps(payload, ensure_ascii=False, indent=2)[:4000] + "\n   ...(截断)")
    else:
        print("   " + str(payload))
    if expect is not None:
        check(status == expect, f"{method} {path} 期望 HTTP {expect}，实际 {status}")
    return status, payload


def box(text: str, x1: int, y1: int, x2: int, y2: int, seq: int | None = None) -> dict:
    d = {"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if seq is not None:
        d["seq"] = seq
    return d


def main() -> int:
    print("=" * 78)
    print(f"对开旧报页缝服务演示  BASE_URL={BASE}  RUN_ID={RUN_ID}")
    print("=" * 78)

    # 阶段 0：健康检查
    call("GET", "/healthz", expect=200)

    # 阶段 1：登记原图尺寸与初始页缝
    call("POST", "/api/images", {
        "image_id": IMG, "width": 2400, "height": 1800, "seam_x": 1200,
        "title": "1932-05-01 对开旧报（演示）",
    }, expect=201)

    # 阶段 2：初次裁版 + 左页初次 OCR（含跨缝/窄条框）
    call("POST", "/api/crop-versions", {
        "crop_version": CV_INIT, "image_id": IMG, "seam_x": 1200,
        "kind": "initial", "label": "档案员改缝前的初次裁页版",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_INIT, "side": "left",
        "text": "初次OCR·左页整版文字（旧缝 1200 裁切）",
        "boxes": [
            box("左栏头条", 100, 200, 420, 260, 0),
            box("跨缝标题", 1160, 500, 1200, 560, 1),   # 还原后 [1160,1200] 跨新缝 1180
            box("缝右窄栏", 1185, 700, 1198, 740, 2),  # 旧左框，实际落入新缝右侧
        ],
    }, expect=201)

    # 阶段 3：改缝（一次）+ 第二次被拒
    print("\n【阶段 3】档案员把竖直页缝从 1200 改到 1180（向左修正 20px）")
    _, seam_resp = call("POST", f"/api/images/{IMG}/seam", {
        "seam_x": 1180, "reason": "档案员复核对开中缝，原缝偏右 20 像素",
    }, expect=200)
    check(seam_resp["seam_change"]["from_seam_x"] == 1200, "改缝记录 from=1200")
    check(seam_resp["seam_change"]["to_seam_x"] == 1180, "改缝记录 to=1180")
    _, bad = call("POST", f"/api/images/{IMG}/seam", {"seam_x": 1190}, expect=409)
    check(bad["error"]["code"] == "SEAM_CHANGE_ALREADY_USED", "第二次改缝返回 409 且错误码正确")

    # 阶段 4：一页复扫（左页），新裁版按新缝 1180
    print("\n【阶段 4】复扫回传：仅左页收到新缝裁版的整页复扫结果")
    call("POST", "/api/crop-versions", {
        "crop_version": CV_RES_L, "image_id": IMG, "seam_x": 1180, "kind": "rescan",
    }, expect=201)
    _, rescan_resp = call("POST", "/api/ocr-results", {
        "crop_version": CV_RES_L, "side": "left",
        "text": "复扫·左页整版文字（按新缝 1180 重新裁切识别）\n新左页标题",
        "boxes": [
            box("新左页标题", 80, 120, 600, 190, 0),
            box("新左页正文", 80, 220, 1100, 400, 1),
        ],
    }, expect=201)
    check(rescan_resp["box_count"] == 2, "左页复扫留存 2 个框")

    # 阶段 5：旧结果迟到（初次右页在此时才回传）
    print("\n【阶段 5】迟到的旧结果：初次裁版 cv-init 的右页 OCR 晚到")
    _, late = call("POST", "/api/ocr-results", {
        "crop_version": CV_INIT, "side": "right",
        "text": "初次OCR·右页整版文字（迟到回传）",
        "boxes": [box("右页正文", 50, 300, 300, 360, 0)],
    }, expect=201)
    check(late["crop_seam_x"] == 1200 and late["box_count"] == 1, "迟到旧右页已按旧缝几何留存")

    # 阶段 6：查询现行两页并核对全部关键规则
    print("\n【阶段 6】查询现行两页 GET /api/images/{id}/current-pages")
    _, view = call("GET", f"/api/images/{IMG}/current-pages", expect=200)

    check(view["image"]["seam_x"] == 1180, "现行缝 = 1180")
    check(view["rescan_coverage"] == {
        "left": True, "right": False, "both": False, "missing_sides": ["right"]},
        "复扫覆盖：仅左页到齐")

    left = view["pages"]["left"]
    check(left["status"] == "rescanned", "左页状态 = rescanned（复扫整页替换）")
    check(left["whole_page_replaced"] is True, "左页标记整页替换")
    check(left["crop_version"] == CV_RES_L, "左页取自复扫裁版")
    check([b["text"] for b in left["boxes"]] == ["新左页标题", "新左页正文"],
          "左页框完全来自复扫，初次框未混入")
    check(all(b["text"] not in ("左栏头条", "跨缝标题", "缝右窄栏") for b in left["boxes"]),
          "初次左页旧框已被整页替换掉")
    check((left["boxes"][0]["x1"], left["boxes"][0]["x2"]) == (80, 600),
          "复扫框坐标保持现行左页页内坐标")

    right = view["pages"]["right"]
    check(right["status"] == "initial_remapped", "右页状态 = initial_remapped（沿用初次框）")
    check(right["rescan_received"] is False, "右页尚未收到复扫")
    rby = {b["text"]: b for b in right["boxes"]}
    d = rby["右页正文"]
    check((d["x1"], d["y1"], d["x2"], d["y2"]) == (70, 300, 320, 360),
          "迟到旧右框换算：页内(50..300)+旧缝1200还原→原图(1250..1500)−新缝1180=(70..320)")
    check(d["restored_original_box"] == {"x1": 1250, "y1": 300, "x2": 1500, "y2": 360},
          "该框还原后的原图坐标正确")
    b = rby["缝右窄栏"]
    check((b["x1"], b["x2"]) == (5, 18),
          "旧左页窄条框按现行缝归到右页：1185−1180=5、1198−1180=18")
    check(b["provenance"]["source_side"] == "left", "窄条框来源是旧左页（跨页归页证据）")
    check([x["text"] for x in right["boxes"]] == ["右页正文", "缝右窄栏"],
          "右页框按阅读顺序排列")

    check(view["reocr_status"] == "waiting_for_rescan", "待重识别状态 = waiting_for_rescan")
    check(view["cross_seam_old_box_count"] == 1, "跨缝旧框计数 = 1")
    pend = view["pending_reocr"]
    check(len(pend) == 1 and pend[0]["text"] == "跨缝标题", "pending_reocr 单列了跨缝旧框『跨缝标题』")
    check(pend[0]["restored_original_box"] == {"x1": 1160, "y1": 500, "x2": 1200, "y2": 560},
          "跨缝框以原图坐标单列")
    check(pend[0]["source"]["crop_version"] == CV_INIT, "跨缝框保留裁版来源")

    # 一次查询同一快照：重复查询在无写入时 state_version 不变
    _, view2 = call("GET", f"/api/images/{IMG}/current-pages", expect=200)
    check(view2["state_version"] == view["state_version"], "两次查询共用同一已提交状态版本")

    # 阶段 7：空复扫也算（第二张图，最小剧情）
    print("\n【阶段 7】附加验证：空结果复扫（text='' 且 boxes=[]）同样标记复扫到齐")
    call("POST", "/api/images", {
        "image_id": IMG2, "width": 1000, "height": 800, "seam_x": 500}, expect=201)
    call("POST", f"/api/images/{IMG2}/seam", {"seam_x": 490}, expect=200)
    call("POST", "/api/ocr-results", {
        "crop_version": f"cv-empty-{RUN_ID}", "side": "left",
        "text": "", "boxes": [], "image_id": IMG2, "crop_seam_x": 490, "kind": "rescan",
    }, expect=201)
    _, ev = call("GET", f"/api/images/{IMG2}/current-pages", expect=200)
    check(ev["rescan_coverage"]["left"] is True, "空复扫使左页覆盖 = true")
    check(ev["pages"]["left"]["status"] == "rescanned_empty", "左页状态 = rescanned_empty")
    check(ev["pages"]["left"]["boxes"] == [], "空复扫整页替换为空框")

    # 阶段 8：补齐主图右页复扫 -> 队列清空
    print("\n【阶段 8】补齐主图右页复扫，验证两页到齐后跨缝队列清空")
    call("POST", "/api/crop-versions", {
        "crop_version": CV_RES_R, "image_id": IMG, "seam_x": 1180, "kind": "rescan",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_RES_R, "side": "right",
        "text": "复扫·右页整版文字（按新缝 1180 重新裁切识别）",
        "boxes": [box("新右页标题", 40, 100, 900, 170, 0)],
    }, expect=201)
    _, done = call("GET", f"/api/images/{IMG}/current-pages", expect=200)
    check(done["rescan_coverage"]["both"] is True, "两页复扫均到齐")
    check(done["reocr_status"] == "resolved", "待重识别状态 = resolved")
    check(done["pending_reocr"] == [], "pending_reocr 已清空")
    check(done["cross_seam_old_box_count"] == 1, "跨缝旧框审计计数仍保留为 1")
    check(done["pages"]["right"]["status"] == "rescanned", "右页已由复扫整页替换")

    print("\n" + "=" * 78)
    print(f"🎉 演示全部通过：{PASS} 项断言成功。")
    print(f"   演示原图：{IMG}（可在 http://localhost:8000/docs 查看接口，")
    print(f"   或 GET /api/images/{IMG}/current-pages 复查最终状态）")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.URLError as exc:
        print(f"\n无法连接 {BASE}：{exc}\n请先启动服务：docker compose up --build 或 "
              f"/tmp/venv/bin/uvicorn app.main:app --port 8000", file=sys.stderr)
        sys.exit(2)
    except AssertionError as exc:
        print(f"\n❌ 演示断言失败：{exc}", file=sys.stderr)
        sys.exit(1)
