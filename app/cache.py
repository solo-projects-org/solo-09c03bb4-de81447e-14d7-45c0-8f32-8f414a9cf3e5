"""查询读路径的 OCR 框进程内缓存（可配置总上限）。

设计目标（对应需求）
====================
1. **两个查询接口复用同一份读框与归页结果**：
   ``GET current-pages`` 与 ``GET pending-reocr`` 都经过 :meth:`get_snapshot`，
   缓存按 ``image_id`` 共享，待重识别端点不再触发第二次 SQLite 读框/换算。
2. **缓存的是原图坐标框**：框从页内坐标**还原到原图坐标**后缓存（"读框"只做一次）。
   改缝后重新归页时直接复用这些原图框，只重新执行按新缝的**归页+换算**。
3. **可配置的缓存框数总上限**：环境变量 ``OCR_BOX_CACHE_MAX_BOXES``（默认
   :data:`DEFAULT_MAX_CACHED_BOXES`）。某张图的框数超过上限时**不缓存、完整出数**，
   每次查询照常从 SQLite 重读全部框并完整换算。
4. **部分覆盖后的增量重读 + 增量换算**：一张图查过之后只回传一页（复扫整页
   替换/迟到页），且缓存还容得下整图时，重查只从 SQLite 取回**发生变化的那
   一页**的框并**只换算这一页**；未变化页的原图框与上次归页结果都直接复用。
5. **状态版本绑定**：缓存项绑定写入时的 ``state_version``；任何写入（回传/改缝/
   登记裁版）都会推进版本，缓存项在版本不一致时自动失效或增量合并，
   因此一次查询装配所用的数据始终来自该次查询同一个 SQLite 快照事务。

缓存项内容（每张图一条）
========================
* ``state_version``：缓存对应的已提交状态版本；
* ``seam_x`` / ``initial_seam_x``：缓存装配时的缝位（用于识别"改缝后复用原图框"）；
* ``pages``：按 ``(ocr_page_id)`` 的页字典，每页含元数据与**原图坐标框**
  （``boxes`` 已从页内坐标还原，另保留源页内框以便审计字段输出）；
* ``assignments``：按 ``(ocr_page_id, seq)`` 缓存的上次归页结果
  ``(bucket, current_page_box)``，partial hit 时未变化页零换算直接复用；
* ``box_count``：缓存的原图框总数（含同缝复扫页与旧世代页的全部框）。

线程安全：FastAPI 同步路由在线程池中执行，所有可变状态由单个锁保护；
缓存不参与任何写入事务，查询路径仍然零写入。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections import OrderedDict
from typing import Any

LEFT, RIGHT = "left", "right"

DEFAULT_MAX_CACHED_BOXES = 50_000
"""缓存框数总上限的默认值（全库所有缓存项的框数合计不超过该值）。"""


class CacheApiError(Exception):
    """缓存读快照阶段的领域异常（与 ``service.ApiError`` 同构，由路由统一处理）。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details: dict[str, Any] = {}


def restore_to_original(
    box: dict[str, Any], page_row: sqlite3.Row | dict[str, Any]
) -> dict[str, int]:
    """把页内框还原到原图坐标（与 ``service.restore_to_original`` 同一口径）。

    左页裁切原点为原图 ``(0, 0)``；右页裁切原点为 ``(crop_seam_x, 0)``
    （竖直缝切页，纵向不偏移）。本函数在本模块内自持一份，避免
    ``db -> cache -> service -> db`` 的循环导入。
    """
    offset_x = 0 if page_row["side"] == LEFT else int(page_row["crop_seam_x"])
    return {
        "x1": int(box["x1"]) + offset_x,
        "y1": int(box["y1"]),
        "x2": int(box["x2"]) + offset_x,
        "y2": int(box["y2"]),
    }


