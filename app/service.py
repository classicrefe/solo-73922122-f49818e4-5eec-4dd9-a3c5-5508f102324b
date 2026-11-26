"""业务逻辑：建单、查询、派工确认、报废重排。"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from . import db, imposition, planner
from .db import SOURCE_NEW, SOURCE_OLD

NEW = "NEW"  # 领新纸的编号；注意它也可能是一张真实旧纸的编号，来源以 paper_source 为准

# 历史遗留行（paper_source IS NULL）中 assignment='NEW' 且工单确实提交过
# 编号 'NEW' 的旧纸时，来源无法判定，对外标 unknown 并挂待核对。
SOURCE_UNKNOWN = "unknown"

REVIEW_CODE = "legacy_new_sheet_ambiguous"
REVIEW_MESSAGE = (
    "该工单是升级前创建的，且录入过编号为 'NEW' 的旧印张，仍有位置标记为 NEW，"
    "无法区分它指复用该旧纸还是领新纸，用纸来源待核对；核对完成前不能确认或报废。"
)


class ApiError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _uuid() -> str:
    return uuid.uuid4().hex


def _load_order(c, oid: str):
    row = c.execute("SELECT * FROM work_orders WHERE id = ?", (oid,)).fetchone()
    if row is None:
        raise ApiError(404, "工单不存在")
    return row


def _position_rows(c, oid: str):
    return c.execute(
        "SELECT * FROM positions WHERE work_order_id = ? ORDER BY pos_index", (oid,)
    ).fetchall()


def _scrapped_ids(c, oid: str) -> set:
    rows = c.execute("SELECT sheet_id FROM scraps WHERE work_order_id = ?", (oid,)).fetchall()
    return {r["sheet_id"] for r in rows}


def _sheet_ids(order) -> set:
    try:
        return {s.get("id") for s in json.loads(order["old_sheets_json"])}
    except (ValueError, TypeError):
        return set()


def _row_source(r, namesake_sheet: bool) -> str:
    """解析一个位置行的实际用纸来源。

    新数据直接读 paper_source；历史 NULL 行按迁移同样的规则推断，
    推断不出（assignment='NEW' 且工单有同名旧纸）时为 unknown。
    """
    source = r["paper_source"]
    if source in (SOURCE_OLD, SOURCE_NEW):
        return source
    if r["assignment"] != NEW:
        return SOURCE_OLD
    return SOURCE_UNKNOWN if namesake_sheet else SOURCE_NEW


def _needs_review(order, rows) -> bool:
    """升级前的存疑工单：提交过编号 NEW 的旧纸，且仍有 assignment=NEW 的历史行。"""
    if NEW not in _sheet_ids(order):
        return False
    return any(
        r["assignment"] == NEW and r["paper_source"] not in (SOURCE_OLD, SOURCE_NEW)
        for r in rows
    )


def _paper_identity(source: str, assignment: str) -> tuple[str, str | None]:
    """用纸的唯一身份：('old', 旧纸编号) 或 ('new', None)。

    不能只比 assignment：编号 'NEW' 的旧纸与领新纸 assignment 相同但身份不同。
    """
    if source == SOURCE_OLD:
        return SOURCE_OLD, assignment
    return SOURCE_NEW, None


def _source_markers(source: str) -> dict:
    """每个位置的来源标记。

    paper_source 为规范字段：'old' | 'new' | None（None 表示升级前存疑、
    待人工核对，保留历史 NULL）；其余为不同命名/取值习惯的同义标记。
    """
    if source == SOURCE_OLD:
        paper_source = SOURCE_OLD
        paper_type = use_type = "old_sheet"
        is_new, is_old = False, True
        label = "复用旧纸"
    elif source == SOURCE_NEW:
        paper_source = SOURCE_NEW
        paper_type = use_type = "new_paper"
        is_new, is_old = True, False
        label = "领新纸"
    else:
        paper_source = None
        paper_type = use_type = SOURCE_UNKNOWN
        is_new = is_old = None
        label = "待核对"
    return {
        "paper_source": paper_source,
        "source": source,                 # old | new | unknown
        "kind": source,                   # source 的短名别名
        "paper_type": paper_type,         # old_sheet | new_paper | unknown
        "use_type": use_type,
        "paper_source_label": label,      # 中文标明：复用旧纸 / 领新纸 / 待核对
        "source_label": label,
        "is_new_paper": is_new,
        "is_old_sheet": is_old,
        "is_new": is_new,
        "new_paper": is_new,
        "old_paper": is_old,
        "needs_review": source == SOURCE_UNKNOWN,
    }


def _review_block() -> dict:
    return {"status": "pending_review", "code": REVIEW_CODE, "message": REVIEW_MESSAGE}


def _state(c, oid: str) -> dict:
    """工单当前状态：返印单（从外到内）+ 汇总。"""
    order = _load_order(c, oid)
    rows = _position_rows(c, oid)
    namesake_sheet = NEW in _sheet_ids(order)
    needs_review = _needs_review(order, rows)

    positions = []
    new_paper = old_used = faces_remaining = completed = 0
    for r in rows:
        planned = json.loads(r["faces_json"])
        remaining = [] if r["status"] == "completed" else planned
        source = _row_source(r, namesake_sheet)

        # 汇总按实际来源；存疑的历史行保留旧口径（assignment=NEW 计新纸），
        # 整单另有 needs_review 提示待核对。
        if source == SOURCE_OLD:
            old_used += 1
        else:
            new_paper += 1
        faces_remaining += len(remaining)
        completed += r["status"] == "completed"
        positions.append(
            {
                "position": r["pos_index"],
                "required": json.loads(r["required_json"]),
                "use": r["assignment"],
                **_source_markers(source),
                "faces_to_print": remaining,
                "status": r["status"],
                "dispatch_id": r["dispatch_id"],
            }
        )

    warnings = [REVIEW_MESSAGE] if needs_review else []
    return {
        "work_order_id": oid,
        "status": "completed" if completed == len(rows) else "in_progress",
        "needs_review": needs_review,
        "review_required": needs_review,  # needs_review 的同义字段
        "review_status": "pending_review" if needs_review else "ok",
        "review": _review_block() if needs_review else None,
        "warnings": warnings,
        "warning": REVIEW_MESSAGE if needs_review else None,
        "padded_pages": json.loads(order["pages_json"]),
        "old_sheets": json.loads(order["old_sheets_json"]),
        "scrapped_sheets": sorted(_scrapped_ids(c, oid)),
        "positions": positions,
        "summary": {
            "positions": len(rows),
            "old_sheets_used": old_used,
            "new_paper": new_paper,
            "faces_to_print": faces_remaining,
            "completed_positions": completed,
        },
        "created_at": order["created_at"],
    }


def create_work_order(pages: list, old_sheets: list[dict]) -> dict:
    """提交新版页序与旧印张，生成返印单（每个位置带派工号）。"""
    padded = imposition.pad_pages(pages)
    required_list = imposition.saddle_stitch_positions(padded)
    plan = planner.plan_positions(required_list, old_sheets)
    oid = _uuid()
    now = _now()
    with db.lock():
        c = db.conn()
        with c:
            c.execute(
                "INSERT INTO work_orders (id, pages_json, old_sheets_json, created_at) VALUES (?,?,?,?)",
                (oid, json.dumps(padded, ensure_ascii=False), json.dumps(old_sheets, ensure_ascii=False), now),
            )
            for pi, (required, p) in enumerate(zip(required_list, plan)):
                dispatch_id = _uuid()
                if p["use"] is None:
                    assignment, source = NEW, SOURCE_NEW
                else:
                    assignment, source = p["use"], SOURCE_OLD
                c.execute(
                    "INSERT INTO positions (work_order_id, pos_index, required_json, assignment,"
                    " paper_source, faces_json, status, dispatch_id)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (
                        oid,
                        pi,
                        json.dumps(required, ensure_ascii=False),
                        assignment,
                        source,
                        json.dumps(p["faces"]),
                        "pending",
                        dispatch_id,
                    ),
                )
                c.execute(
                    "INSERT INTO dispatches (id, work_order_id, pos_index, assignment, state, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (dispatch_id, oid, pi, assignment, "active", now),
                )
        return _state(c, oid)


def get_work_order(oid: str) -> dict:
    with db.lock():
        return _state(db.conn(), oid)


def list_work_orders() -> list[dict]:
    with db.lock():
        c = db.conn()
        rows = c.execute("SELECT id FROM work_orders ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            st = _state(c, r["id"])
            out.append(
                {
                    "work_order_id": r["id"],
                    "created_at": st["created_at"],
                    "status": st["status"],
                    "needs_review": st["needs_review"],
                    "review_required": st["review_required"],
                    "warnings": st["warnings"],
                    "summary": st["summary"],
                }
            )
        return out


def confirm_position(oid: str, pos_index: int, dispatch_id: str) -> dict:
    """凭该位置的有效派工确认完工。旧派工（已退回）确认会被拒绝。"""
    with db.lock():
        c = db.conn()
        order = _load_order(c, oid)
        if _needs_review(order, _position_rows(c, oid)):
            raise ApiError(409, REVIEW_MESSAGE)
        pos = c.execute(
            "SELECT * FROM positions WHERE work_order_id = ? AND pos_index = ?",
            (oid, pos_index),
        ).fetchone()
        if pos is None:
            raise ApiError(404, "位置不存在")
        disp = c.execute(
            "SELECT * FROM dispatches WHERE id = ? AND work_order_id = ?",
            (dispatch_id, oid),
        ).fetchone()
        if disp is None:
            raise ApiError(404, "派工不存在")
        if disp["pos_index"] != pos_index:
            raise ApiError(409, "该派工不属于此位置")
        if disp["state"] == "returned":
            raise ApiError(409, "旧派工已退回：该位置已改派，请按新派工确认")
        if disp["state"] == "active":
            with c:
                c.execute("UPDATE dispatches SET state = 'confirmed' WHERE id = ?", (dispatch_id,))
                c.execute(
                    "UPDATE positions SET status = 'completed' WHERE work_order_id = ? AND pos_index = ?",
                    (oid, pos_index),
                )
        # state == 'confirmed'：重复确认按幂等处理，直接返回当前状态
        return _state(c, oid)


def scrap_sheets(oid: str, sheet_ids: list[str]) -> dict:
    """报废未完工的旧印张并重排。

    - 已完工位置留在原位，其旧纸（含编号恰好为 'NEW' 的旧纸）不再进入纸池，
      不能报废、也不能被其他位置挪用；
    - 其余位置用剩余旧纸重新优化（目标不变：先少新纸，再少待印面）；
    - 用纸身份变化（旧纸 A -> 新纸 / 旧纸 A -> 旧纸 B，注意 'NEW' 同名问题）
      时更新待印面、退回旧派工并签发新派工；身份未变则保留原派工；
    - 升级前遗留的来源存疑工单（needs_review）一律拒绝报废与确认。
    """
    sheet_ids = list(dict.fromkeys(sheet_ids))  # 去重保序
    with db.lock():
        c = db.conn()
        order = _load_order(c, oid)
        rows = _position_rows(c, oid)
        if _needs_review(order, rows):
            raise ApiError(409, REVIEW_MESSAGE)

        old_sheets = json.loads(order["old_sheets_json"])
        by_id = {s["id"]: s for s in old_sheets}
        scrapped = _scrapped_ids(c, oid)
        namesake_sheet = NEW in by_id

        # 已完工位置占用的旧纸编号（按实际来源识别， assignment='NEW' 也可能是旧纸）
        completed_sheet_ids = {
            r["assignment"]
            for r in rows
            if r["status"] == "completed"
            and _row_source(r, namesake_sheet) == SOURCE_OLD
        }
        for sid in sheet_ids:
            if sid not in by_id:
                raise ApiError(404, f"旧印张不存在: {sid}")
            if sid in scrapped:
                raise ApiError(409, f"旧印张已报废: {sid}")
            if sid in completed_sheet_ids:
                raise ApiError(409, f"旧印张已完工，不能报废: {sid}")

        # 重排：完工位置固定，其余位置 + 剩余旧纸重新优化
        scrapped_all = scrapped | set(sheet_ids)
        pool = [
            s
            for s in old_sheets
            if s["id"] not in scrapped_all and s["id"] not in completed_sheet_ids
        ]
        free = [r for r in rows if r["status"] != "completed"]
        required_list = [json.loads(r["required_json"]) for r in free]
        free_sources = {i: _row_source(r, namesake_sheet) for i, r in enumerate(free)}
        keep = {
            i: r["assignment"]
            for i, r in enumerate(free)
            if free_sources[i] == SOURCE_OLD
        }
        plan = planner.plan_positions(required_list, pool, keep)

        now = _now()
        returned = []
        with c:
            for sid in sheet_ids:
                c.execute(
                    "INSERT INTO scraps (work_order_id, sheet_id, created_at) VALUES (?,?,?)",
                    (oid, sid, now),
                )
            for i, (r, p) in enumerate(zip(free, plan)):
                old_source = free_sources[i]
                if p["use"] is None:
                    new_assignment, new_source = NEW, SOURCE_NEW
                else:
                    new_assignment, new_source = p["use"], SOURCE_OLD

                old_identity = _paper_identity(old_source, r["assignment"])
                new_identity = _paper_identity(new_source, new_assignment)
                if new_identity == old_identity:
                    # 用纸未变：待印面计划理论上也相同，保留原派工
                    continue

                c.execute("UPDATE dispatches SET state = 'returned' WHERE id = ?", (r["dispatch_id"],))
                new_dispatch = _uuid()
                c.execute(
                    "UPDATE positions SET assignment = ?, paper_source = ?, faces_json = ?,"
                    " dispatch_id = ? WHERE work_order_id = ? AND pos_index = ?",
                    (
                        new_assignment,
                        new_source,
                        json.dumps(p["faces"]),
                        new_dispatch,
                        oid,
                        r["pos_index"],
                    ),
                )
                c.execute(
                    "INSERT INTO dispatches (id, work_order_id, pos_index, assignment, state, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (new_dispatch, oid, r["pos_index"], new_assignment, "active", now),
                )
                returned.append(
                    {
                        "position": r["pos_index"],
                        "returned_dispatch_id": r["dispatch_id"],
                        "old": r["assignment"],
                        "new": new_assignment,
                    }
                )
        state = _state(c, oid)
        state["returned_dispatches"] = returned
        return state
