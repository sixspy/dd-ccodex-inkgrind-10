"""错调色须整批冲销或影子隔离择一（F10 · 编号 inkgrind-10 · 错调琥珀金）。

本模块是该裁切口的**领域内核**。调度队列服务的「整批冲销写口」
（``backend/dispatch_desk.py``）与色样实验室服务的「错色标记 / 影子隔离」
（``backend/color_lab.py``）都只调用这里的同一套事务边界、状态守卫与读投影；
研磨看板（``backend/lot_board.py``）与分散釜（``backend/kettle_ops.py``）
消费同一份 ``tint_state`` 口径。

正确性铁律（题面口径只能二选一，两边不得混用）：

1. 一个错色批次只能落一种处置终态：
   - 甲 ``full_writeoff``：全部库存行 + 可售标记在**同一事务**内整批冲销，
     冲销未完成则本次正式冲销分录零改、可售位原样；
   - 乙 ``shadow_isolate``：整批库存迁入影子隔离匣，隔离单**齐套**后在同一
     事务内原子升正为 ``shadow_isolated`` 并摘除可售。
2. 两条路径共用进程内串行锁 + 事务内状态守卫；并发提交时负路抛
   :class:`CorrectionConflictError`（HTTP 409），绝不可能两路都改正式可售。
3. 清洗闸（``backend/wash_gate.py``）只写 ``wash_runs`` / ``kettle_units``，
   与本模块无任何写关系——清洗完成永远不会被当成冲销或隔离完成。
"""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Literal

from backend.sqlite_boot import fetch_all, fetch_one

CorrectionMode = Literal["full_writeoff", "shadow_isolate"]

MODE_WRITEOFF: CorrectionMode = "full_writeoff"
MODE_SHADOW: CorrectionMode = "shadow_isolate"

# ---------------------------------------------------------------------------
# ink_lots.tint_state 生命周期
# ---------------------------------------------------------------------------
STATE_OK = "ok"
STATE_WRONG_TINT = "wrong_tint"  # 错色已确认、处置未落地（inkgrind-10 事故态）
STATE_WRITEOFF_POSTED = "writeoff_posted"  # 甲：整批冲销终态
STATE_SHADOW_ISOLATING = "shadow_isolating"  # 乙：整批入匣、隔离单 open、未齐套
STATE_SHADOW_ISOLATED = "shadow_isolated"  # 乙：齐套原子升正终态

# 进入这些状态后，队列可售投影必须摘出。
BLOCKED_SELLABLE_STATES: tuple[str, ...] = (
    STATE_WRITEOFF_POSTED,
    STATE_SHADOW_ISOLATING,
    STATE_SHADOW_ISOLATED,
)
# 错色处置中的批次（含待处置）一律禁止分散釜继续投料。
BLOCKED_FEED_STATES: tuple[str, ...] = (
    STATE_WRONG_TINT,
    STATE_WRITEOFF_POSTED,
    STATE_SHADOW_ISOLATING,
    STATE_SHADOW_ISOLATED,
)

STATE_LABELS: dict[str, str] = {
    STATE_OK: "正常",
    STATE_WRONG_TINT: "错调待处置",
    STATE_WRITEOFF_POSTED: "已整批冲销",
    STATE_SHADOW_ISOLATING: "影子隔离中·待齐套",
    STATE_SHADOW_ISOLATED: "已影子隔离·正式封匣",
}


class TintCorrectionError(RuntimeError):
    """错色处置口径/前置条件错误（路由映射 422）。"""


class CorrectionConflictError(TintCorrectionError):
    """两路处置争用，或批次已落定另一种口径（路由映射 409）。"""


class IsolationKitError(TintCorrectionError):
    """影子隔离单未齐套（路由映射 422）。"""


# 进程内临界区串行锁：同一进程里冲销/隔离写口互斥。真正的跨连接互斥由
# 显式 BEGIN IMMEDIATE 与事务内状态守卫兜底。
_CORRECTION_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _compact_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


# ---------------------------------------------------------------------------
# 原空桩公开契约（color_lab / cut_stubs 包仍在使用）
# ---------------------------------------------------------------------------

