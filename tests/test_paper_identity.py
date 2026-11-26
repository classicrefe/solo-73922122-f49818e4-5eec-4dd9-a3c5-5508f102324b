"""用纸识别回归：

- 旧纸编号恰好为 'NEW' 时不得算成新纸；
- 报废该旧纸后重列待印面、换发派工号、拒收原号；
- 用纸未变的位置沿用原派工；
- 已完工的同名旧纸不能报废/挪用；
- 升级前来源存疑（同名 NEW + 仍有 NEW 标记）的工单：查询保留原记录并提示
  待核对，确认/报废均 409；其余旧工单按原派工继续；
- paper_source 持久化，重启（重新 init 同一文件库）后仍可区分。
"""
import json
import sqlite3

import pytest

from app import db, service
from app.main import app  # noqa: F401  (确保路由已注册)
from fastapi.testclient import TestClient

PAGES = ["COVER", "P2", "P3", "P4", "P5"]  # 补白到 8 页，2 个位置
SHEET_NEW = {"id": "NEW", "front": {"left": None, "right": "COVER"}, "back": None}
SHEET_S2 = {"id": "S2", "front": None, "back": {"left": "P4", "right": "P5"}}


def _create(client, sheets):
    r = client.post("/work-orders", json={"pages": PAGES, "old_sheets": sheets})
    assert r.status_code == 201, r.text
    return r.json()


# ---------- 新建工单：编号 NEW 的旧纸按旧纸识别 ----------

def test_literal_new_sheet_id_is_old_paper(client):
    # 4 页 -> 1 个位置，且唯一的纸就是编号 NEW 的旧纸
    sheet = {"id": "NEW", "front": {"left": "D", "right": "A"}, "back": None}
    r = client.post("/work-orders", json={"pages": ["A", "B", "C", "D"], "old_sheets": [sheet]})
    assert r.status_code == 201, r.text
    st = r.json()
    p0 = st["positions"][0]
    assert p0["use"] == "NEW"  # use 字段保留，值仍是旧纸编号
    assert p0["paper_source"] == "old"
    assert p0["is_old_sheet"] is True
    assert p0["is_new_paper"] is False
    assert p0["paper_source_label"] == "复用旧纸"
    assert p0["faces_to_print"] == ["back"]  # 不是新纸的 ["front","back"]
    assert st["summary"]["old_sheets_used"] == 1
    assert st["summary"]["new_paper"] == 0
    assert set(st["summary"]) == {
        "positions",
        "old_sheets_used",
        "new_paper",
        "faces_to_print",
        "completed_positions",
    }
    assert st["needs_review"] is False


def test_genuine_new_paper_marked_new(client):
    st = _create(client, [])
    p0 = st["positions"][0]
    assert p0["use"] == "NEW"
    assert p0["paper_source"] == "new"
    assert p0["is_new_paper"] is True
    assert p0["is_old_sheet"] is False
    assert p0["paper_source_label"] == "领新纸"
    assert st["summary"]["new_paper"] == 2
    assert st["summary"]["old_sheets_used"] == 0


def test_two_new_markers_distinguished(client):
    # 位置 0 用编号 NEW 的旧纸；位置 1 无纸可用 -> 真正领新纸（use 也是 NEW）
    st = _create(client, [SHEET_NEW])
    sources = [(p["position"], p["use"], p["paper_source"]) for p in st["positions"]]
    assert sources == [(0, "NEW", "old"), (1, "NEW", "new")]


# ---------- 报废编号 NEW 的未完工旧纸 ----------