def configured_box_cap() -> int:
    """从环境变量读取缓存框数总上限；非法/负数按 0（关闭缓存）处理。"""
    raw = os.environ.get("OCR_BOX_CACHE_MAX_BOXES")
    if raw is None or raw.strip() == "":
        return DEFAULT_MAX_CACHED_BOXES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_CACHED_BOXES
    return max(0, value)


class AssignmentReuse:
    """一次查询装配期的归页结果复用上下文。

    partial hit（只回传一页）时，未变化页的框沿用这里缓存的上次归页结果，
    **不再重新归页/换算**；变化页与冷启动路径的复用表为空，照常逐框换算。
    seam reassign（改缝）路径同样给空表：缝位变了，所有框都要按新缝重算。
    """

    def __init__(self, cached: dict[tuple[int, Any], tuple[str, dict[str, int] | None]] | None):
        self._cached = cached or {}
        self.collected: dict[tuple[int, Any], tuple[str, dict[str, int] | None]] = {}

    def get(
        self, page_id: int, seq: Any
    ) -> tuple[str, dict[str, int] | None] | None:
        return self._cached.get((int(page_id), seq))

    def remember(
        self,
        page_id: int,
        seq: Any,
        bucket: str,
        current_box: dict[str, int] | None,
    ) -> None:
        self.collected[(int(page_id), seq)] = (bucket, current_box)


