"""领域逻辑：登记、改缝一次、OCR 留存、坐标还原/归页/换算与现行两页装配。

核心坐标流水线（查询现行两页时）
================================
1. 所有 OCR 框先按其裁页版号的切页缝位与左右页偏移**还原到原图坐标**
   （读框路径 ``app.cache`` 只还原一次，结果按图缓存）；
2. 再用**现行页缝**把还原后的框归到现行左页 / 现行右页；
3. 归页后换算成**现行页内像素坐标**（右页减去现行缝 x）；
4. 跨越现行缝的旧框无法可靠归页，进入 ``pending_reocr`` 单列待重识别；
5. 某页一旦收到现行缝（改缝后的复扫裁版）回传，整页以复扫结果替换
   （空文本 + 空框也算一次有效复扫）；
6. 只有左右两页都收到复扫，跨缝旧框队列才清空。

两个查询接口（``current-pages`` / ``pending-reocr``）共用
``Database.box_cache`` 的同一份读框与归页结果；缓存绑定 ``state_version``，
每次查询仍在单个 SQLite 快照事务内完成，只使用同一份已提交状态。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from .db import Database
from .schemas import CropVersionCreate, ImageCreate, OcrResultIn, SeamChangeIn

LEFT, RIGHT = "left", "right"
SIDE_CN = {LEFT: "左页", RIGHT: "右页"}


class ApiError(Exception):
    """带 HTTP 状态码与业务错误码的领域异常。"""

    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ---------------------------------------------------------------------------
# 序列化辅助
# ---------------------------------------------------------------------------

def image_dict(row: sqlite3.Row, change_count: int | None = None) -> dict[str, Any]:
    d = dict(row)
    if change_count is not None:
        d["seam_change_count"] = change_count
    d["seam_changed"] = bool(d.get("initial_seam_x") != d.get("seam_x"))
    return d


def _box_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": row["seq"],
        "text": row["text"] or "",
        "x1": row["x1"],
        "y1": row["y1"],
        "x2": row["x2"],
        "y2": row["y2"],
    }


# ---------------------------------------------------------------------------
# 写入：登记原图 / 改缝 / 裁页版号 / OCR 回传
# ---------------------------------------------------------------------------

def register_image(db: Database, payload: ImageCreate) -> dict[str, Any]:
    if not (0 < payload.seam_x < payload.width):
        raise ApiError(
            422,
            "SEAM_OUT_OF_RANGE",
            f"初始页缝 seam_x 必须满足 0 < seam_x < width({payload.width})，收到 {payload.seam_x}",
        )
    ts = now_iso()
    with db.write_tx() as conn:
        exists = conn.execute(
            "SELECT image_id FROM images WHERE image_id = ?", (payload.image_id,)
        ).fetchone()
        if exists is not None:
            raise ApiError(409, "IMAGE_ALREADY_EXISTS", f"原图编号 {payload.image_id} 已登记")
        conn.execute(
            "INSERT INTO images(image_id, width, height, initial_seam_x, seam_x, title, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload.image_id,
                payload.width,
                payload.height,
                payload.seam_x,
                payload.seam_x,
                payload.title,
                ts,
                ts,
            ),
        )
        version = db.next_state_version(conn)
        row = conn.execute("SELECT * FROM images WHERE image_id = ?", (payload.image_id,)).fetchone()
    result = image_dict(row, change_count=0)
    result["state_version"] = version
    result["message"] = "原图尺寸与初始竖直页缝已登记"
    return result


def change_seam(db: Database, image_id: str, payload: SeamChangeIn) -> dict[str, Any]:
    with db.write_tx() as conn:
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
        if not (0 < payload.seam_x < img["width"]):
            raise ApiError(
                422,
                "SEAM_OUT_OF_RANGE",
                f"新页缝必须满足 0 < seam_x < width({img['width']})，收到 {payload.seam_x}",
            )
        prior = conn.execute(
            "SELECT image_id FROM seam_changes WHERE image_id = ?", (image_id,)
        ).fetchone()
        if prior is not None:
            raise ApiError(
                409,
                "SEAM_CHANGE_ALREADY_USED",
                f"原图 {image_id} 已经改过一次页缝（每张图仅可改缝一次），"
                f"现行缝位为 {img['seam_x']}",
            )
        if payload.seam_x == img["seam_x"]:
            raise ApiError(
                422,
                "SEAM_SAME_AS_CURRENT",
                f"新缝位 {payload.seam_x} 与现行缝位相同，无需改缝",
            )
        ts = now_iso()
        conn.execute(
            "INSERT INTO seam_changes(image_id, from_seam_x, to_seam_x, reason, changed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (image_id, img["seam_x"], payload.seam_x, payload.reason, ts),
        )
        conn.execute(
            "UPDATE images SET seam_x = ?, updated_at = ? WHERE image_id = ?",
            (payload.seam_x, ts, image_id),
        )
        version = db.next_state_version(conn)
        row = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        change = conn.execute(
            "SELECT * FROM seam_changes WHERE image_id = ?", (image_id,)
        ).fetchone()
    return {
        "image": image_dict(row, change_count=1),
        "seam_change": dict(change),
        "state_version": version,
        "message": "页缝已修改（该图的一次改缝额度已用）",
    }


def register_crop_version(db: Database, payload: CropVersionCreate) -> dict[str, Any]:
    with db.write_tx() as conn:
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (payload.image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {payload.image_id}")
        if not (0 < payload.seam_x < img["width"]):
            raise ApiError(
                422,
                "SEAM_OUT_OF_RANGE",
                f"裁页缝位必须满足 0 < seam_x < width({img['width']})，收到 {payload.seam_x}",
            )
        existing = conn.execute(
            "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
        ).fetchone()
        created = True
        if existing is not None:
            if (
                existing["image_id"] != payload.image_id
                or int(existing["seam_x"]) != payload.seam_x
            ):
                raise ApiError(
                    409,
                    "CROP_VERSION_CONFLICT",
                    f"裁页版号 {payload.crop_version} 已登记到其他原图/缝位，"
                    f"不能重复登记为 {payload.image_id}@{payload.seam_x}",
                )
            created = False
            row = existing
        else:
            ts = now_iso()
            conn.execute(
                "INSERT INTO crop_versions(crop_version, image_id, seam_x, kind, label, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    payload.crop_version,
                    payload.image_id,
                    payload.seam_x,
                    payload.kind,
                    payload.label,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
            ).fetchone()
            db.next_state_version(conn)
    return {"crop_version": dict(row), "created": created}


def ingest_ocr(db: Database, payload: OcrResultIn) -> dict[str, Any]:
    """留存一次按 (裁页版号, 左右页) 的整页 OCR 回传。

    同一 ``(crop_version, side)`` 重复回传按整页替换（文字与框全部重建）。
    """
    boxes = [b.model_dump() for b in payload.boxes]
    ts = now_iso()
    with db.write_tx() as conn:
        cv = conn.execute(
            "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
        ).fetchone()

        if cv is None:
            # 允许 OCR 回调先于裁版登记到达：用回传内嵌几何补登裁页版号。
            if payload.image_id is None or payload.crop_seam_x is None:
                raise ApiError(
                    422,
                    "CROP_GEOMETRY_REQUIRED",
                    f"裁页版号 {payload.crop_version} 尚未登记；OCR 回传需附带 "
                    "image_id 与 crop_seam_x（该版切页所用竖直缝位），"
                    "以便把页内像素框还原到原图",
                )
            img = conn.execute(
                "SELECT * FROM images WHERE image_id = ?", (payload.image_id,)
            ).fetchone()
            if img is None:
                raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {payload.image_id}")
            if not (0 < payload.crop_seam_x < img["width"]):
                raise ApiError(
                    422,
                    "SEAM_OUT_OF_RANGE",
                    f"crop_seam_x 必须满足 0 < crop_seam_x < width({img['width']})",
                )
            conn.execute(
                "INSERT INTO crop_versions(crop_version, image_id, seam_x, kind, label, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    payload.crop_version,
                    payload.image_id,
                    payload.crop_seam_x,
                    payload.kind,
                    payload.label or "随OCR回传补登",
                    ts,
                ),
            )
            cv = conn.execute(
                "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
            ).fetchone()

        image_id = cv["image_id"]
        crop_seam = int(cv["seam_x"])
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        width, height = int(img["width"]), int(img["height"])

        # 校验页内框不越出该裁页的单页范围。
        crop_width = crop_seam if payload.side == LEFT else width - crop_seam
        for idx, b in enumerate(boxes):
            if b["x2"] > crop_width or b["y2"] > height:
                raise ApiError(
                    422,
                    "BOX_OUT_OF_CROP",
                    f"第 {idx} 个框超出 {payload.side} 页裁切范围 "
                    f"(页宽={crop_width}, 页高={height})：{b}",
                    details={"crop_width": crop_width, "crop_height": height, "box": b},
                )

        version = db.next_state_version(conn)
        existing_page = conn.execute(
            "SELECT id FROM ocr_pages WHERE crop_version = ? AND side = ?",
            (payload.crop_version, payload.side),
        ).fetchone()

        if existing_page is None:
            cur = conn.execute(
                "INSERT INTO ocr_pages(crop_version, side, text, received_at, state_version) "
                "VALUES (?, ?, ?, ?, ?)",
                (payload.crop_version, payload.side, payload.text, ts, version),
            )
            page_id = int(cur.lastrowid)
            replaced = False
        else:
            page_id = int(existing_page["id"])
            conn.execute(
                "UPDATE ocr_pages SET text = ?, received_at = ?, state_version = ? WHERE id = ?",
                (payload.text, ts, version, page_id),
            )
            conn.execute("DELETE FROM ocr_boxes WHERE ocr_page_id = ?", (page_id,))
            replaced = True

        for i, b in enumerate(boxes):
            seq = b["seq"] if b["seq"] is not None else i
            conn.execute(
                "INSERT INTO ocr_boxes(ocr_page_id, seq, text, x1, y1, x2, y2) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (page_id, seq, b["text"], b["x1"], b["y1"], b["x2"], b["y2"]),
            )

    return {
        "ocr_page_id": page_id,
        "image_id": image_id,
        "crop_version": payload.crop_version,
        "side": payload.side,
        "crop_seam_x": crop_seam,
        "text_length": len(payload.text),
        "box_count": len(boxes),
        "replaced_existing_page": replaced,
        "state_version": version,
        "received_at": ts,
        "message": "整页 OCR 结果已留存（SQLite 事务提交）",
    }


# ---------------------------------------------------------------------------
# 查询：列表 / 详情
# ---------------------------------------------------------------------------

def list_images(db: Database) -> dict[str, Any]:
    with db.read_tx() as conn:
        rows = conn.execute(
            "SELECT i.*, "
            "(SELECT COUNT(*) FROM seam_changes sc WHERE sc.image_id = i.image_id) AS seam_change_count "
            "FROM images i ORDER BY i.created_at, i.image_id"
        ).fetchall()
        items = []
        for r in rows:
            d = image_dict(r, change_count=int(r["seam_change_count"]))
            cov = conn.execute(
                "SELECT p.side AS side, COUNT(*) AS n FROM ocr_pages p "
                "JOIN crop_versions cv ON cv.crop_version = p.crop_version "
                "WHERE cv.image_id = ? AND cv.seam_x = ? GROUP BY p.side",
                (r["image_id"], int(r["seam_x"])),
            ).fetchall()
            d["current_frame_pages"] = {row["side"]: int(row["n"]) for row in cov}
            items.append(d)
        version = db.current_state_version(conn)
    return {"state_version": version, "count": len(items), "images": items}


def get_image_detail(db: Database, image_id: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
        changes = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM seam_changes WHERE image_id = ? ORDER BY changed_at", (image_id,)
            ).fetchall()
        ]
        crops = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM crop_versions WHERE image_id = ? ORDER BY created_at, crop_version",
                (image_id,),
            ).fetchall()
        ]
        pages = []
        page_rows = conn.execute(
            "SELECT p.*, cv.seam_x AS crop_seam_x, cv.kind AS crop_kind, cv.label AS crop_label "
            "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version "
            "WHERE cv.image_id = ? ORDER BY p.id",
            (image_id,),
        ).fetchall()
        for p in page_rows:
            box_count = conn.execute(
                "SELECT COUNT(*) AS n FROM ocr_boxes WHERE ocr_page_id = ?", (p["id"],)
            ).fetchone()["n"]
            d = dict(p)
            d["box_count"] = int(box_count)
            pages.append(d)
        version = db.current_state_version(conn)
    return {
        "state_version": version,
        "image": image_dict(img, change_count=len(changes)),
        "seam_changes": changes,
        "crop_versions": crops,
        "ocr_pages": pages,
    }


def list_ocr_results(db: Database, image_id: str | None = None, crop_version: str | None = None) -> dict[str, Any]:
    sql = (
        "SELECT p.id, p.crop_version, p.side, p.text, p.received_at, p.state_version, "
        "cv.image_id, cv.seam_x AS crop_seam_x, cv.kind AS crop_kind "
        "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version WHERE 1=1"
    )
    params: list[Any] = []
    if image_id:
        sql += " AND cv.image_id = ?"
        params.append(image_id)
    if crop_version:
        sql += " AND p.crop_version = ?"
        params.append(crop_version)
    sql += " ORDER BY p.id"
    with db.read_tx() as conn:
        rows = conn.execute(sql, params).fetchall()
        pages = []
        for r in rows:
            d = dict(r)
            d["boxes"] = [
                _box_row_to_dict(b)
                for b in conn.execute(
                    "SELECT * FROM ocr_boxes WHERE ocr_page_id = ? ORDER BY seq, id", (r["id"],)
                ).fetchall()
            ]
            pages.append(d)
        version = db.current_state_version(conn)
    return {"state_version": version, "count": len(pages), "ocr_pages": pages}


# ---------------------------------------------------------------------------
# 坐标流水线与现行两页视图
# ---------------------------------------------------------------------------

def restore_to_original(box: dict[str, Any], page_row: sqlite3.Row | dict[str, Any]) -> dict[str, int]:
    """把页内框还原到原图坐标。

    左页裁切原点为原图 ``(0, 0)``；右页裁切原点为 ``(crop_seam_x, 0)``
    （竖直缝切页，纵向不偏移）。
    """
    side = page_row["side"]
    crop_seam = int(page_row["crop_seam_x"])
    offset_x = 0 if side == LEFT else crop_seam
    return {
        "x1": int(box["x1"]) + offset_x,
        "y1": int(box["y1"]),
        "x2": int(box["x2"]) + offset_x,
        "y2": int(box["y2"]),
    }


def assign_and_convert(restored: dict[str, int], seam_x: int) -> tuple[str, dict[str, int] | None]:
    """按现行页缝归页并换算为现行页内坐标。

    返回 ``(bucket, current_page_box)``；bucket 为 ``left`` / ``right`` / ``cross``。
    边界约定：框右边恰好落在缝上归左页，框左边恰好落在缝上归右页；
    只有严格跨越 ``x1 < seam < x2`` 才判为跨缝。
    """
    x1, y1, x2, y2 = restored["x1"], restored["y1"], restored["x2"], restored["y2"]
    if x1 < seam_x < x2:
        return "cross", None
    if x2 <= seam_x:
        return LEFT, {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
    return RIGHT, {"x1": x1 - seam_x, "y1": y1, "x2": x2 - seam_x, "y2": y2}


def reading_order(boxes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按阅读顺序（先按行聚类、行内按 x）排序原始框字典。"""
    return _reading_order(boxes, lambda b: b)


