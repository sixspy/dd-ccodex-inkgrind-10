"""甲路径失败测：``ig_f10_reversal_jia`` —— 错调琥珀金 inkgrind-10 整批冲销。

正确性口径（甲）：
    整批冲销把「错色库存（全部库存行 / 全量克数）」与「可售标记」纳入**同一
    数据库事务**；冲销未完成则本次正式冲销分录零改、可售位原样、队列仍可见。

红阶段约定：本文件先于实现编写并 ``pytest`` 见红；实现后必须转绿，且断言同时
覆盖调度队列服务、色样实验室服务、研磨看板服务三个读模型，不允许单点假绿。
"""

from __future__ import annotations

import pytest

from backend.sqlite_boot import get_database
from ig_f10_support import (
    ACTOR,
    add_ledger_insert_failure_trigger,
    feed_wrong_tint,
    fetch_lot,
    fetch_slot,
    find_board_card,
    find_queue_row,
    find_tint_mark,
    ledger_rows,
    seed_inkgrind10,
    stock_lines,
)

JIA_REASON = "琥珀金错调（inkgrind-10）：整批冲销，全量库存入正式冲销分录并摘除可售"


@pytest.fixture()
def ig10(client):
    """每个用例一个全新临时库，复现「半冲 + 仍可售」事故现场。"""
    return seed_inkgrind10(get_database().conn)


def _post_jia(client, headers: dict[str, str], lot_id: int, reason: str = JIA_REASON):
    return client.post(
        "/api/dispatch/tint-reversal",
        headers=headers,
        json={"lot_id": lot_id, "reason": reason},
    )


def test_jia_reproduce_half_reversed_while_still_sellable(client, auth_headers, ig10):
    """先复现事故本身：一半库存已有正式冲销分录，另一半仍挂可售队列。"""
    conn = get_database().conn

    lot = fetch_lot(conn, ig10["lot_id"])
    slot = fetch_slot(conn, ig10["lot_id"])
    assert lot["tint_state"] == "wrong_tint"
    assert slot["schedulable"] == 1
    assert slot["marked_retail"] == 1

    posted = [r for r in ledger_rows(conn, ig10["lot_id"]) if r["status"] == "posted"]
    assert len(posted) == 1, "事故现场应只有 A 桶一笔半截正式冲销分录"
    assert sum(r["quantity_g"] for r in posted) == ig10["half_quantity_g"] == 500.0

    lines = stock_lines(conn, ig10["lot_id"])
    assert [line["disposition"] for line in lines] == ["reversal_posted", "active"]
    assert sum(line["quantity_g"] for line in lines) == ig10["total_quantity_g"] == 1000.0

    # 调度队列的可售位：错色批次仍在可售队列且带着可售色号标签。
    row = find_queue_row(client, auth_headers)
    assert row is not None, "复现失败：inkgrind-10 必须仍挂在调度可售队列"
    assert row["schedulable"] is True
    assert row["marked_retail"] is True
    assert "可售" in row["label"] and "AG-AMBER-10" in row["label"]


