"""乙路径失败测：``ig_f10_shadow_mix_yi`` —— inkgrind-10 错色整批影子隔离。

正确性口径（乙）：
    错色**整批**迁入影子隔离匣（全部库存行进隔离单）；隔离单**齐套**后在同一
    事务内原子「升正」为正式影子隔离处置并摘出可售。乙路不得写正式冲销分录，
    与甲路口径不得混用。

红阶段本文件先跑红；实现后转绿，并断言色样实验室的错色标记、调度队列可售位、
研磨看板批次状态、分散釜投料拦截四处一致。
"""

from __future__ import annotations

import pytest

from backend.sqlite_boot import get_database
from ig_f10_support import (
    ACTOR,
    add_slot_update_failure_trigger,
    drop_failure_triggers,
    feed_wrong_tint,
    fetch_lot,
    fetch_slot,
    find_board_card,
    find_queue_row,
    find_tint_mark,
    ledger_rows,
    seed_inkgrind10,
    shadow_lines,
    shadow_orders,
    stock_lines,
)

YI_REASON = "琥珀金错调（inkgrind-10）：整批迁入影子隔离匣，隔离单齐套后原子升正摘售"


@pytest.fixture()
def ig10(client):
    return seed_inkgrind10(get_database().conn)


def _create_isolation(client, headers: dict[str, str], lot_id: int, reason: str = YI_REASON):
    return client.post(
        "/api/lab/shadow-isolation",
        headers=headers,
        json={"lot_id": lot_id, "reason": reason},
    )


def _kit_all(client, headers: dict[str, str], order_id: int, line_nos=(1, 2)):
    for line_no in line_nos:
        r = client.post(
            f"/api/lab/shadow-isolation/{order_id}/kit",
            headers=headers,
            json={"line_no": line_no},
        )
        assert r.status_code == 200, r.text


def test_yi_repro_lab_still_displays_wrong_tint_as_sellable(client, auth_headers, ig10):
    """失败测乙目标：红阶段色样实验室没有错色标记视图，错色仍被显示成可售。"""
    mark = find_tint_mark(client, auth_headers)
    assert mark is not None, "色样实验室必须提供错色标记视图 /api/lab/tint-board"
    assert mark["lot_code"] == "inkgrind-10"
    assert mark["wrong_tint"] is True
    assert mark["tint_state"] == "wrong_tint"
    # 事故口径：错色此刻仍被实验室投影成「可售」——这正是要消灭的状态。
    assert mark["sellable"] is True