def assert_correction_mode_chosen(mode: str | None) -> CorrectionMode:
    if mode not in (MODE_WRITEOFF, MODE_SHADOW):
        raise TintCorrectionError("错调色须选择整批冲销或影子隔离之一")
    return mode  # type: ignore[return-value]


def ledger_entry(lot: dict[str, Any], mode: CorrectionMode, reason: str) -> dict[str, Any]:
    return {"lot_code": lot.get("lot_code"), "mode": mode, "reason": reason}


# ---------------------------------------------------------------------------
# 事务边界
# ---------------------------------------------------------------------------

@contextmanager
def immediate_transaction(conn: Any) -> Iterator[Any]:
    """显式 IMMEDIATE 事务；块内任何异常都整体回滚后再抛出。"""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# 跨服务共享读投影（调度队列 / 色样实验室 / 研磨看板同一份口径）
# ---------------------------------------------------------------------------

_VIEW_COLUMNS = """
SELECT
    l.id AS lot_id,
    l.lot_code AS lot_code,
    l.hue_name AS hue_name,
    l.board_column AS board_column,
    l.kettle_no AS kettle_no,
    l.trial_batch AS trial_batch,
    l.sale_color_code AS sale_color_code,
    COALESCE(l.tint_state, 'ok') AS tint_state,
    l.correction_mode AS correction_mode,
    l.tint_reason AS tint_reason,
    l.correction_actor AS correction_actor,
    l.corrected_at AS corrected_at,
    d.schedulable AS slot_schedulable,
    d.marked_retail AS slot_marked_retail,
    d.priority AS priority,
    s.delta_e AS swatch_delta_e,
    s.approved AS swatch_approved,
    (SELECT COUNT(*) FROM stock_lines sl WHERE sl.lot_id = l.id) AS stock_line_count,
    (SELECT COALESCE(SUM(sl.quantity_g), 0) FROM stock_lines sl WHERE sl.lot_id = l.id) AS stock_quantity_g,
    (SELECT COUNT(*) FROM reversal_ledger r
       WHERE r.lot_id = l.id AND r.status = 'posted') AS ledger_entry_count,
    (SELECT COALESCE(SUM(r.quantity_g), 0) FROM reversal_ledger r
       WHERE r.lot_id = l.id AND r.status = 'posted') AS ledger_quantity_g,
    (SELECT o.id FROM shadow_isolation_orders o WHERE o.lot_id = l.id) AS order_id,
    (SELECT o.order_no FROM shadow_isolation_orders o WHERE o.lot_id = l.id) AS order_no,
    (SELECT o.status FROM shadow_isolation_orders o WHERE o.lot_id = l.id) AS order_status,
    (SELECT o.kit_lines FROM shadow_isolation_orders o WHERE o.lot_id = l.id) AS kit_lines,
    (SELECT o.total_lines FROM shadow_isolation_orders o WHERE o.lot_id = l.id) AS total_lines
"""

_VIEW_FROM = """
FROM ink_lots l
LEFT JOIN dispatch_slots d ON d.lot_id = l.id
LEFT JOIN swatch_board s ON s.lot_id = l.id
"""