def _reading_order(items: list[Any], coord) -> list[Any]:
    """通用阅读顺序排序；``coord(item)`` 返回含 x1/y1/x2/y2 的坐标字典。"""
    if not items:
        return []
    ordered = sorted(items, key=lambda b: (int(coord(b)["y1"]), int(coord(b)["x1"])))
    lines: list[dict[str, Any]] = []
    for item in ordered:
        c = coord(item)
        cy = (int(c["y1"]) + int(c["y2"])) / 2.0
        h = max(1, int(c["y2"]) - int(c["y1"]))
        for line in lines:
            if abs(cy - line["cy"]) <= max(6.0, line["height"] * 0.5):
                line["items"].append(item)
                line["cy"] = (line["cy"] * (len(line["items"]) - 1) + cy) / len(line["items"])
                line["height"] = max(line["height"], h)
                break
        else:
            lines.append({"cy": cy, "height": h, "items": [item]})
    result: list[Any] = []
    for line in sorted(lines, key=lambda L: L["cy"]):
        result.extend(sorted(line["items"], key=lambda b: int(coord(b)["x1"])))
    return result


def _served_box(
    box: dict[str, Any],
    current_box: dict[str, int],
    restored: dict[str, int],
    row: dict[str, Any] | sqlite3.Row,
    origin: str,
    seq: int,
) -> dict[str, Any]:
    return {
        "seq": seq,
        "text": box.get("text") or "",
        "x1": current_box["x1"],
        "y1": current_box["y1"],
        "x2": current_box["x2"],
        "y2": current_box["y2"],
        "frame": "current_page_local",
        "restored_original_box": restored,
        "provenance": {
            "origin": origin,  # rescan_callback / initial_ocr
            "crop_version": row["crop_version"],
            "source_side": row["side"],
            "crop_seam_x": int(row["crop_seam_x"]),
            "ocr_page_id": row["id"],
            "source_seq": box.get("seq"),
        },
    }