def test_yi_shadow_isolate_whole_batch_kit_then_atomic_promote(client, auth_headers, ig10):
    conn = get_database().conn

    r = _create_isolation(client, auth_headers, ig10["lot_id"])
    assert r.status_code == 200, f"乙路建隔离单应成功: {r.text}"
    order = r.json()["order"]
    order_id = order["id"]
    assert order["order_no"].startswith("SHADOW-")
    assert order["status"] == "open"
    assert order["total_lines"] == 2, "必须整批（两条库存行）入匣，不许只隔一半"
    assert order["kit_lines"] == 0
    assert order["actor"] == ACTOR

    lines = shadow_lines(conn, order_id)
    assert len(lines) == 2
    assert {line["line_no"] for line in lines} == {1, 2}
    assert all(line["in_shadow"] == 1 for line in lines)
    assert {line["stock_ref"] for line in lines} == {
        "INKGRIND10-BARREL-A-500G",
        "INKGRIND10-BARREL-B-500G",
    }
    assert {line["disposition"] for line in stock_lines(conn, ig10["lot_id"])} == {"shadow_box"}

    lot = fetch_lot(conn, ig10["lot_id"])
    assert lot["tint_state"] == "shadow_isolating"
    assert lot["correction_mode"] == "shadow_isolate"
    assert lot["correction_actor"] == ACTOR

    # 齐套升正之前，**正式**可售位保持不变（摘售与升正绑定在齐套事务里）。
    slot = fetch_slot(conn, ig10["lot_id"])
    assert slot["schedulable"] == 1 and slot["marked_retail"] == 1

    # 但影子匣中的批次已不得再出现在调度可售队列，实验室可售投影也必须翻为 False。
    assert find_queue_row(client, auth_headers) is None
    mark = find_tint_mark(client, auth_headers)
    assert mark["sellable"] is False
    assert mark["order_status"] == "open"
    assert mark["kit_lines"] == 0 and mark["total_lines"] == 2

    # 未齐套：禁止原子升正。
    incomplete = client.post(
        f"/api/lab/shadow-isolation/{order_id}/complete", headers=auth_headers, json={}
    )
    assert incomplete.status_code == 422, incomplete.text
    assert "齐套" in incomplete.json()["detail"]
    assert shadow_orders(conn, ig10["lot_id"])[0]["status"] == "open"
    assert fetch_lot(conn, ig10["lot_id"])["tint_state"] == "shadow_isolating"

    # 逐行齐套清点。
    _kit_all(client, auth_headers, order_id)
    order_mid = shadow_orders(conn, ig10["lot_id"])[0]
    assert order_mid["kit_lines"] == 2

    # 齐套后原子升正 + 摘出可售（同一事务）。
    promoted = client.post(
        f"/api/lab/shadow-isolation/{order_id}/complete", headers=auth_headers, json={}
    )
    assert promoted.status_code == 200, promoted.text
    final_order = promoted.json()["order"]
    assert final_order["status"] == "promoted"
    assert final_order["kit_lines"] == 2
    assert final_order["completed_at"]

    lot2 = fetch_lot(conn, ig10["lot_id"])
    slot2 = fetch_slot(conn, ig10["lot_id"])
    assert lot2["tint_state"] == "shadow_isolated"
    assert lot2["correction_mode"] == "shadow_isolate"
    assert lot2["correction_actor"] == ACTOR
    assert lot2["corrected_at"]
    assert not lot2["sale_color_code"]
    assert slot2["schedulable"] == 0 and slot2["marked_retail"] == 0

    # 口径不混用：乙路不得新增正式冲销分录；种子里那笔半截旧账原样保留（仍只有 1 笔）。
    posted = [r for r in ledger_rows(conn, ig10["lot_id"]) if r["status"] == "posted"]
    assert len(posted) == 1
    assert posted[0]["idempotency_key"] == "inkgrind-10:line-1:seed-half"

    # 三个服务读模型一致 + 釜停投。
    mark2 = find_tint_mark(client, auth_headers)
    assert mark2["tint_state"] == "shadow_isolated"
    assert mark2["sellable"] is False
    assert mark2["order_status"] == "promoted"

    card = find_board_card(client, auth_headers)
    assert card is not None
    assert card["tint"]["state"] == "shadow_isolated"
    assert card["tint"]["sellable"] is False

    assert find_queue_row(client, auth_headers) is None

    feed = feed_wrong_tint(client, auth_headers, ig10["lot_id"])
    assert feed.status_code == 422, feed.text
    assert "错色" in feed.json().get("detail", "") or "隔离" in feed.json().get("detail", "")

    # 清洗完成不改变影子隔离处置。
    wash = client.post(
        "/api/wash/complete", headers=auth_headers, json={"kettle_no": 1, "passed": True}
    )
    assert wash.status_code == 200
    assert fetch_lot(conn, ig10["lot_id"])["tint_state"] == "shadow_isolated"


def test_yi_promote_failure_rolls_back_atomically(client, auth_headers, ig10):
    """齐套升正事务中途故障：隔离单仍 open、批次仍 isolating、正式可售位不变。"""
    conn = get_database().conn
    r = _create_isolation(client, auth_headers, ig10["lot_id"])
    assert r.status_code == 200, r.text
    order_id = r.json()["order"]["id"]
    _kit_all(client, auth_headers, order_id)

    add_slot_update_failure_trigger(conn)
    resp = None
    try:
        resp = client.post(
            f"/api/lab/shadow-isolation/{order_id}/complete",
            headers=auth_headers,
            json={},
        )
    except Exception:
        resp = None
    if resp is not None:
        assert resp.status_code >= 500, resp.text
    drop_failure_triggers(conn)

    order = shadow_orders(conn, ig10["lot_id"])[0]
    assert order["status"] == "open", "升正事务回滚后隔离单必须仍是 open"
    lot = fetch_lot(conn, ig10["lot_id"])
    slot = fetch_slot(conn, ig10["lot_id"])
    assert lot["tint_state"] == "shadow_isolating"
    assert slot["schedulable"] == 1 and slot["marked_retail"] == 1

    # 故障解除后重新齐套升正，整批隔离正常落地。
    ok = client.post(
        f"/api/lab/shadow-isolation/{order_id}/complete", headers=auth_headers, json={}
    )
    assert ok.status_code == 200, ok.text
    assert shadow_orders(conn, ig10["lot_id"])[0]["status"] == "promoted"
    assert fetch_lot(conn, ig10["lot_id"])["tint_state"] == "shadow_isolated"