def build_incident_view(row: dict[str, Any]) -> dict[str, Any]:
    """把联表行翻译成三个服务共用的错色处置视图。"""
    state = row.get("tint_state") or STATE_OK
    schedulable = bool(row.get("slot_schedulable"))
    marked_retail = bool(row.get("slot_marked_retail"))
    # 与 dispatch_desk.dispatch_queue 的过滤口径保持一致：
    # 已冲销 / 隔离中 / 已隔离的批次不再出现在可售队列。
    queue_visible = state not in BLOCKED_SELLABLE_STATES and (
        row.get("board_column") == "可调度" or schedulable
    )
    sellable = queue_visible and (bool(row.get("sale_color_code")) or marked_retail)
    approved = row.get("swatch_approved")
    return {
        "lot_id": row["lot_id"],
        "lot_code": row["lot_code"],
        "hue_name": row["hue_name"],
        "board_column": row.get("board_column"),
        "kettle_no": row.get("kettle_no"),
        "trial_batch": bool(row.get("trial_batch")),
        "sale_color_code": row.get("sale_color_code"),
        "tint_state": state,
        "tint_label": STATE_LABELS.get(state, state),
        "wrong_tint": state != STATE_OK,
        "incident_open": state == STATE_WRONG_TINT,
        "queue_visible": queue_visible,
        "sellable": sellable,
        "schedulable": schedulable,
        "marked_retail": marked_retail,
        "correction_mode": row.get("correction_mode"),
        "tint_reason": row.get("tint_reason"),
        "correction_actor": row.get("correction_actor"),
        "corrected_at": row.get("corrected_at"),
        "swatch_delta_e": row.get("swatch_delta_e"),
        "swatch_approved": bool(approved) if approved is not None else None,
        "stock_line_count": row.get("stock_line_count") or 0,
        "stock_quantity_g": row.get("stock_quantity_g") or 0.0,
        "ledger_entry_count": row.get("ledger_entry_count") or 0,
        "ledger_quantity_g": row.get("ledger_quantity_g") or 0.0,
        "order_id": row.get("order_id"),
        "order_no": row.get("order_no"),
        "order_status": row.get("order_status"),
        "kit_lines": row.get("kit_lines") or 0,
        "total_lines": row.get("total_lines") or 0,
    }


def tint_incident_views(conn: Any) -> list[dict[str, Any]]:
    rows = fetch_all(
        conn,
        _VIEW_COLUMNS + _VIEW_FROM + " WHERE COALESCE(l.tint_state, 'ok') <> 'ok' ORDER BY l.id",
    )
    return [build_incident_view(r) for r in rows]


def tint_projection_for_lot(conn: Any, lot_id: int) -> dict[str, Any]:
    """研磨看板批次卡片用的单批次 tint 投影（看板服务自有读模型）。"""
    row = fetch_one(conn, _VIEW_COLUMNS + _VIEW_FROM + " WHERE l.id = ?", (lot_id,))
    if not row:
        return {"tint_state": STATE_OK, "tint_label": STATE_LABELS[STATE_OK], "sellable": False}
    view = build_incident_view(row)
    return {
        "state": view["tint_state"],
        "label": view["tint_label"],
        "wrong_tint": view["wrong_tint"],
        "sellable": view["sellable"],
        "mode": view["correction_mode"],
        "actor": view["correction_actor"],
        "reason": view["tint_reason"],
        "corrected_at": view["corrected_at"],
        "order_status": view["order_status"],
    }


# ---------------------------------------------------------------------------
# 操作前守卫（投料 / 标可售 / 移栏等服务共用）
# ---------------------------------------------------------------------------

def assert_batch_feed_allowed(lot: dict[str, Any]) -> None:
    state = lot.get("tint_state") or STATE_OK
    if state in BLOCKED_FEED_STATES:
        raise TintCorrectionError(
            f"批次 {lot.get('lot_code')} 处于「{STATE_LABELS.get(state, state)}」口径，"
            "分散釜禁止继续向该错色批次投料"
        )


def assert_batch_actionable(lot: dict[str, Any], action: str = "流转") -> None:
    state = lot.get("tint_state") or STATE_OK
    if state != STATE_OK:
        raise TintCorrectionError(
            f"批次 {lot.get('lot_code')} 已进入错色处置「{STATE_LABELS.get(state, state)}」，"
            f"禁止{action}；请先完成整批冲销或影子隔离"
        )


# ---------------------------------------------------------------------------
# 甲路径：整批冲销（调度队列服务冲销写口的领域实现）
# ---------------------------------------------------------------------------

def _require_lot(conn: Any, lot_id: int) -> dict[str, Any]:
    lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
    if not lot:
        raise TintCorrectionError("批次不存在")
    return lot


def _stock_lines(conn: Any, lot_id: int) -> list[dict[str, Any]]:
    return fetch_all(
        conn,
        "SELECT * FROM stock_lines WHERE lot_id=? ORDER BY line_no",
        (lot_id,),
    )


