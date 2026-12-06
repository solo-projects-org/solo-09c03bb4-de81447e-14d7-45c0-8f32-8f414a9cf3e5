"""SQLite 持久化层。

设计要点
--------
* 每次操作使用独立连接（FastAPI 同步路由在线程池中执行）；
* 写操作在一个 ``BEGIN IMMEDIATE`` 事务内完成，失败整体回滚，
  因此一次写入失败不会留下半条 OCR 数据，已提交的旧数据始终可查；
* 查询使用单个 ``BEGIN`` 只读事务，SQLite(WAL) 下该事务看到
  同一个已提交快照 —— 一次查询只使用同一份已提交状态；
* ``meta.state_version`` 是每次成功提交都单调递增的全局状态版本号，
  查询结果会带回该版本，便于核对“同一快照”。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .cache import BoxCache  # noqa: E402  # cache.py 不依赖 service/db，无循环导入

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 登记的原图（一张对开旧报扫描图 = 左右两页的跨页整图）
CREATE TABLE IF NOT EXISTS images (
    image_id         TEXT PRIMARY KEY,
    width            INTEGER NOT NULL CHECK (width > 0),
    height           INTEGER NOT NULL CHECK (height > 0),
    -- 登记时的初始竖直页缝（初次 OCR 裁页所用缝位，原图 x 坐标）
    initial_seam_x   INTEGER NOT NULL CHECK (initial_seam_x > 0),
    -- 现行竖直页缝（改缝后为新值；未改时等于 initial_seam_x）
    seam_x           INTEGER NOT NULL CHECK (seam_x > 0),
    title            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

-- 改缝记录：每张图至多一行（见唯一索引），即“每张图可改缝一次”
CREATE TABLE IF NOT EXISTS seam_changes (
    image_id      TEXT PRIMARY KEY REFERENCES images(image_id),
    from_seam_x   INTEGER NOT NULL,
    to_seam_x     INTEGER NOT NULL,
    reason        TEXT,
    changed_at    TEXT NOT NULL
);

-- 裁页版号：一次裁页产生的版本，几何上由所属原图与切页缝位决定
CREATE TABLE IF NOT EXISTS crop_versions (
    crop_version TEXT PRIMARY KEY,
    image_id     TEXT NOT NULL REFERENCES images(image_id),
    seam_x       INTEGER NOT NULL CHECK (seam_x > 0),
    kind         TEXT NOT NULL DEFAULT 'unknown',  -- initial / rescan / unknown
    label        TEXT,
    created_at   TEXT NOT NULL
);

-- 按 (裁页版号, 左右页) 留存的整页 OCR 结果；同一键重复回传整页替换
CREATE TABLE IF NOT EXISTS ocr_pages (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    crop_version   TEXT NOT NULL REFERENCES crop_versions(crop_version),
    side           TEXT NOT NULL CHECK (side IN ('left', 'right')),
    text           TEXT NOT NULL DEFAULT '',
    received_at    TEXT NOT NULL,
    state_version  INTEGER NOT NULL DEFAULT 0,
    UNIQUE (crop_version, side)
);

-- 页内像素框（坐标相对于该裁页版号切出的单页图像）
CREATE TABLE IF NOT EXISTS ocr_boxes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ocr_page_id  INTEGER NOT NULL REFERENCES ocr_pages(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    text         TEXT,
    x1           INTEGER NOT NULL,
    y1           INTEGER NOT NULL,
    x2           INTEGER NOT NULL,
    y2           INTEGER NOT NULL,
    UNIQUE (ocr_page_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_crop_versions_image ON crop_versions(image_id);
CREATE INDEX IF NOT EXISTS idx_ocr_pages_crop ON ocr_pages(crop_version);
CREATE INDEX IF NOT EXISTS idx_ocr_boxes_page ON ocr_boxes(ocr_page_id);
"""


class Database:
    """SQLite 数据库句柄，路径可通过环境变量 ``DB_PATH`` 配置。

    同时持有一个进程内 :class:`BoxCache`（``self.box_cache``）：两个只读查询
    接口共用同一份读框/归页结果；框数总上限由环境变量
    ``OCR_BOX_CACHE_MAX_BOXES`` 配置（默认见 ``cache.DEFAULT_MAX_CACHED_BOXES``）。
    缓存不参与任何写事务，查询路径仍然零写入。
    """

    def __init__(
        self, path: str | Path = "data/newspaper.db", box_cache_max: int | None = None
    ) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._schema_lock = threading.Lock()
        self.box_cache = BoxCache(max_boxes=box_cache_max)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,  # 显式管理事务
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        # WAL：读事务不阻塞写、写不阻塞读；读事务持有一致性快照。
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def init_schema(self) -> None:
        with self._schema_lock:
            conn = self.connect()
            try:
                # executescript 会先提交当前事务；脚本中的 DDL 自行落盘。
                conn.executescript(SCHEMA_SQL)
                # isolation_level=None 下该插入自动提交。
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('state_version', '0') "
                    "ON CONFLICT(key) DO NOTHING"
                )
            finally:
                conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """开启 ``BEGIN IMMEDIATE`` 写事务；异常回滚。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        """开启只读快照事务：本事务内所有 SELECT 看到同一已提交状态。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def next_state_version(self, conn: sqlite3.Connection) -> int:
        """在当前事务内把全局状态版本加一，并返回新版本号。"""
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('state_version', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
        )
        row = conn.execute(
            "SELECT CAST(value AS INTEGER) AS v FROM meta WHERE key = 'state_version'"
        ).fetchone()
        return int(row["v"])

    def current_state_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT CAST(value AS INTEGER) AS v FROM meta WHERE key = 'state_version'"
        ).fetchone()
        return int(row["v"]) if row else 0


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