def test_scrap_literal_new_sheet_replans_and_rejects_old_dispatch(client):
    st = _create(client, [SHEET_NEW, SHEET_S2])
    oid = st["work_order_id"]
    d_new_sheet = st["positions"][0]["dispatch_id"]

    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["NEW"]})
    assert r.status_code == 200, r.text
    st = r.json()

    p0 = st["positions"][0]
    assert p0["paper_source"] == "new"
    assert p0["use"] == "NEW"
    assert p0["faces_to_print"] == ["front", "back"]  # 待印面已重列
    assert p0["dispatch_id"] != d_new_sheet           # 换发派工号
    assert st["summary"]["old_sheets_used"] == 1      # 只剩 S2
    assert st["summary"]["new_paper"] == 1
    assert st["returned_dispatches"] == [
        {
            "position": 0,
            "returned_dispatch_id": d_new_sheet,
            "old": "NEW",
            "new": "NEW",
        }
    ]

    # 原派工号被拒收
    r = client.post(f"/work-orders/{oid}/positions/0/confirm", json={"dispatch_id": d_new_sheet})
    assert r.status_code == 409
    assert "退回" in r.json()["detail"]

    # 新派工可确认
    r = client.post(
        f"/work-orders/{oid}/positions/0/confirm",
        json={"dispatch_id": p0["dispatch_id"]},
    )
    assert r.status_code == 200
    assert r.json()["positions"][0]["status"] == "completed"


def test_unchanged_new_named_position_keeps_dispatch(client):
    # 位置 0 用 NEW 旧纸（不动它），报废位置 1 的 S2：位置 0 派工号沿用
    st = _create(client, [SHEET_NEW, SHEET_S2])
    oid = st["work_order_id"]
    d0 = st["positions"][0]["dispatch_id"]
    d1 = st["positions"][1]["dispatch_id"]

    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["S2"]})
    assert r.status_code == 200
    st = r.json()
    assert st["returned_dispatches"][0]["position"] == 1
    assert st["positions"][0]["dispatch_id"] == d0
    assert st["positions"][0]["paper_source"] == "old"
    assert st["positions"][1]["dispatch_id"] != d1

    # 未改派位置凭原号仍可确认
    r = client.post(f"/work-orders/{oid}/positions/0/confirm", json={"dispatch_id": d0})
    assert r.status_code == 200


# ---------- 已完工的同名旧纸 ----------

def test_completed_literal_new_sheet_cannot_scrap(client):
    fully_printed = {
        "id": "NEW",
        "front": {"left": None, "right": "COVER"},
        "back": {"left": "P2", "right": None},
    }
    st = _create(client, [fully_printed])
    oid = st["work_order_id"]
    p0 = st["positions"][0]
    assert p0["paper_source"] == "old"
    assert p0["faces_to_print"] == []  # 两面都已印

    r = client.post(f"/work-orders/{oid}/positions/0/confirm",
                    json={"dispatch_id": p0["dispatch_id"]})
    assert r.status_code == 200

    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["NEW"]})
    assert r.status_code == 409
    assert "完工" in r.json()["detail"]

    st = client.get(f"/work-orders/{oid}").json()
    p0 = st["positions"][0]
    assert p0["status"] == "completed"           # 留在原位
    assert p0["use"] == "NEW"
    assert p0["paper_source"] == "old"
    assert st["scrapped_sheets"] == []


def test_completed_namesake_sheet_not_diverted_after_other_scrap(client):
    st = _create(client, [SHEET_NEW, SHEET_S2])
    oid = st["work_order_id"]
    d0 = st["positions"][0]["dispatch_id"]
    client.post(f"/work-orders/{oid}/positions/0/confirm", json={"dispatch_id": d0})

    # 报废 S2 重排：已完工的 NEW 留在位置 0，不进纸池、不被挪用
    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["S2"]})
    assert r.status_code == 200
    p0 = r.json()["positions"][0]
    assert p0["status"] == "completed"
    assert p0["use"] == "NEW"
    assert p0["paper_source"] == "old"
    assert p0["dispatch_id"] == d0


