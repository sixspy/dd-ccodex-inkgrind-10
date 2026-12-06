"""ig_f10（编号 inkgrind-10 · 错调琥珀金）TDD 共享场景与查询辅助。

本模块只负责在 pytest 临时库中复现题面事故现场：

- 批次 ``inkgrind-10`` / 琥珀金 / 看板「可调度」栏 / 可售色号 ``AG-AMBER-10``；
- 两条库存行各 500g（合计 1000g），第一条已有一笔**正式冲销分录**——即「冲了一半」；
- 调度可售位 ``schedulable=1 / marked_retail=1``，队列里仍挂着该错色批次；
- 色样实验室留着一条 ΔE 极大、未批准的错调色样。

测试先于实现编写：红阶段应用尚不知道 F10 新表/新列，这里用与实现契约一致的
DDL 把事故表建出来；绿阶段 ``backend.sqlite_boot`` 的规范 DDL 与之一致，
``CREATE TABLE IF NOT EXISTS`` / 列存在检查保证两边不冲突。
"""

from __future__ import annotations

import sqlite3
from typing import Any

LOT_CODE = "inkgrind-10"
HUE_NAME = "琥珀金"
SALE_CODE = "AG-AMBER-10"
ACTOR = "mixer01"
KETTLE_NO = 1

INCIDENT_TS = "2026-12-06T07:30:00+00:00"
HALF_TS = "2026-12-06T07:42:00+00:00"

# ink_lots 上的 F10 处置投影列（实现侧会在规范建表与迁移中拥有同样的列）。
F10_INK_COLUMNS: list[tuple[str, str]] = [
    ("tint_state", "TEXT NOT NULL DEFAULT 'ok'"),
    ("correction_mode", "TEXT"),
    ("tint_reason", "TEXT"),
    ("correction_actor", "TEXT"),
    ("corrected_at", "TEXT"),
]

# 契约表：库存行 / 正式冲销分录 / 影子隔离单 / 影子隔离行。
F10_DDL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS stock_lines (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lot_id INTEGER NOT NULL,
        line_no INTEGER NOT NULL,
        stock_ref TEXT NOT NULL,
        quantity_g REAL NOT NULL CHECK(quantity_g > 0),
        disposition TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL,
        UNIQUE(lot_id, line_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reversal_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lot_id INTEGER NOT NULL,
        line_id INTEGER,
        line_no INTEGER NOT NULL,
        entry_seq INTEGER NOT NULL,
        quantity_g REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'posted',
        reason TEXT NOT NULL,
        actor TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shadow_isolation_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_no TEXT NOT NULL UNIQUE,
        lot_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL,
        total_lines INTEGER NOT NULL,
        kit_lines INTEGER NOT NULL DEFAULT 0,
        reason TEXT NOT NULL,
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL,
        completed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shadow_isolation_lines (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        lot_id INTEGER NOT NULL,
        line_no INTEGER NOT NULL,
        stock_ref TEXT NOT NULL,
        quantity_g REAL NOT NULL,
        kit_flag INTEGER NOT NULL DEFAULT 0,
        in_shadow INTEGER NOT NULL DEFAULT 0,
        UNIQUE(order_id, line_no)
    )
    """,
]


def ensure_f10_schema(conn: sqlite3.Connection) -> None:
    """补齐 F10 契约列/表（红阶段测试自建；绿阶段与应用 DDL 同构）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ink_lots)").fetchall()}
    for name, decl in F10_INK_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE ink_lots ADD COLUMN {name} {decl}")
    for ddl in F10_DDL:
        conn.execute(ddl)
    conn.commit()


def _lot_id(conn: sqlite3.Connection, lot_code: str = LOT_CODE) -> int | None:
    row = conn.execute("SELECT id FROM ink_lots WHERE lot_code=?", (lot_code,)).fetchone()
    return int(row[0]) if row else None


def wipe_incident(conn: sqlite3.Connection) -> None:
    """清掉 inkgrind-10 的全部 F10 痕迹，便于同库多轮竞态重置。"""
    lot_id = _lot_id(conn)
    if lot_id is None:
        return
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
        conn.execute(sql, (lot_id,))
    conn.execute("UPDATE kettle_units SET occupied_lot_id=NULL WHERE kettle_no=?", (KETTLE_NO,))
    conn.commit()


def seed_inkgrind10(conn: sqlite3.Connection, *, half_reversal: bool = True) -> dict[str, Any]:
    """复现「错色既半冲又仍可售」的 inkgrind-10 事故现场。"""
    ensure_f10_schema(conn)
    wipe_incident(conn)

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
            LOT_CODE,
            HUE_NAME,
            "可调度",
            KETTLE_NO,
            0,
            SALE_CODE,
            1,
            1,
            7.6,
            1,
            1,
            1,
            # 事故批次的读模型停在 wrong_tint：首轮半截冲销从未把批次状态推进到终态
            "wrong_tint",
            None,
            "琥珀金色相错调：实测偏红偏暗，偏离琥珀金参照 L72/a8/b48，错色仍挂可售队列",
            ACTOR,
            None,
            "F10 事故批次：首轮冲销非原子，仅 1/2 库存行落正式分录",
            INCIDENT_TS,
            INCIDENT_TS,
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

    # 错调色样：目标琥珀金参照 vs 实测严重偏离（ΔE≈27.3，未批准）。
    conn.execute(
        """
        INSERT INTO swatch_board (
            lot_id, target_l, target_a, target_b, measured_l, measured_a, measured_b,
            delta_e, compared_at, approved
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        (lot_id, 72.0, 8.0, 48.0, 61.5, 21.0, 22.0, 27.3, INCIDENT_TS, 0),
    )

    line_ids: dict[int, int] = {}
    for line_no, ref, qty, disposition in (
        (1, "INKGRIND10-BARREL-A-500G", 500.0, "reversal_posted" if half_reversal else "active"),
        (2, "INKGRIND10-BARREL-B-500G", 500.0, "active"),
    ):
        line_cur = conn.execute(
            """
            INSERT INTO stock_lines(lot_id, line_no, stock_ref, quantity_g, disposition, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            (lot_id, line_no, ref, qty, disposition, INCIDENT_TS),
        )
        line_ids[line_no] = int(line_cur.lastrowid)

    if half_reversal:
        # 半截正式冲销：只有 A 桶 500g 落了正式分录，B 桶 500g 没有。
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
                ACTOR,
                f"{LOT_CODE}:line-1:seed-half",
                HALF_TS,
            ),
        )
        conn.execute(
            """
            INSERT INTO tint_corrections(lot_id, mode, reason, created_at)
            VALUES (?,?,?,?)
            """,
            (lot_id, "full_writeoff", "琥珀金错调整批冲销首轮，事务中断只落一半", HALF_TS),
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
            ACTOR,
            "发现琥珀金错调；首轮冲销只完成 A 桶 500g，可售位未摘除",
            HALF_TS,
        ),
    )
    # 错色批次仍占着分散釜甲——五页核查之「分散釜有没有继续投这支错色」。
    conn.execute(
        "UPDATE kettle_units SET occupied_lot_id=? WHERE kettle_no=?",
        (lot_id, KETTLE_NO),
    )
    conn.commit()

    return {
        "lot_id": lot_id,
        "line_ids": line_ids,
        "total_quantity_g": 1000.0,
        "half_quantity_g": 500.0,
    }