def _load_snapshot_uncached(conn: sqlite3.Connection, image_id: str) -> dict[str, Any]:
    """无缓存兜底：整图重读全部页与框，并把框一次性还原为原图坐标。

    输出口径与 :class:`app.cache.BoxCache` 完全一致：``boxes`` 为原图坐标框，
    ``source_boxes_local`` 为源裁页页内框（装配审计字段用），
    因此 :func:`build_current_view` 只有一种框坐标口径需要处理。
    """
    img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
    if img is None:
        raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
    change = conn.execute(
        "SELECT * FROM seam_changes WHERE image_id = ?", (image_id,)
    ).fetchone()
    page_rows = conn.execute(
        "SELECT p.id, p.crop_version, p.side, p.text, p.received_at, p.state_version, "
        "cv.seam_x AS crop_seam_x, cv.kind AS crop_kind, cv.label AS crop_label "
        "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version "
        "WHERE cv.image_id = ? ORDER BY p.id",
        (image_id,),
    ).fetchall()
    pages: list[dict[str, Any]] = []
    for p in page_rows:
        d = dict(p)
        local_boxes = [
            dict(b)
            for b in conn.execute(
                "SELECT seq, text, x1, y1, x2, y2 FROM ocr_boxes "
                "WHERE ocr_page_id = ? ORDER BY seq, id", (p["id"],)
            ).fetchall()
        ]
        d["source_boxes_local"] = local_boxes
        d["boxes"] = [
            {"seq": b["seq"], "text": b.get("text") or "", **restore_to_original(b, d)}
            for b in local_boxes
        ]
        pages.append(d)
    version = db_current_version(conn)
    return {"image": dict(img), "change": dict(change) if change else None,
            "pages": pages, "state_version": version}


