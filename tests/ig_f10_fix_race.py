"""争用失败测：``ig_f10_fix_race`` —— 冲销（甲）与隔离（乙）双路并发提交。

题面断言：两路同时提交时，旧实现会**各自都改了正式可售**（甲清可售标记、
乙改看板/标记），最终冲一半再隔离一半。本测要求：

1. 同一批次的两路并发请求恰好一路成功（200），另一路被争用守卫拒绝
   （409/422）；
2. 落库终态只能是「整批冲销 writeoff_posted」或「影子隔离中 shadow_isolating
   （随后可齐套升正为 shadow_isolated）」之一，不得出现冲销分录与隔离单并存；
3. 多轮重复决斗结论一致。

真实双请求 HTTP 脚本见仓库根目录 ``race_ig_f10_tint_duel.py``（打活的
uvicorn 服务）；本文件用 TestClient + 线程屏障在 pytest 内复现争用。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.sqlite_boot import get_database
from ig_f10_support import (
    fetch_lot,
    fetch_slot,
    ledger_rows,
    seed_inkgrind10,
    shadow_lines,
    shadow_orders,
    stock_lines,
)

JIA_REASON = "竞态决斗：甲路整批冲销 inkgrind-10"
YI_REASON = "竞态决斗：乙路影子隔离 inkgrind-10"


@pytest.fixture()
def ig10(client):
    return seed_inkgrind10(get_database().conn)


def _duel_once(client, headers: dict[str, str], lot_id: int):
    """屏障对齐后两个线程同时发冲销 / 隔离请求，返回 [(route, status, json), ...]。"""
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, int, dict]] = []

    def run(route: str, method_path: str, payload: dict):
        barrier.wait(timeout=15)
        resp = client.post(method_path, headers=headers, json=payload)
        try:
            body = resp.json()
        except Exception:
            body = {"_text": resp.text}
        outcomes.append((route, resp.status_code, body))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(run, "jia", "/api/dispatch/tint-reversal",
                         {"lot_id": lot_id, "reason": JIA_REASON}),
            pool.submit(run, "yi", "/api/lab/shadow-isolation",
                         {"lot_id": lot_id, "reason": YI_REASON}),
        ]
        for fut in futs:
            fut.result(timeout=30)
    return sorted(outcomes, key=lambda x: x[0])


def _assert_single_disposition(conn, lot_id: int) -> str:
    """校验整批口径唯一，返回赢家路径 'jia' / 'yi'。"""
    lot = fetch_lot(conn, lot_id)
    slot = fetch_slot(conn, lot_id)
    state = lot["tint_state"]
    assert state in ("writeoff_posted", "shadow_isolating"), f"出现混合/未知状态: {state}"

    orders = shadow_orders(conn, lot_id)
    posted = [r for r in ledger_rows(conn, lot_id) if r["status"] == "posted"]

    if state == "writeoff_posted":
        assert orders == [], "甲路冲销成功时不得存在影子隔离单（禁止混用）"
        assert slot["schedulable"] == 0 and slot["marked_retail"] == 0, "甲路必须摘掉正式可售"
        assert len(posted) == 2 and sum(r["quantity_g"] for r in posted) == 1000.0
        assert {line["disposition"] for line in stock_lines(conn, lot_id)} == {"reversal_posted"}
        return "jia"

    # state == shadow_isolating：乙路建单成功，整批两行入匣。
    assert len(orders) == 1 and orders[0]["status"] == "open"
    lines = shadow_lines(conn, orders[0]["id"])
    assert len(lines) == 2 and all(line["in_shadow"] == 1 for line in lines)
    # 乙路建单阶段不得动正式可售位、不得写正式冲销分录。
    assert slot["schedulable"] == 1 and slot["marked_retail"] == 1
    assert len(posted) == 1 and posted[0]["idempotency_key"] == "inkgrind-10:line-1:seed-half"
    assert {line["disposition"] for line in stock_lines(conn, lot_id)} == {"shadow_box"}
    return "yi"


def _finish_yi_if_needed(client, headers, conn, lot_id: int, winner: str) -> None:
    if winner != "yi":
        return
    order_id = shadow_orders(conn, lot_id)[0]["id"]
    for line_no in (1, 2):
        kit = client.post(
            f"/api/lab/shadow-isolation/{order_id}/kit",
            headers=headers,
            json={"line_no": line_no},
        )
        assert kit.status_code == 200, kit.text
    done = client.post(
        f"/api/lab/shadow-isolation/{order_id}/complete", headers=headers, json={}
    )
    assert done.status_code == 200, done.text
    lot = fetch_lot(conn, lot_id)
    slot = fetch_slot(conn, lot_id)
    assert lot["tint_state"] == "shadow_isolated"
    assert slot["schedulable"] == 0 and slot["marked_retail"] == 0


def test_race_dual_submit_only_one_path_wins(client, auth_headers, ig10):
    results = _duel_once(client, auth_headers, ig10["lot_id"])
    codes = {route: code for route, code, _ in results}
    bodies = {route: body for route, _, body in results}

    success = [route for route, code in codes.items() if code == 200]
    rejected = [route for route, code in codes.items() if code in (409, 422)]
    assert len(success) == 1, f"两路并发不得同时成功并各自改写可售: {results}"
    assert len(rejected) == 1, f"负路必须被争用守卫拒绝(409/422): {results}"
    assert set(codes.values()) <= {200, 409, 422}, results

    conn = get_database().conn
    winner = _assert_single_disposition(conn, ig10["lot_id"])
    assert success[0] == winner, f"HTTP 成功路 {success} 与落库终态 {winner} 不一致: {bodies}"

    # 无论哪条路赢，都能收敛到完整终态：乙赢则齐套升正、摘出可售。
    _finish_yi_if_needed(client, auth_headers, conn, ig10["lot_id"], winner)


@pytest.mark.parametrize("round_no", range(3))
def test_race_repeated_duels_never_half_mix(client, auth_headers, round_no):
    """同一进程内连续三轮重置 + 并发决斗，每轮都必须单一口径收敛。"""
    conn = get_database().conn
    seed = seed_inkgrind10(conn)
    results = _duel_once(client, auth_headers, seed["lot_id"])

    ok_count = sum(1 for _, code, _ in results if code == 200)
    assert ok_count == 1, f"第 {round_no + 1} 轮出现 {ok_count} 个成功路: {results}"

    winner = _assert_single_disposition(conn, seed["lot_id"])
    _finish_yi_if_needed(client, auth_headers, conn, seed["lot_id"], winner)

    lot = fetch_lot(conn, seed["lot_id"])
    assert lot["tint_state"] in ("writeoff_posted", "shadow_isolated")
    if winner == "yi":
        assert lot["tint_state"] == "shadow_isolated"
    else:
        assert lot["tint_state"] == "writeoff_posted"