# ---------------------------------------------------------------------------
# 故障注入：用 SQLite 触发器在事务内部制造中途失败，验证原子回滚。
# ---------------------------------------------------------------------------

def add_ledger_insert_failure_trigger(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TRIGGER IF EXISTS ig10_fail_ledger_insert")
    conn.execute(
        """
        CREATE TRIGGER ig10_fail_ledger_insert
        BEFORE INSERT ON reversal_ledger
        BEGIN
            SELECT RAISE(ABORT, 'injected-ledger-failure');
        END
        """
    )
    conn.commit()


def add_slot_update_failure_trigger(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TRIGGER IF EXISTS ig10_fail_slot_update")
    conn.execute(
        """
        CREATE TRIGGER ig10_fail_slot_update
        BEFORE UPDATE ON dispatch_slots
        BEGIN
            SELECT RAISE(ABORT, 'injected-slot-failure');
        END
        """
    )
    conn.commit()


def drop_failure_triggers(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TRIGGER IF EXISTS ig10_fail_ledger_insert")
    conn.execute("DROP TRIGGER IF EXISTS ig10_fail_slot_update")
    conn.commit()


# ---------------------------------------------------------------------------
# 数据库查询辅助
# ---------------------------------------------------------------------------

def fetch_lot(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    return conn.execute("SELECT * FROM ink_lots WHERE id=?", (lot_id,)).fetchone()


def fetch_slot(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    return conn.execute("SELECT * FROM dispatch_slots WHERE lot_id=?", (lot_id,)).fetchone()


def ledger_rows(conn: sqlite3.Connection, lot_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM reversal_ledger WHERE lot_id=? ORDER BY id", (lot_id,)
    ).fetchall()]


def stock_lines(conn: sqlite3.Connection, lot_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM stock_lines WHERE lot_id=? ORDER BY line_no", (lot_id,)
    ).fetchall()]


def shadow_orders(conn: sqlite3.Connection, lot_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM shadow_isolation_orders WHERE lot_id=? ORDER BY id", (lot_id,)
    ).fetchall()]


def shadow_lines(conn: sqlite3.Connection, order_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM shadow_isolation_lines WHERE order_id=? ORDER BY line_no", (order_id,)
    ).fetchall()]


# ---------------------------------------------------------------------------
# HTTP 读模型辅助（三个服务各自的页面口径）
# ---------------------------------------------------------------------------

def find_queue_row(client: Any, headers: dict[str, str]) -> dict[str, Any] | None:
    r = client.get("/api/dispatch/queue", headers=headers)
    assert r.status_code == 200, r.text
    for row in r.json()["queue"]:
        if row["lot_code"] == LOT_CODE:
            return row
    return None


def find_tint_mark(client: Any, headers: dict[str, str]) -> dict[str, Any] | None:
    r = client.get("/api/lab/tint-board", headers=headers)
    assert r.status_code == 200, r.text
    for row in r.json()["marks"]:
        if row["lot_code"] == LOT_CODE:
            return row
    return None


def find_board_card(client: Any, headers: dict[str, str]) -> dict[str, Any] | None:
    r = client.get("/api/board", headers=headers)
    assert r.status_code == 200, r.text
    for col in r.json()["columns"]:
        for card in col["cards"]:
            if card["lot_code"] == LOT_CODE:
                return card
    return None


def feed_wrong_tint(client: Any, headers: dict[str, str], lot_id: int) -> Any:
    return client.post(
        f"/api/kettles/{KETTLE_NO}/feed",
        headers=headers,
        json={
            "lot_id": lot_id,
            "channel": "A",
            "wet_weight_g": 120.0,
            "solvent_reduction_g": 8.0,
            "same_pen_aligned": True,
        },
    )