def apply_full_writeoff(
    conn: Any, *, lot_id: int, reason: str, actor: str
) -> dict[str, Any]:
    """甲路径：整批冲销。库存分录 + 批次状态 + 可售标记在同一事务提交。

    已存在的正式分录（事故中那笔半截旧账）按库存行幂等保留、不重复入账；
    其余库存行补齐正式分录。任何异常都会回滚，本次尝试零残留。
    """
    reason = (reason or "").strip()
    if len(reason) < 4:
        raise TintCorrectionError("冲销原因至少 4 个字符")
    actor = (actor or "unknown").strip() or "unknown"

    with _CORRECTION_LOCK:
        with immediate_transaction(conn):
            lot = _require_lot(conn, lot_id)
            state = lot.get("tint_state") or STATE_OK
            if state == STATE_WRITEOFF_POSTED:
                raise CorrectionConflictError("该错色批次已完成整批冲销，不能重复提交")
            if state in (STATE_SHADOW_ISOLATING, STATE_SHADOW_ISOLATED):
                raise CorrectionConflictError(
                    "该错色批次已选择影子隔离口径，禁止与整批冲销混用"
                )
            if state != STATE_WRONG_TINT:
                raise TintCorrectionError(
                    f"批次当前状态「{STATE_LABELS.get(state, state)}」不允许整批冲销"
                )

            lines = _stock_lines(conn, lot_id)
            if not lines:
                raise TintCorrectionError("错色批次缺少库存行台账，无法执行整批冲销")

            posted_line_ids = {
                r["line_id"]
                for r in fetch_all(
                    conn,
                    "SELECT line_id FROM reversal_ledger WHERE lot_id=? AND status='posted'",
                    (lot_id,),
                )
                if r.get("line_id") is not None
            }

            now = _now()
            new_entries = 0
            total_quantity = 0.0
            for line in lines:
                total_quantity += float(line["quantity_g"])
                if line["id"] in posted_line_ids:
                    # 事故首轮已正式冲过的行：保留原分录，绝不重复入账。
                    continue
                conn.execute(
                    """
                    INSERT INTO reversal_ledger (
                        lot_id, line_id, line_no, entry_seq, quantity_g, status,
                        reason, actor, idempotency_key, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        lot_id,
                        line["id"],
                        line["line_no"],
                        line["line_no"],
                        line["quantity_g"],
                        "posted",
                        reason,
                        actor,
                        f"{lot['lot_code']}:line-{line['line_no']}:writeoff:{uuid.uuid4().hex[:10]}",
                        now,
                    ),
                )
                new_entries += 1

            # 整批库存行统一落为 reversal_posted（含种子里已冲的那一行）。
            conn.execute(
                "UPDATE stock_lines SET disposition='reversal_posted' WHERE lot_id=?",
                (lot_id,),
            )
            # 错色库存与可售标记纳入同一事务：批次终态 + 撤销可售色号 + 摘调度可售位。
            conn.execute(
                """
                UPDATE ink_lots SET
                    tint_state=?, correction_mode=?, tint_reason=?,
                    correction_actor=?, corrected_at=?, sale_color_code=NULL, updated_at=?
                WHERE id=?
                """,
                (
                    STATE_WRITEOFF_POSTED,
                    MODE_WRITEOFF,
                    reason,
                    actor,
                    now,
                    now,
                    lot_id,
                ),
            )
            conn.execute(
                "UPDATE dispatch_slots SET schedulable=0, marked_retail=0 WHERE lot_id=?",
                (lot_id,),
            )
            conn.execute(
                "INSERT INTO tint_corrections(lot_id, mode, reason, created_at) VALUES (?,?,?,?)",
                (lot_id, MODE_WRITEOFF, reason, now),
            )
            conn.execute(
                """
                INSERT INTO board_audit(lot_id, from_column, to_column, actor, detail, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    lot_id,
                    lot["board_column"],
                    lot["board_column"],
                    actor,
                    f"甲路径整批冲销：{len(lines)} 条库存行共 {total_quantity:g}g "
                    f"全部入正式冲销账（本次新增分录 {new_entries} 笔），同一事务摘除可售位",
                    now,
                ),
            )

            return {
                "ok": True,
                "mode": MODE_WRITEOFF,
                "lot_id": lot_id,
                "lot_code": lot["lot_code"],
                "tint_state": STATE_WRITEOFF_POSTED,
                "actor": actor,
                "stock_line_count": len(lines),
                "ledger_new_entries": new_entries,
                "ledger_total_quantity_g": total_quantity,
                "committed_at": now,
            }


