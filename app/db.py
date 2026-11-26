"""SQLite 存储（标准库 sqlite3，嵌套数据以 JSON 存放）。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading

NEW = "NEW"  # 领新纸的 assignment 哨兵值；也可能是真实旧纸编号，故另有 paper_source 区分

# paper_source 取值：
#   'old'  —— 复用旧纸，assignment 为旧纸编号（可能恰好是 'NEW'）
#   'new'  —— 领新纸，assignment 为 'NEW'
#   NULL   —— 升级前遗留行，且 assignment='NEW' 与同名旧纸无法区分，需人工核对
SOURCE_OLD = "old"
SOURCE_NEW = "new"

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_orders (
    id TEXT PRIMARY KEY,
    pages_json TEXT NOT NULL,        -- 补白后的新版页序（JSON 数组，null = 空白页）
    old_sheets_json TEXT NOT NULL,   -- 提交的旧印张（JSON 数组）
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    work_order_id TEXT NOT NULL,
    pos_index INTEGER NOT NULL,      -- 0 = 最外张，从外到内递增
    required_json TEXT NOT NULL,     -- 新版拼版 {"front": {"left","right"}, "back": {...}}
    assignment TEXT NOT NULL,        -- 旧纸编号或 'NEW'（领新纸）；同名旧纸以 paper_source 区分
    paper_source TEXT,               -- 'old' 复用旧纸 | 'new' 领新纸 | NULL 升级前遗留待核对
    faces_json TEXT NOT NULL,        -- 计划待印面，如 ["front"]
    status TEXT NOT NULL,            -- 'pending' | 'completed'
    dispatch_id TEXT NOT NULL,       -- 当前有效派工
    PRIMARY KEY (work_order_id, pos_index)
);
CREATE TABLE IF NOT EXISTS dispatches (
    id TEXT PRIMARY KEY,
    work_order_id TEXT NOT NULL,
    pos_index INTEGER NOT NULL,
    assignment TEXT NOT NULL,
    state TEXT NOT NULL,             -- 'active' | 'returned' | 'confirmed'
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scraps (
    work_order_id TEXT NOT NULL,
    sheet_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (work_order_id, sheet_id)
);
"""

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_path: str | None = None


def _migrate(c: sqlite3.Connection) -> None:
    """旧库升级：补 paper_source 列，并回填可确定来源的历史行。

    - assignment != 'NEW'：必然是复用旧纸（哨兵只可能写成 'NEW'）-> 'old'；
    - assignment == 'NEW' 且工单未提交过编号为 'NEW' 的旧纸：必然是领新纸 -> 'new'；
    - assignment == 'NEW' 且工单确实提交过编号 'NEW' 的旧纸：两种来源在旧库里
      无法区分，保留 NULL，由业务层挂「待核对」并拒绝确认/报废。
    """
    cols = {r["name"] for r in c.execute("PRAGMA table_info(positions)").fetchall()}
    if "paper_source" not in cols:
        c.execute("ALTER TABLE positions ADD COLUMN paper_source TEXT")

    legacy = c.execute(
        """
        SELECT p.work_order_id AS wid, p.pos_index AS idx, p.assignment AS assignment,
               o.old_sheets_json AS old_sheets_json
        FROM positions p JOIN work_orders o ON o.id = p.work_order_id
        WHERE p.paper_source IS NULL
        """
    ).fetchall()
    for r in legacy:
        if r["assignment"] != NEW:
            source = SOURCE_OLD
        else:
            try:
                sheet_ids = {s.get("id") for s in json.loads(r["old_sheets_json"])}
            except (ValueError, TypeError):
                sheet_ids = set()
            if NEW in sheet_ids:
                continue  # 同名旧纸 + NEW 标记：存疑，留 NULL 待人工核对
            source = SOURCE_NEW
        c.execute(
            "UPDATE positions SET paper_source = ? WHERE work_order_id = ? AND pos_index = ?",
            (source, r["wid"], r["idx"]),
        )


def init(path: str | None = None) -> sqlite3.Connection:
    """初始化（或重置）数据库连接。path 缺省取环境变量 DB_PATH。

    显式传入 path 时总是新建连接（测试用它重置库）；不传 path 且当前连接
    已指向解析后的同一目标时复用现有连接——避免 lifespan 里的无参 init()
    把测试夹具预先建好/播种的 ``:memory:`` 库换成另一个空内存库。目标变化
    （如测试改了 DB_PATH）时仍会新建连接。
    """
    global _conn, _path
    resolved = path or os.environ.get("DB_PATH", "data/app.db")
    if path is None and _conn is not None and _path == resolved:
        return _conn
    if resolved != ":memory:":
        os.makedirs(os.path.dirname(resolved) or ".", exist_ok=True)
    new_conn = sqlite3.connect(resolved, check_same_thread=False)
    new_conn.row_factory = sqlite3.Row
    with new_conn:
        new_conn.executescript(SCHEMA)
        _migrate(new_conn)
    if _conn is not None and _conn is not new_conn:
        try:
            _conn.close()
        except Exception:
            pass
    _conn = new_conn
    _path = resolved
    return new_conn


def conn() -> sqlite3.Connection:
    if _conn is None:
        init()
    return _conn


def lock() -> threading.RLock:
    return _lock