def _load_snapshot(
    conn: sqlite3.Connection, image_id: str, cache: Any | None = None
) -> dict[str, Any]:
    """读取一份已提交快照；有缓存时走共享读框缓存，否则整图重读。"""
    if cache is None:
        return _load_snapshot_uncached(conn, image_id)
    return cache.get_snapshot(conn, image_id)


def db_current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT CAST(value AS INTEGER) AS v FROM meta WHERE key = 'state_version'"
    ).fetchone()
    return int(row["v"]) if row else 0


def _assign_box(
    restored: dict[str, int],
    seam: int,
    page_id: int,
    seq: Any,
    cache: Any | None,
    assign_ctx: Any | None,
) -> tuple[str, dict[str, int] | None]:
    """归页+换算的统一入口：优先复用缓存的上次归页结果，否则现场换算并计数。

    partial hit 时未变化页的框命中 ``assign_ctx`` 复用表 -> 零换算；
    变化页/冷启动/改缝路径复用表为空或不含该键 -> 现场 ``assign_and_convert``，
    计入一次换算，并把结果回收到 ``assign_ctx`` 供下一轮 partial hit 复用。
    """
    if assign_ctx is not None:
        cached_assignment = assign_ctx.get(page_id, seq)
        if cached_assignment is not None:
            bucket, current_box = cached_assignment
            assign_ctx.remember(page_id, seq, bucket, current_box)
            return bucket, current_box
    bucket, current_box = assign_and_convert(restored, seam)
    if cache is not None:
        cache.record_conversion()
    if assign_ctx is not None:
        assign_ctx.remember(page_id, seq, bucket, current_box)
    return bucket, current_box