def test_jia_full_writeoff_commits_whole_batch_in_one_transaction(client, auth_headers, ig10):
    resp = _post_jia(client, auth_headers, ig10["lot_id"])
    assert resp.status_code == 200, f"甲路整批冲销应成功: {resp.text}"
    body = resp.json()
    assert body["mode"] == "full_writeoff"
    assert body["tint_state"] == "writeoff_posted"

    conn = get_database().conn

    # 批次状态与可售标记在同一事务内落定。
    lot = fetch_lot(conn, ig10["lot_id"])
    slot = fetch_slot(conn, ig10["lot_id"])
    assert lot["tint_state"] == "writeoff_posted"
    assert lot["correction_mode"] == "full_writeoff"
    assert lot["correction_actor"] == ACTOR, "冲销必须留痕到登录操作人"
    assert lot["corrected_at"]
    assert not lot["sale_color_code"], "整批冲销后可售色号必须撤销"
    assert slot["schedulable"] == 0
    assert slot["marked_retail"] == 0

    # 整批库存：每条库存行恰好一笔正式分录，合计 1000g；种子里的半截分录不得重复。
    posted = [r for r in ledger_rows(conn, ig10["lot_id"]) if r["status"] == "posted"]
    assert len(posted) == 2
    assert sum(r["quantity_g"] for r in posted) == 1000.0
    per_line: dict[int, int] = {}
    for entry in posted:
        per_line[entry["line_no"]] = per_line.get(entry["line_no"], 0) + 1
    assert per_line == {1: 1, 2: 1}
    assert all(r["actor"] == ACTOR for r in posted)
    assert {line["disposition"] for line in stock_lines(conn, ig10["lot_id"])} == {
        "reversal_posted"
    }

    # 审计链记录是谁在做冲销。
    audits = conn.execute(
        "SELECT actor, detail FROM board_audit WHERE lot_id=? ORDER BY id",
        (ig10["lot_id"],),
    ).fetchall()
    assert any(a["actor"] == ACTOR and "冲销" in a["detail"] for a in audits)

    # 三个服务的读模型必须一致翻到终态——单点改一个服务救不活本测。
    assert find_queue_row(client, auth_headers) is None, "调度队列可售位不得再出现该错色批次"

    mark = find_tint_mark(client, auth_headers)
    assert mark is not None
    assert mark["tint_state"] == "writeoff_posted"
    assert mark["wrong_tint"] is True
    assert mark["sellable"] is False, "色样实验室不得再把整批冲销的错色显示成可售"

    card = find_board_card(client, auth_headers)
    assert card is not None
    assert card["tint"]["state"] == "writeoff_posted"
    assert card["tint"]["sellable"] is False

    # 分散釜不得继续投这支错色。
    feed = feed_wrong_tint(client, auth_headers, ig10["lot_id"])
    assert feed.status_code == 422, feed.text
    detail = feed.json().get("detail", "")
    assert "错色" in detail or "冲销" in detail
    feed_count = conn.execute(
        "SELECT COUNT(*) AS c FROM feed_registrations WHERE lot_id=?",
        (ig10["lot_id"],),
    ).fetchone()["c"]
    assert feed_count == 0

    # 清洗闸完成只代表釜清洗，绝不能被当成冲销完成。
    wash = client.post(
        "/api/wash/complete",
        headers=auth_headers,
        json={"kettle_no": 1, "passed": True},
    )
    assert wash.status_code == 200, wash.text
    lot_after_wash = fetch_lot(conn, ig10["lot_id"])
    assert lot_after_wash["tint_state"] == "writeoff_posted"
    assert slot["schedulable"] == 0
    assert len([r for r in ledger_rows(conn, ig10["lot_id"]) if r["status"] == "posted"]) == 2


def test_jia_failed_midway_leaves_zero_new_formal_entries(client, auth_headers, ig10):
    """冲销中途失败（触发器制造分录写入故障）：事务回滚，正式分录零改、可售原样。"""
    conn = get_database().conn
    add_ledger_insert_failure_trigger(conn)
    before = ledger_rows(conn, ig10["lot_id"])

    # 注入的是底层写入故障：路由未兜底时 TestClient 会原样抛出服务端异常；
    # 若路由把它转成响应，则必须是 5xx，绝不能是 200/404。
    resp = None
    try:
        resp = _post_jia(client, auth_headers, ig10["lot_id"])
    except Exception:
        resp = None
    if resp is not None:
        assert resp.status_code >= 500, resp.text

    after = ledger_rows(conn, ig10["lot_id"])
    assert len(after) == len(before) == 1, "失败的冲销尝试不得留下任何新的正式冲销分录"
    assert [r["idempotency_key"] for r in after] == [r["idempotency_key"] for r in before]

    lot = fetch_lot(conn, ig10["lot_id"])
    slot = fetch_slot(conn, ig10["lot_id"])
    assert lot["tint_state"] == "wrong_tint", "回滚后批次处置状态必须停在事故态"
    assert slot["schedulable"] == 1 and slot["marked_retail"] == 1
    assert find_queue_row(client, auth_headers) is not None, "可售位必须原样保留"