# ---------------------------------------------------------------------------
# 乙路径：整批影子隔离（色样实验室服务的错色标记 / 隔离写口）
# ---------------------------------------------------------------------------

def create_shadow_isolation(
    conn: Any, *, lot_id: int, reason: str, actor: str
) -> dict[str, Any]:
    """乙路径第一步：错色整批迁入影子隔离匣，生成 open 隔离单与全部隔离行。"""
    reason = (reason or "").strip()
    if len(reason) < 4:
        raise TintCorrectionError("隔离原因至少 4 个字符")
    actor = (actor or "unknown").strip() or "unknown"

    with _CORRECTION_LOCK:
        with immediate_transaction(conn):
            lot = _require_lot(conn, lot_id)
            state = lot.get("tint_state") or STATE_OK
            if state == STATE_SHADOW_ISOLATING:
                raise CorrectionConflictError("该错色批次已存在未齐套的影子隔离单")
            if state == STATE_SHADOW_ISOLATED:
                raise CorrectionConflictError("该错色批次已完成影子隔离升正，不能重复提交")
            if state == STATE_WRITEOFF_POSTED:
                raise CorrectionConflictError(
                    "该错色批次已选择整批冲销口径，禁止与影子隔离混用"
                )
            if state != STATE_WRONG_TINT:
                raise TintCorrectionError(
                    f"批次当前状态「{STATE_LABELS.get(state, state)}」不允许影子隔离"
                )

            lines = _stock_lines(conn, lot_id)
            if not lines:
                raise TintCorrectionError("错色批次缺少库存行台账，无法整批迁入影子隔离匣")

            now = _now()
            order_no = f"SHADOW-{lot['lot_code'].upper().replace('-', '')}-{_compact_now()}-{uuid.uuid4().hex[:6]}"
            cur = conn.execute(
                """
                INSERT INTO shadow_isolation_orders (
                    order_no, lot_id, status, total_lines, kit_lines, reason, actor,
                    created_at, completed_at
                ) VALUES (?,?, 'open', ?, 0, ?, ?, ?, NULL)
                """,
                (order_no, lot_id, len(lines), reason, actor, now),
            )
            order_id = int(cur.lastrowid)

            for line in lines:
                conn.execute(
                    """
                    INSERT INTO shadow_isolation_lines (
                        order_id, lot_id, line_no, stock_ref, quantity_g, kit_flag, in_shadow
                    ) VALUES (?,?,?,?,?,0,1)
                    """,
                    (order_id, lot_id, line["line_no"], line["stock_ref"], line["quantity_g"]),
                )
                conn.execute(
                    "UPDATE stock_lines SET disposition='shadow_box' WHERE id=?",
                    (line["id"],),
                )

            # 入匣即进入隔离中：队列/实验室投影立即摘出；正式可售位留给齐套升正事务。
            conn.execute(
                """
                UPDATE ink_lots SET
                    tint_state=?, correction_mode=?, tint_reason=?,
                    correction_actor=?, updated_at=?
                WHERE id=?
                """,
                (STATE_SHADOW_ISOLATING, MODE_SHADOW, reason, actor, now, lot_id),
            )
            conn.execute(
                "INSERT INTO tint_corrections(lot_id, mode, reason, created_at) VALUES (?,?,?,?)",
                (lot_id, MODE_SHADOW, reason, now),
            )
            conn.execute(
                """
                INSERT INTO board_audit(lot_id, from_column, to_column, actor, detail, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    lot_id,
                    lot["board_column"],
                    lot["board_column"],
                    actor,
                    f"乙路径：错色整批 {len(lines)} 条库存行（共 "
                    f"{sum(float(x['quantity_g']) for x in lines):g}g）迁入影子隔离匣 "
                    f"{order_no}，等待齐套",
                    now,
                ),
            )

            order = fetch_one(
                conn, "SELECT * FROM shadow_isolation_orders WHERE id=?", (order_id,)
            )
            isolines = fetch_all(
                conn,
                "SELECT * FROM shadow_isolation_lines WHERE order_id=? ORDER BY line_no",
                (order_id,),
            )
            return {
                "ok": True,
                "mode": MODE_SHADOW,
                "lot_id": lot_id,
                "tint_state": STATE_SHADOW_ISOLATING,
                "order": dict(order),
                "lines": isolines,
                "committed_at": now,
            }


def mark_isolation_kit(
    conn: Any, *, order_id: int, line_no: int | None = None, actor: str = "unknown"
) -> dict[str, Any]:
    """隔离单齐套清点：``line_no`` 给定时点清一行；``None`` 表示一键全齐。"""
    with _CORRECTION_LOCK:
        with immediate_transaction(conn):
            order = fetch_one(
                conn, "SELECT * FROM shadow_isolation_orders WHERE id=?", (order_id,)
            )
            if not order:
                raise TintCorrectionError("影子隔离单不存在")
            if order["status"] != "open":
                raise CorrectionConflictError(
                    f"隔离单 {order['order_no']} 状态为 {order['status']}，不能再清点齐套"
                )
            if line_no is None:
                conn.execute(
                    "UPDATE shadow_isolation_lines SET kit_flag=1 WHERE order_id=?",
                    (order_id,),
                )
            else:
                target = fetch_one(
                    conn,
                    "SELECT id FROM shadow_isolation_lines WHERE order_id=? AND line_no=?",
                    (order_id, int(line_no)),
                )
                if not target:
                    raise TintCorrectionError(f"隔离单 {order['order_no']} 没有第 {line_no} 行库存")
                conn.execute(
                    "UPDATE shadow_isolation_lines SET kit_flag=1 WHERE id=?",
                    (target["id"],),
                )
            kit_row = fetch_one(
                conn,
                "SELECT COUNT(*) AS c FROM shadow_isolation_lines WHERE order_id=? AND kit_flag=1",
                (order_id,),
            )
            conn.execute(
                "UPDATE shadow_isolation_orders SET kit_lines=? WHERE id=?",
                (int(kit_row["c"]), order_id),
            )
            order = fetch_one(
                conn, "SELECT * FROM shadow_isolation_orders WHERE id=?", (order_id,)
            )
            return {"ok": True, "order": dict(order), "actor": actor}


def complete_shadow_isolation(conn: Any, *, order_id: int, actor: str) -> dict[str, Any]:
    """乙路径第二步：齐套后原子升正为正式影子隔离，并在同一事务摘出可售。"""
    actor = (actor or "unknown").strip() or "unknown"
    with _CORRECTION_LOCK:
        with immediate_transaction(conn):
            order = fetch_one(
                conn, "SELECT * FROM shadow_isolation_orders WHERE id=?", (order_id,)
            )
            if not order:
                raise TintCorrectionError("影子隔离单不存在")
            if order["status"] == "promoted":
                raise CorrectionConflictError("隔离单已齐套升正，请勿重复提交")
            if order["status"] != "open":
                raise TintCorrectionError(f"隔离单状态 {order['status']}，无法升正")

            lines = fetch_all(
                conn,
                "SELECT * FROM shadow_isolation_lines WHERE order_id=? ORDER BY line_no",
                (order_id,),
            )
            if not lines:
                raise TintCorrectionError("隔离单没有库存行，无法齐套升正")
            missing = [int(line["line_no"]) for line in lines if not line["kit_flag"]]
            if missing:
                raise IsolationKitError(
                    f"隔离单 {order['order_no']} 未齐套：第 {','.join(map(str, missing))} "
                    f"行尚未清点（{len(lines) - len(missing)}/{len(lines)}）"
                )

            now = _now()
            lot_id = int(order["lot_id"])
            conn.execute(
                """
                UPDATE shadow_isolation_orders
                SET status='promoted', kit_lines=?, completed_at=?
                WHERE id=?
                """,
                (len(lines), now, order_id),
            )
            conn.execute(
                "UPDATE shadow_isolation_lines SET kit_flag=1, in_shadow=1 WHERE order_id=?",
                (order_id,),
            )
            # 原子升正 + 摘出可售：批次终态、撤销可售色号、清调度可售位同事务。
            conn.execute(
                """
                UPDATE ink_lots SET
                    tint_state=?, correction_mode=?, correction_actor=?,
                    corrected_at=?, sale_color_code=NULL, updated_at=?
                WHERE id=?
                """,
                (STATE_SHADOW_ISOLATED, MODE_SHADOW, actor, now, now, lot_id),
            )
            conn.execute(
                "UPDATE dispatch_slots SET schedulable=0, marked_retail=0 WHERE lot_id=?",
                (lot_id,),
            )
            conn.execute(
                "INSERT INTO tint_corrections(lot_id, mode, reason, created_at) VALUES (?,?,?,?)",
                (
                    lot_id,
                    MODE_SHADOW,
                    f"隔离单 {order['order_no']} 齐套（{len(lines)} 行），"
                    "原子升正为正式影子隔离并摘除可售",
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO board_audit(lot_id, from_column, to_column, actor, detail, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    lot_id,
                    "可调度",
                    "可调度",
                    actor,
                    f"乙路径齐套升正：隔离单 {order['order_no']} 全部 {len(lines)} 行齐套，"
                    "批次原子转为正式影子隔离，可售位已摘除",
                    now,
                ),
            )

            final_order = fetch_one(
                conn, "SELECT * FROM shadow_isolation_orders WHERE id=?", (order_id,)
            )
            return {
                "ok": True,
                "mode": MODE_SHADOW,
                "lot_id": lot_id,
                "tint_state": STATE_SHADOW_ISOLATED,
                "order": dict(final_order),
                "committed_at": now,
            }


# ---------------------------------------------------------------------------
# inkgrind-10 事故现场播种（供种子装载与 race_ig_f10_tint_duel.py 使用）
# 与 tests/ig_f10_support.py 的契约场景保持同一组数值与状态。
# ---------------------------------------------------------------------------

SEED_LOT_CODE = "inkgrind-10"
SEED_HUE = "琥珀金"
SEED_SALE_CODE = "AG-AMBER-10"
SEED_ACTOR = "mixer01"
SEED_KETTLE_NO = 1
_SEED_INCIDENT_TS = "2026-12-06T07:30:00+00:00"
_SEED_HALF_TS = "2026-12-06T07:42:00+00:00"


def seed_inkgrind10_incident(conn: Any) -> dict[str, Any]:
    """在已初始化 F10 表结构的库中复现「错色既半冲又仍可售」事故现场。

    幂等：每次调用先清掉 inkgrind-10 的旧痕迹再重建，便于竞赛脚本多轮决斗。
    """
    old = fetch_one(conn, "SELECT id FROM ink_lots WHERE lot_code=?", (SEED_LOT_CODE,))
    if old:
        old_id = old["id"]
        for sql in (
            "DELETE FROM reversal_ledger WHERE lot_id=?",
            "DELETE FROM shadow_isolation_lines WHERE lot_id=?",
            "DELETE FROM shadow_isolation_orders WHERE lot_id=?",
            "DELETE FROM stock_lines WHERE lot_id=?",
            "DELETE FROM board_audit WHERE lot_id=?",
            "DELETE FROM tint_corrections WHERE lot_id=?",
            "DELETE FROM swatch_board WHERE lot_id=?",
            "DELETE FROM feed_registrations WHERE lot_id=?",
            "DELETE FROM dispatch_slots WHERE lot_id=?",
            "DELETE FROM ink_lots WHERE id=?",
        ):
            conn.execute(sql, (old_id,))
        conn.execute(
            "UPDATE kettle_units SET occupied_lot_id=NULL WHERE kettle_no=?",
            (SEED_KETTLE_NO,),
        )

    cur = conn.execute(
        """
        INSERT INTO ink_lots (
            lot_code, hue_name, board_column, kettle_no, trial_batch, sale_color_code,
            formula_locked, fineness_pass, fineness_hegman, viscosity_pass,
            release_stamped, grind_timer_started,
            tint_state, correction_mode, tint_reason, correction_actor, corrected_at,
            notes, created_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            SEED_LOT_CODE,
            SEED_HUE,
            "可调度",
            SEED_KETTLE_NO,
            0,
            SEED_SALE_CODE,
            1,
            1,
            7.6,
            1,
            1,
            1,
            STATE_WRONG_TINT,
            None,
            "琥珀金色相错调：实测偏红偏暗，偏离琥珀金参照 L72/a8/b48，错色仍挂可售队列",
            SEED_ACTOR,
            None,
            "F10 事故批次：首轮冲销非原子，仅 1/2 库存行落正式分录",
            _SEED_INCIDENT_TS,
            _SEED_INCIDENT_TS,
        ),
    )
    lot_id = int(cur.lastrowid)

    conn.execute(
        """
        INSERT INTO dispatch_slots(lot_id, schedulable, marked_retail, priority, window_start, window_end)
        VALUES (?,?,?,?,?,?)
        """,
        (lot_id, 1, 1, 7, "06:00", "14:00"),
    )
    conn.execute(
        """
        INSERT INTO swatch_board (
            lot_id, target_l, target_a, target_b, measured_l, measured_a, measured_b,
            delta_e, compared_at, approved
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        (lot_id, 72.0, 8.0, 48.0, 61.5, 21.0, 22.0, 27.3, _SEED_INCIDENT_TS, 0),
    )

    line_ids: dict[int, int] = {}
    for line_no, ref, qty, disposition in (
        (1, "INKGRIND10-BARREL-A-500G", 500.0, "reversal_posted"),
        (2, "INKGRIND10-BARREL-B-500G", 500.0, "active"),
    ):
        line_cur = conn.execute(
            """
            INSERT INTO stock_lines(lot_id, line_no, stock_ref, quantity_g, disposition, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            (lot_id, line_no, ref, qty, disposition, _SEED_INCIDENT_TS),
        )
        line_ids[line_no] = int(line_cur.lastrowid)

    conn.execute(
        """
        INSERT INTO reversal_ledger (
            lot_id, line_id, line_no, entry_seq, quantity_g, status,
            reason, actor, idempotency_key, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        (
            lot_id,
            line_ids[1],
            1,
            1,
            500.0,
            "posted",
            "琥珀金错调首轮冲销（半截：仅 A 桶 500g 入正式分录）",
            SEED_ACTOR,
            f"{SEED_LOT_CODE}:line-1:seed-half",
            _SEED_HALF_TS,
        ),
    )
    conn.execute(
        "INSERT INTO tint_corrections(lot_id, mode, reason, created_at) VALUES (?,?,?,?)",
        (lot_id, MODE_WRITEOFF, "琥珀金错调整批冲销首轮，事务中断只落一半", _SEED_HALF_TS),
    )
    conn.execute(
        """
        INSERT INTO board_audit(lot_id, from_column, to_column, actor, detail, created_at)
        VALUES (?,?,?,?,?,?)
        """,
        (
            lot_id,
            "可调度",
            "可调度",
            SEED_ACTOR,
            "发现琥珀金错调；首轮冲销只完成 A 桶 500g，可售位未摘除",
            _SEED_HALF_TS,
        ),
    )
    conn.execute(
        "UPDATE kettle_units SET occupied_lot_id=? WHERE kettle_no=?",
        (lot_id, SEED_KETTLE_NO),
    )
    conn.commit()
    return {"lot_id": lot_id, "line_ids": line_ids, "total_quantity_g": 1000.0}