def build_current_view(snap: dict[str, Any], cache: Any | None = None) -> dict[str, Any]:
    """纯函数：由一份已提交快照装配现行两页视图。

    快照中的 ``boxes`` 统一为**原图坐标框**（读框时已完成一次还原，
    改缝后重查直接复用，不再重复还原）；本函数只负责按现行缝
    **归页 + 换算成现行页内坐标**。partial hit 下未变化页的归页结果从
    ``snap["__assignments__"]`` 复用（零换算），其余框现场换算并计入
    ``cache.stats``，供自测核对"实际读框、换算次数"。
    """
    img = snap["image"]
    width, height = int(img["width"]), int(img["height"])
    seam = int(img["seam_x"])
    initial_seam = int(img["initial_seam_x"])
    seam_changed = snap["change"] is not None
    pages = snap["pages"]
    assign_ctx = snap.get("__assignments__")

    # 现行缝位同帧的回传行：按提交状态版本/行 id 取每页最新一条。
    current_frame: dict[str, dict[str, Any]] = {}
    for r in sorted(pages, key=lambda r: (int(r["state_version"]), int(r["id"]))):
        if int(r["crop_seam_x"]) == seam:
            current_frame[r["side"]] = r

    rescan_coverage = {s: (seam_changed and s in current_frame) for s in (LEFT, RIGHT)}
    current_coverage = {s: s in current_frame for s in (LEFT, RIGHT)}
    both_rescanned = rescan_coverage[LEFT] and rescan_coverage[RIGHT]

    assigned: dict[str, list[dict[str, Any]]] = {LEFT: [], RIGHT: []}
    pending: list[dict[str, Any]] = []
    cross_all: list[dict[str, Any]] = []

    # 旧世代（裁页缝 != 现行缝）的框：缓存中已是原图坐标，只需归页 -> 换算，
    # 读框/还原在缓存命中时不会重复执行。
    legacy_rows = [r for r in pages if int(r["crop_seam_x"]) != seam]
    for row in legacy_rows:
        local_by_seq = {int(b["seq"]): b for b in row.get("source_boxes_local", [])}
        for box in row["boxes"]:
            restored = {k: int(box[k]) for k in ("x1", "y1", "x2", "y2")}
            bucket, cur_box = _assign_box(
                restored, seam, int(row["id"]), box["seq"], cache, assign_ctx
            )
            if bucket == "cross":
                local_box = local_by_seq.get(int(box["seq"]))
                if local_box is None:
                    # 兜底：由原图框按源裁页缝位反推页内框。
                    offset = 0 if row["side"] == LEFT else int(row["crop_seam_x"])
                    source_local = {
                        "x1": restored["x1"] - offset,
                        "y1": restored["y1"],
                        "x2": restored["x2"] - offset,
                        "y2": restored["y2"],
                    }
                else:
                    source_local = {
                        "x1": int(local_box["x1"]), "y1": int(local_box["y1"]),
                        "x2": int(local_box["x2"]), "y2": int(local_box["y2"]),
                    }
                item = {
                    "reason": "box_crosses_current_seam",
                    "current_seam_x": seam,
                    "text": box.get("text") or "",
                    "restored_original_box": restored,
                    "source_page_local_box": source_local,
                    "source": {
                        "crop_version": row["crop_version"],
                        "source_side": row["side"],
                        "crop_seam_x": int(row["crop_seam_x"]),
                        "crop_kind": row.get("crop_kind"),
                        "ocr_page_id": row["id"],
                        "received_at": row["received_at"],
                    },
                }
                pending.append(item)
                cross_all.append(item)
            else:
                assigned[bucket].append(
                    {
                        "_box": box,
                        "_current": cur_box,
                        "_restored": restored,
                        "_row": row,
                        "_origin": "initial_ocr",
                    }
                )

    pending.sort(key=lambda it: (it["restored_original_box"]["x1"],
                                 it["restored_original_box"]["y1"]))
    cross_all.sort(key=lambda it: (it["restored_original_box"]["x1"],
                                   it["restored_original_box"]["y1"]))

    def _materialize_pool(side: str) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
        items = _reading_order(assigned[side], lambda it: it["_current"])
        out_boxes, contributors, legacy_texts = [], set(), []
        for seq, it in enumerate(items):
            out_boxes.append(
                _served_box(it["_box"], it["_current"], it["_restored"],
                            it["_row"], it["_origin"], seq)
            )
            contributors.add(it["_row"]["crop_version"])
            lt = {"crop_version": it["_row"]["crop_version"],
                  "side": it["_row"]["side"], "text": it["_row"]["text"]}
            if lt not in legacy_texts:
                legacy_texts.append(lt)
        return out_boxes, sorted(contributors), legacy_texts

    def _authoritative_view(side: str, row: dict[str, Any], is_rescan: bool) -> dict[str, Any]:
        # 复扫/登记缝整页结果同样走统一归页换算（同缝时坐标恒等），保证口径一致。
        # row["boxes"] 已是原图坐标框，这里不做第二次还原。
        raw = reading_order(row["boxes"])
        out_boxes = []
        for box in raw:
            restored = {k: int(box[k]) for k in ("x1", "y1", "x2", "y2")}
            bucket, cur = _assign_box(
                restored, seam, int(row["id"]), box["seq"], cache, assign_ctx
            )
            if bucket == "cross" or cur is None:
                # 按裁页范围校验后不可能发生；防御性地不放进页面框。
                continue
            out_boxes.append(
                _served_box(box, cur, restored, row,
                            "rescan_callback" if is_rescan else "initial_ocr",
                            len(out_boxes))
            )
        is_empty = (row["text"].strip() == "" and len(row["boxes"]) == 0)
        if is_rescan:
            status = "rescanned_empty" if is_empty else "rescanned"
            served_by = "rescan_callback_whole_page_replacement"
        else:
            status = "initial_empty" if is_empty else "initial_registered"
            served_by = "initial_callback_as_registered"
        return {
            "side": side,
            "side_cn": SIDE_CN[side],
            "served_by": served_by,
            "status": status,
            "whole_page_replaced": bool(is_rescan),
            "rescan_received": bool(is_rescan),
            "crop_version": row["crop_version"],
            "crop_seam_x": int(row["crop_seam_x"]),
            "received_at": row["received_at"],
            "state_version": int(row["state_version"]),
            "text": row["text"],
            "box_count": len(out_boxes),
            "boxes": out_boxes,
        }

    pages_view: dict[str, Any] = {}
    for side in (LEFT, RIGHT):
        auth = current_frame.get(side)
        if auth is not None and seam_changed:
            # 改缝后，现行缝同帧回传 = 复扫结果，整页替换（空结果也算）。
            pages_view[side] = _authoritative_view(side, auth, is_rescan=True)
        elif auth is not None and not seam_changed:
            # 未改缝：现行缝就是登记缝，初次 OCR 整页原样沿用。
            pages_view[side] = _authoritative_view(side, auth, is_rescan=False)
        else:
            out_boxes, contributors, legacy_texts = _materialize_pool(side)
            assembled = "\n".join(b["text"] for b in out_boxes if b["text"])
            if out_boxes:
                status = "initial_remapped"
                served_by = "remapped_initial_boxes"
            else:
                status = "no_available_boxes"
                served_by = "none"
            pages_view[side] = {
                "side": side,
                "side_cn": SIDE_CN[side],
                "served_by": served_by,
                "status": status,
                "whole_page_replaced": False,
                "rescan_received": False,
                "crop_version": None,
                "contributing_crop_versions": contributors,
                "legacy_full_texts": legacy_texts,
                "text": assembled,
                "box_count": len(out_boxes),
                "boxes": out_boxes,
            }

    # 待重识别队列的开闭：改缝场景下以两页复扫到齐为准。
    if seam_changed:
        if both_rescanned:
            reocr_status = "resolved"
            active_pending: list[dict[str, Any]] = []
            message = "左右两页均已收到复扫结果，现行两页已按复扫整页替换；跨缝旧框不再单列待识别。"
        else:
            reocr_status = "waiting_for_rescan"
            active_pending = pending
            missing = [SIDE_CN[s] for s in (LEFT, RIGHT) if not rescan_coverage[s]]
            message = (
                f"存在跨越现行页缝的初次识别旧框，已单列待重识别；"
                f"尚缺 {'、'.join(missing)} 的复扫结果，两页复扫到齐后队列清空。"
            )
    elif pending:
        reocr_status = "waiting_for_rescan"
        active_pending = pending
        message = "存在与现行缝不一致的旧裁版框跨缝，需复扫后归页。"
    else:
        reocr_status = "not_required"
        active_pending = []
        message = "该图未改缝，现行页缝与登记缝一致，无跨缝待重识别框。"

    return {
        "image_id": img["image_id"],
        "state_version": snap["state_version"],
        "image": {
            "image_id": img["image_id"],
            "title": img["title"],
            "width": width,
            "height": height,
            "initial_seam_x": initial_seam,
            "seam_x": seam,
            "seam_changed": seam_changed,
            "seam_change": snap["change"],
            "created_at": img["created_at"],
            "updated_at": img["updated_at"],
        },
        "coordinate_frames": {
            "original": "原图坐标：原点左上角，x 向右、y 向下，单位像素",
            "current_left": f"现行左页页内坐标 = 原图坐标（x ∈ [0, {seam}]）",
            "current_right": f"现行右页页内坐标：x_page = x_original - {seam}（原图 x ∈ [{seam}, {width}]）",
            "seam_x": seam,
        },
        "pages": pages_view,
        "rescan_coverage": {
            "left": rescan_coverage[LEFT],
            "right": rescan_coverage[RIGHT],
            "both": both_rescanned,
            "missing_sides": [s for s in (LEFT, RIGHT) if not rescan_coverage[s]],
        },
        "pending_reocr": active_pending,
        "cross_seam_old_box_count": len(cross_all),
        "cross_seam_boxes_all": cross_all,
        "reocr_status": reocr_status,
        "message": message,
    }