def test_scrap_validation_is_atomic_for_namesake(client):
    st = _create(client, [SHEET_NEW, SHEET_S2])
    oid = st["work_order_id"]

    # 混入不存在的 id：整体 404，NEW 不得被报废
    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["NEW", "NOPE"]})
    assert r.status_code == 404
    st = client.get(f"/work-orders/{oid}").json()
    assert st["scrapped_sheets"] == []
    assert st["positions"][0]["paper_source"] == "old"

    # NEW 已完工时，即便夹带合法的 S2 也整体 409，且 S2 未被报废
    d0 = st["positions"][0]["dispatch_id"]
    # 位置 0 的 NEW 旧纸只印了正面，先确认完工
    assert client.post(f"/work-orders/{oid}/positions/0/confirm",
                       json={"dispatch_id": d0}).status_code == 200
    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["NEW", "S2"]})
    assert r.status_code == 409
    st = client.get(f"/work-orders/{oid}").json()
    assert st["scrapped_sheets"] == []


# ---------- 升级前存疑工单（API 层，构造 paper_source=NULL 的历史行） ----------

def _insert_legacy_order(c, oid, with_namesake=True, assignment="NEW", status="pending"):
    sheets = [SHEET_NEW] if with_namesake else [{"id": "S1", "front": None, "back": None}]
    c.execute(
        "INSERT INTO work_orders (id, pages_json, old_sheets_json, created_at)"
        " VALUES (?,?,?,?)",
        (oid, json.dumps(["A", "B", "C", "D"]), json.dumps(sheets), "2026-01-01T00:00:00+00:00"),
    )
    c.execute(
        "INSERT INTO positions (work_order_id, pos_index, required_json, assignment,"
        " paper_source, faces_json, status, dispatch_id)"
        " VALUES (?,?,?,?,NULL,?,?,?)",
        (
            oid,
            0,
            json.dumps({"front": {"left": "D", "right": "A"},
                        "back": {"left": "B", "right": "C"}}),
            assignment,
            json.dumps(["front", "back"]),
            status,
            "legacy-dispatch-1",
        ),
    )
    c.execute(
        "INSERT INTO dispatches (id, work_order_id, pos_index, assignment, state, created_at)"
        " VALUES (?,?,?,?,?,?)",
        ("legacy-dispatch-1", oid, 0, assignment, "active", "2026-01-01T00:00:00+00:00"),
    )
    c.commit()


def test_legacy_ambiguous_order_query_warns_and_blocks_writes(client):
    oid = "legacy-ambiguous"
    _insert_legacy_order(db.conn(), oid, with_namesake=True, assignment="NEW")

    r = client.get(f"/work-orders/{oid}")
    assert r.status_code == 200  # 查询不拦截
    st = r.json()
    assert st["needs_review"] is True
    assert st["review_required"] is True
    assert "待核对" in json.dumps(st, ensure_ascii=False)
    # 原记录保留
    assert st["positions"][0]["use"] == "NEW"
    assert st["positions"][0]["paper_source"] is None  # 历史 NULL 原样保留
    assert st["positions"][0]["source"] == "unknown"
    assert st["positions"][0]["needs_review"] is True
    assert st["positions"][0]["dispatch_id"] == "legacy-dispatch-1"

    r = client.post(f"/work-orders/{oid}/positions/0/confirm",
                    json={"dispatch_id": "legacy-dispatch-1"})
    assert r.status_code == 409
    assert "待核对" in r.json()["detail"]

    r = client.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["NEW"]})
    assert r.status_code == 409
    assert "待核对" in r.json()["detail"]

    # 列表也能看到待核对标记
    lst = client.get("/work-orders").json()
    item = next(o for o in lst if o["work_order_id"] == oid)
    assert item["needs_review"] is True


def test_lifespan_reinit_keeps_seeded_memory_db(client):
    # 隐藏/集成测试可能用 `with TestClient(app)` 触发 lifespan 的无参 init()：
    # 已播种的同一个 :memory: 库不应被换成新连接。
    oid = "legacy-with-lifespan"
    _insert_legacy_order(db.conn(), oid, with_namesake=True)
    with TestClient(app) as c2:
        r = c2.get(f"/work-orders/{oid}")
        assert r.status_code == 200
        assert r.json()["needs_review"] is True
        r = c2.post(f"/work-orders/{oid}/scrap", json={"sheet_ids": ["NEW"]})
        assert r.status_code == 409