class BoxCache:
    """按 ``image_id`` 缓存快照页与原图坐标框，带全局框数总上限与 LRU 淘汰。"""

    def __init__(self, max_boxes: int | None = None) -> None:
        self.max_boxes = configured_box_cap() if max_boxes is None else max(0, int(max_boxes))
        self._lock = threading.RLock()
        # OrderedDict 实现 LRU：命中/写入移到末尾，超限时从开头淘汰。
        self._entries: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._total_boxes = 0
        # 自测计数器（缓存语义观测点，不影响任何 API 响应字段）。
        self.stats = {
            "lookups": 0,          # 进入 get_snapshot 的次数
            "full_hits": 0,        # 状态未变、零 SQLite 框读取
            "partial_hits": 0,     # 仅变化页从 SQLite 重读
            "seam_reassign_hits": 0,  # 改缝后复用缓存原图框，零读框
            "misses": 0,           # 无缓存/已淘汰，整图重读
            "oversize_uncached": 0,  # 框数超上限而未缓存的图次数
            "evictions": 0,        # LRU 淘汰的缓存项数
            "sqlite_box_reads": 0,   # 累计从 SQLite 实际读取的框行数
            "restorations": 0,    # 页内框 -> 原图框 的还原次数
            "conversions": 0,     # 原图框 -> 现行页内框 的归页换算次数
        }

    # ------------------------------------------------------------------
    # 观测与管理
    # ------------------------------------------------------------------

    def snapshot_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self.stats,
                "cached_images": len(self._entries),
                "cached_boxes_total": self._total_boxes,
                "max_boxes": self.max_boxes,
                "enabled": self.max_boxes > 0,
                "per_image": {
                    image_id: {
                        "state_version": entry["state_version"],
                        "seam_x": entry["seam_x"],
                        "box_count": entry["box_count"],
                        "page_count": len(entry["pages"]),
                    }
                    for image_id, entry in self._entries.items()
                },
            }

    def reset_stats(self) -> dict[str, Any]:
        with self._lock:
            for key in self.stats:
                self.stats[key] = 0
            return self.snapshot_stats()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_boxes = 0

    def record_conversion(self, n: int = 1) -> None:
        with self._lock:
            self.stats["conversions"] += int(n)

    def store_view(self, image_id: str, version: int, view: dict[str, Any]) -> None:
        """把一次装配完成的现行两页视图挂到对应缓存项上。

        之后同一 ``state_version`` 的任意查询（两个接口均可）直接复用该视图，
        既不读 SQLite 框，也不重新归页/换算；版本变化后缓存项失效或重建，
        旧视图不会被复用。
        """
        with self._lock:
            entry = self._entries.get(image_id)
            if entry is not None and entry["state_version"] == version:
                entry["view"] = view

    def store_assignments(
        self, image_id: str, version: int, assignments: dict[tuple[int, Any], tuple[str, dict[str, int] | None]]
    ) -> None:
        """把本次装配产生的逐框归页结果 ``(bucket, current_page_box)`` 存回缓存项。

        下一次 partial hit 时，未变化页的框直接复用这里的结果，实现"只换算
        变化页"；缝位变化（seam reassign）不会命中旧结果，因为新查询传入的
        复用表只在页集合与页版本都未变、且缝位相同时才非空。
        """
        if not assignments:
            return
        with self._lock:
            entry = self._entries.get(image_id)
            if entry is not None and entry["state_version"] == version:
                entry["assignments"] = dict(assignments)

    # ------------------------------------------------------------------
    # 快照读取（带缓存）
    # ------------------------------------------------------------------

    def get_snapshot(self, conn: sqlite3.Connection, image_id: str) -> dict[str, Any]:
        """在调用方的只读快照事务内读取图、改缝、裁页、OCR 页与框。

        返回结构与基线 ``service._load_snapshot`` 完全一致（``build_current_view``
        的纯函数装配口径不变），但框读取按缓存状态分三种路径：

        * **full hit**：版本未变，零 SQLite 框读取，直接复用缓存快照；
        * **seam reassign hit**：仅改缝（版本变化、页集合未变），零读框，
          复用缓存的原图坐标框，由装配阶段按新缝重新归页/换算；
        * **partial hit**：页集合有增删替换，仅从 SQLite 重读变化页的框；
        * **miss / oversize**：整图重读；超上限的图不写入缓存但完整出数。
        """
        with self._lock:
            self.stats["lookups"] += 1

        img = conn.execute(
            "SELECT * FROM images WHERE image_id = ?", (image_id,)
        ).fetchone()
        if img is None:
            # 与基线保持一致：未知图由路由层按 ApiError 口径返回 404。
            raise CacheApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
        change = conn.execute(
            "SELECT * FROM seam_changes WHERE image_id = ?", (image_id,)
        ).fetchone()
        version_row = conn.execute(
            "SELECT CAST(value AS INTEGER) AS v FROM meta WHERE key = 'state_version'"
        ).fetchone()
        version = int(version_row["v"]) if version_row else 0

        page_rows = conn.execute(
            "SELECT p.id, p.crop_version, p.side, p.text, p.received_at, p.state_version, "
            "cv.seam_x AS crop_seam_x, cv.kind AS crop_kind, cv.label AS crop_label "
            "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version "
            "WHERE cv.image_id = ? ORDER BY p.id",
            (image_id,),
        ).fetchall()
        live_ids = [int(r["id"]) for r in page_rows]
        live_meta = {int(r["id"]): dict(r) for r in page_rows}

        with self._lock:
            entry = self._entries.get(image_id)

        if entry is not None and entry["state_version"] == version:
            # 版本未变：同一份已提交状态，整项复用，不读任何框、不重新归页换算。
            with self._lock:
                self.stats["full_hits"] += 1
                self._entries.move_to_end(image_id)
            if entry.get("view") is not None:
                # 连归页/装配结果一起复用（两个查询接口共享同一份归页结果）。
                return {"__cached_view__": entry["view"]}
            snap = self._entry_to_snapshot(entry, img, change, version)
            # 理论上同版本必有 view；兜底给一份同缝归页表。
            snap["__assignments__"] = AssignmentReuse(dict(entry.get("assignments", {})))
            return snap

        seam_changed_only = (
            entry is not None
            and set(entry["pages"].keys()) == set(live_ids)
            and all(
                entry["pages"][pid].get("state_version") == live_meta[pid]["state_version"]
                for pid in live_ids
            )
        )

        if entry is not None and seam_changed_only:
            # 只有改缝（state_version 推进但 OCR 页/框一个字节没变）：
            # 直接用已缓存的原图框按新缝重新归页，SQLite 框读取为 0；
            # 缝位已变，旧归页结果不复用，所有框按新缝重新换算。
            with self._lock:
                self.stats["seam_reassign_hits"] += 1
                self._entries.move_to_end(image_id)
            merged_pages = self._merge_pages(conn, entry, live_meta, set(), version, img)
            new_entry = self._maybe_store(image_id, version, img, merged_pages)
            snap = self._entry_to_snapshot(new_entry, img, change, version)
            snap["__assignments__"] = AssignmentReuse(None)
            return snap

        if entry is not None:
            # 部分覆盖：只重读新增/被替换（state_version 变化）的页，其余复用缓存。
            with self._lock:
                self.stats["partial_hits"] += 1
                self._entries.move_to_end(image_id)
            stale_ids = {
                pid
                for pid in live_ids
                if pid not in entry["pages"]
                or entry["pages"][pid].get("state_version") != live_meta[pid]["state_version"]
            }
            merged_pages = self._merge_pages(conn, entry, live_meta, stale_ids, version, img)
            new_entry = self._maybe_store(image_id, version, img, merged_pages)
            snap = self._entry_to_snapshot(new_entry, img, change, version)
            # 只复用未变化页（不在 reload 集合）且缝位未变的旧归页结果；
            # 变化页的 key 不在该表中，装配时会重新换算。
            if int(img["seam_x"]) == int(entry["seam_x"]):
                reuse_map = {
                    key: value
                    for key, value in entry.get("assignments", {}).items()
                    if key[0] not in stale_ids
                }
            else:
                reuse_map = None
            snap["__assignments__"] = AssignmentReuse(reuse_map)
            return snap

        # 冷启动 / 被淘汰：整图重读全部框。
        with self._lock:
            self.stats["misses"] += 1
        merged_pages = self._merge_pages(conn, None, live_meta, set(live_ids), version, img)
        self._maybe_store(image_id, version, img, merged_pages)
        return {
            "image": dict(img),
            "change": dict(change) if change else None,
            "pages": [merged_pages[pid] for pid in live_ids],
            "state_version": version,
            "__assignments__": AssignmentReuse(None),
        }

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    def _load_page_boxes(
        self, conn: sqlite3.Connection, page_meta: dict[str, Any], img: sqlite3.Row
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """从 SQLite 读取一页的页内框并还原为原图坐标框。

        返回 ``(原图框列表, 源页内框列表)``；前者用于缓存与归页流水线，
        后者保留在快照中以输出 ``source_page_local_box`` 等审计字段。
        """
        rows = conn.execute(
            "SELECT seq, text, x1, y1, x2, y2 FROM ocr_boxes "
            "WHERE ocr_page_id = ? ORDER BY seq, id",
            (page_meta["id"],),
        ).fetchall()
        with self._lock:
            self.stats["sqlite_box_reads"] += len(rows)
        source_boxes = [dict(r) for r in rows]
        restored_boxes: list[dict[str, Any]] = []
        for box in source_boxes:
            restored = restore_to_original(box, page_meta)
            restored_boxes.append(
                {
                    "seq": box["seq"],
                    "text": box.get("text") or "",
                    **restored,
                }
            )
        with self._lock:
            self.stats["restorations"] += len(source_boxes)
        return restored_boxes, source_boxes

    def _merge_pages(
        self,
        conn: sqlite3.Connection,
        entry: dict[str, Any] | None,
        live_meta: dict[int, dict[str, Any]],
        reload_ids: set[int],
        version: int,
        img: sqlite3.Row,
    ) -> dict[int, dict[str, Any]]:
        """合并缓存页与本次重读页，产出按页 id 的最新页字典（框为原图坐标）。"""
        merged: dict[int, dict[str, Any]] = {}
        for pid, meta in live_meta.items():
            if entry is not None and pid in entry["pages"] and pid not in reload_ids:
                merged[pid] = entry["pages"][pid]
                continue
            restored_boxes, source_boxes = self._load_page_boxes(conn, meta, img)
            page = dict(meta)
            page["boxes"] = restored_boxes          # 缓存口径：原图坐标框
            page["source_boxes_local"] = source_boxes  # 仅本次快照装配用
            merged[pid] = page
        return merged

    def _maybe_store(
        self,
        image_id: str,
        version: int,
        img: sqlite3.Row,
        pages: dict[int, dict[str, Any]],
    ) -> dict[str, Any]:
        """按总上限决定是否缓存；超上限的图完整出数但不落缓存。

        返回可供本次查询装配的缓存项（即使未入缓存，也在内存中保留到本次请求结束）。
        """
        box_count = sum(len(p["boxes"]) for p in pages.values())
        # 缓存项需要可被后续请求复用：剥离仅本次快照使用的源页内框，
        # 但保留其可从原图框反推的信息（见 build_current_view 的源框派生）。
        cached_pages = {
            pid: {k: v for k, v in page.items() if k != "source_boxes_local"}
            for pid, page in pages.items()
        }
        entry = {
            "state_version": version,
            "seam_x": int(img["seam_x"]),
            "initial_seam_x": int(img["initial_seam_x"]),
            "pages": cached_pages,
            "box_count": box_count,
            "assignments": {},
            "view": None,
        }

        with self._lock:
            if self.max_boxes <= 0:
                self.stats["oversize_uncached"] += 1
                return entry
            # 同图旧项先摘除，再按新框数重新申请容量。
            old = self._entries.pop(image_id, None)
            if old is not None:
                self._total_boxes -= int(old["box_count"])
            if box_count > self.max_boxes:
                # 单图就超过总上限：不缓存，每次查询完整重读/换算。
                self.stats["oversize_uncached"] += 1
                return entry
            # LRU 淘汰直到腾出容量。
            while self._total_boxes + box_count > self.max_boxes and self._entries:
                _oldest_id, oldest = self._entries.popitem(last=False)
                self._total_boxes -= int(oldest["box_count"])
                self.stats["evictions"] += 1
            self._entries[image_id] = entry
            self._total_boxes += box_count
        return entry

    def _entry_to_snapshot(
        self,
        entry: dict[str, Any],
        img: sqlite3.Row,
        change: sqlite3.Row | None,
        version: int,
    ) -> dict[str, Any]:
        """把缓存项还原成与基线 ``_load_snapshot`` 同构的快照字典。"""
        pages: list[dict[str, Any]] = []
        for pid in sorted(entry["pages"].keys()):
            page = dict(entry["pages"][pid])
            # 缓存只存原图框；源页内框可由原图框与裁页缝位确定性反推。
            if "source_boxes_local" not in page:
                crop_seam = int(page["crop_seam_x"])
                page["source_boxes_local"] = [
                    self._original_to_local_box(b, page["side"], crop_seam)
                    for b in page["boxes"]
                ]
            pages.append(page)
        return {
            "image": dict(img),
            "change": dict(change) if change else None,
            "pages": pages,
            "state_version": version,
        }

    @staticmethod
    def _original_to_local_box(
        restored_box: dict[str, Any], side: str, crop_seam_x: int
    ) -> dict[str, Any]:
        """原图坐标框反推源裁页页内框（``restore_to_original`` 的逆变换）。"""
        offset = 0 if side == LEFT else crop_seam_x
        return {
            "seq": restored_box["seq"],
            "text": restored_box.get("text") or "",
            "x1": int(restored_box["x1"]) - offset,
            "y1": int(restored_box["y1"]),
            "x2": int(restored_box["x2"]) - offset,
            "y2": int(restored_box["y2"]),
        }