def get_current_pages(
    db: Database, image_id: str, cache: Any | None = None
) -> dict[str, Any]:
    """查询现行两页：单个只读快照事务 + 纯函数装配。

    ``cache`` 为共享读框缓存（``db.box_cache``）；两个查询接口传入同一个实例，
    复用读框与归页结果。缓存只在快照事务内读取，不产生任何写入。
    """
    box_cache = db.box_cache if cache is None and hasattr(db, "box_cache") else cache
    with db.read_tx() as conn:
        snap = _load_snapshot(conn, image_id, box_cache)
        if isinstance(snap, dict) and "__cached_view__" in snap:
            # 同版本 full hit：连归页/装配结果一起复用，零读框、零换算。
            view = dict(snap["__cached_view__"])
            view["snapshot_at"] = now_iso()
            return view
        view = build_current_view(snap, box_cache)
    view["snapshot_at"] = now_iso()
    if box_cache is not None:
        # 把逐框归页结果回写，供下一次 partial hit 的未变化页零换算复用；
        # 视图与缓存项按 state_version 绑定；超上限未落缓存的图没有缓存项，
        # 两个 store 内部取不到项即不生效，下一次查询仍整图重读、完整换算。
        assign_ctx = snap.get("__assignments__")
        if assign_ctx is not None:
            box_cache.store_assignments(image_id, view["state_version"], assign_ctx.collected)
        # 视图与缓存项按 state_version 绑定；超上限未落缓存的图没有缓存项，
        # store_view 内部取不到项即不生效，下一次查询仍整图重读、完整换算。
        box_cache.store_view(image_id, view["state_version"], view)
    return view


def get_pending_reocr(
    db: Database, image_id: str, cache: Any | None = None
) -> dict[str, Any]:
    box_cache = db.box_cache if cache is None and hasattr(db, "box_cache") else cache
    view = get_current_pages(db, image_id, box_cache)
    return {
        "image_id": image_id,
        "state_version": view["state_version"],
        "reocr_status": view["reocr_status"],
        "rescan_coverage": view["rescan_coverage"],
        "pending_reocr": view["pending_reocr"],
        "cross_seam_boxes_all": view["cross_seam_boxes_all"],
        "message": view["message"],
    }