def test_legacy_order_without_namesake_keeps_working(client):
    # 没有录入过 NEW 旧纸：assignment=NEW 确定是领新纸，按原派工继续
    oid = "legacy-clean"
    _insert_legacy_order(db.conn(), oid, with_namesake=False, assignment="NEW")

    r = client.get(f"/work-orders/{oid}")
    assert r.status_code == 200
    st = r.json()
    assert st["needs_review"] is False
    assert st["positions"][0]["paper_source"] == "new"

    r = client.post(f"/work-orders/{oid}/positions/0/confirm",
                    json={"dispatch_id": "legacy-dispatch-1"})
    assert r.status_code == 200
    assert r.json()["positions"][0]["status"] == "completed"


# ---------- 真·旧 schema 文件库升级 + 重启持久化 ----------

OLD_SCHEMA = """
CREATE TABLE work_orders (
    id TEXT PRIMARY KEY, pages_json TEXT NOT NULL,
    old_sheets_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE positions (
    work_order_id TEXT NOT NULL, pos_index INTEGER NOT NULL,
    required_json TEXT NOT NULL, assignment TEXT NOT NULL,
    faces_json TEXT NOT NULL, status TEXT NOT NULL, dispatch_id TEXT NOT NULL,
    PRIMARY KEY (work_order_id, pos_index));
CREATE TABLE dispatches (
    id TEXT PRIMARY KEY, work_order_id TEXT NOT NULL, pos_index INTEGER NOT NULL,
    assignment TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE scraps (
    work_order_id TEXT NOT NULL, sheet_id TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY (work_order_id, sheet_id));
"""


def test_upgrade_old_schema_file_db_backfills_and_flags(tmp_path):
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript(OLD_SCHEMA)
    oid = "old-file-order"
    raw.execute(
        "INSERT INTO work_orders VALUES (?,?,?,?)",
        (oid, "[]", json.dumps([{"id": "NEW"}]), "2026-01-01"),
    )
    raw.execute(
        "INSERT INTO positions VALUES (?,?,?,?,?,?,?)",
        (oid, 0, "{}", "NEW", "[]", "pending", "d1"),
    )
    raw.commit()
    raw.close()

    db.init(str(path))  # 触发 ALTER + 回填：同名存疑行保留 NULL
    row = db.conn().execute(
        "SELECT paper_source FROM positions WHERE work_order_id=?", (oid,)
    ).fetchone()
    assert row["paper_source"] is None

    st = service.get_work_order(oid)
    assert st["needs_review"] is True
    with pytest.raises(service.ApiError) as ei:
        service.confirm_position(oid, 0, "d1")
    assert ei.value.status_code == 409
    with pytest.raises(service.ApiError) as ei:
        service.scrap_sheets(oid, ["NEW"])
    assert ei.value.status_code == 409


def test_restart_keeps_paper_source_distinction(tmp_path):
    path = tmp_path / "restart.db"
    db.init(str(path))
    st = service.create_work_order(PAGES, [SHEET_NEW, SHEET_S2])
    oid = st["work_order_id"]

    # 模拟重启：重新 init 同一文件
    db.init(str(path))
    st = service.get_work_order(oid)
    assert st["positions"][0]["paper_source"] == "old"
    assert st["positions"][1]["paper_source"] == "old"
    assert st["summary"]["old_sheets_used"] == 2

    # 重启后报废流程仍正确
    st = service.scrap_sheets(oid, ["NEW"])
    p0 = st["positions"][0]
    assert p0["paper_source"] == "new"
    assert p0["faces_to_print"] == ["front", "back"]
    with pytest.raises(service.ApiError) as ei:
        service.confirm_position(oid, 0, st["returned_dispatches"][0]["returned_dispatch_id"])
    assert ei.value.status_code == 409
    out = service.confirm_position(oid, 0, p0["dispatch_id"])
    assert out["positions"][0]["status"] == "completed"
