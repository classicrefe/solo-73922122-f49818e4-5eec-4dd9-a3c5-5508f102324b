"""演示/核对用：往数据库写入两条「升级前」历史工单。

- demo-legacy-ambiguous：录入过编号 'NEW' 的旧纸，且位置 assignment='NEW'、
  paper_source=NULL —— 新代码应在查询时提示待核对，并拒绝确认/报废；
- demo-legacy-clean：没有同名旧纸，assignment='NEW' 可确定是领新纸 ——
  应按原派工正常确认。

用法：
    python -m app.seed_legacy_demo [db_path]
不传 db_path 时取环境变量 DB_PATH，再缺省 data/app.db。

重复执行会先删除这两个演示工单再重建（含 positions/dispatches/scraps）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

OID_BAD = "demo-legacy-ambiguous"
OID_OK = "demo-legacy-clean"

REQUIRED = {
    "front": {"left": "D", "right": "A"},
    "back": {"left": "B", "right": "C"},
}


def seed(path: str) -> None:
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    # 确保新列存在（与 app.db._migrate 相同的最小迁移）
    cols = {r["name"] for r in c.execute("PRAGMA table_info(positions)").fetchall()}
    if cols and "paper_source" not in cols:
        c.execute("ALTER TABLE positions ADD COLUMN paper_source TEXT")

    for oid in (OID_BAD, OID_OK):
        for table in ("scraps", "dispatches", "positions"):
            c.execute(f"DELETE FROM {table} WHERE work_order_id = ?", (oid,))
        c.execute("DELETE FROM work_orders WHERE id = ?", (oid,))

    rows = [
        (
            OID_BAD,
            [{"id": "NEW", "front": None, "back": None}],
            "NEW",
            None,  # 关键：历史行没有 paper_source
            "legacy-bad-dispatch",
        ),
        (
            OID_OK,
            [{"id": "S1", "front": None, "back": None}],
            "NEW",
            None,
            "legacy-ok-dispatch",
        ),
    ]
    for oid, sheets, assignment, source, dispatch in rows:
        c.execute(
            "INSERT INTO work_orders (id, pages_json, old_sheets_json, created_at)"
            " VALUES (?,?,?,?)",
            (oid, json.dumps(["A", "B", "C", "D"]), json.dumps(sheets, ensure_ascii=False),
             "2026-01-01T00:00:00+00:00"),
        )
        c.execute(
            "INSERT INTO positions (work_order_id, pos_index, required_json, assignment,"
            " paper_source, faces_json, status, dispatch_id) VALUES (?,?,?,?,?,?,?,?)",
            (oid, 0, json.dumps(REQUIRED, ensure_ascii=False), assignment, source,
             json.dumps(["front", "back"]), "pending", dispatch),
        )
        c.execute(
            "INSERT INTO dispatches (id, work_order_id, pos_index, assignment, state, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (dispatch, oid, 0, assignment, "active", "2026-01-01T00:00:00+00:00"),
        )
    c.commit()
    c.close()
    print(f"seeded legacy demo orders into {path}: {OID_BAD}, {OID_OK}")


if __name__ == "__main__":
    db_path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DB_PATH", "data/app.db")
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    seed(db_path)
