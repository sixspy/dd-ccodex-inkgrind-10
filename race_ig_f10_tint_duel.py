#!/usr/bin/env python3
"""race_ig_f10_tint_duel.py — inkgrind-10 错调琥珀金「冲销 vs 影子隔离」并发决斗脚本。

用法（先启动服务，例如）：
    /workspace/.venv/bin/uvicorn backend.main:app --port 13511

然后：
    /workspace/.venv/bin/python race_ig_f10_tint_duel.py \
        --base-url http://127.0.0.1:13511

脚本做四件事：
1. 直接在服务所用 SQLite 库中重建 inkgrind-10「半冲 + 仍可售」事故现场
   （可用 --db 指定库；--no-seed 跳过）；
2. 用线程屏障让「甲：整批冲销」与「乙：影子隔离」两个 HTTP 请求同时提交；
3. 若乙路获胜，自动逐行齐套并调用升正，使批次收敛到唯一整批终态；
4. 按题面五页核查并校验不变量，任一违背则退出码 1：
   调度队列可售位 / 色样实验室错色标记 / 研磨看板批次状态 /
   分散釜是否继续投料 / 登录操作人（谁在做冲销）。

正确性口径：要么整批冲掉，要么整批隔离，不许各做一半。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

LOT_CODE = "inkgrind-10"
USERNAME = "mixer01"
PASSWORD = "mixer01"


# ---------------------------------------------------------------------------
# HTTP（仅标准库）
# ---------------------------------------------------------------------------

def http_request(
    method: str,
    url: str,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text else {})
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(text)
        except json.JSONDecodeError:
            return exc.code, {"detail": text}
    except urllib.error.URLError as exc:
        return 0, {"detail": f"无法连接服务 {url}: {exc}"}


# ---------------------------------------------------------------------------
# 播种 / 直读库
# ---------------------------------------------------------------------------

def seed_incident(db_path: Path) -> dict[str, Any]:
    """通过应用自己的启动/领域函数建表并播种事故现场。"""
    import backend.sqlite_boot as boot
    from backend.cut_stubs.wrong_tint_reversal import seed_inkgrind10_incident

    conn = boot.connect(str(db_path))
    try:
        boot.init_database(conn)
        boot.migrate_f10_columns(conn)
        result = seed_inkgrind10_incident(conn)
    finally:
        conn.close()
    return result


def db_snapshot(db_path: Path, lot_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        lot = conn.execute("SELECT * FROM ink_lots WHERE id=?", (lot_id,)).fetchone()
        slot = conn.execute("SELECT * FROM dispatch_slots WHERE lot_id=?", (lot_id,)).fetchone()
        ledger = [dict(r) for r in conn.execute(
            "SELECT * FROM reversal_ledger WHERE lot_id=? ORDER BY id", (lot_id,)
        )]
        orders = [dict(r) for r in conn.execute(
            "SELECT * FROM shadow_isolation_orders WHERE lot_id=? ORDER BY id", (lot_id,)
        )]
        stock = [dict(r) for r in conn.execute(
            "SELECT * FROM stock_lines WHERE lot_id=? ORDER BY line_no", (lot_id,)
        )]
        audits = [dict(r) for r in conn.execute(
            "SELECT actor, detail, created_at FROM board_audit WHERE lot_id=? ORDER BY id", (lot_id,)
        )]
        feeds = conn.execute(
            "SELECT COUNT(*) AS c FROM feed_registrations WHERE lot_id=?", (lot_id,)
        ).fetchone()["c"]
    finally:
        conn.close()
    return {
        "lot": dict(lot) if lot else None,
        "slot": dict(slot) if slot else None,
        "ledger": ledger,
        "orders": orders,
        "stock": stock,
        "audits": audits,
        "feed_count": feeds,
    }


def resolve_lot_id(base: str, token: str) -> tuple[int | None, dict[str, Any] | None]:
    column = urllib.parse.quote("可调度")
    code, body = http_request("GET", f"{base}/api/lots?column={column}", token)
    if code != 200:
        return None, body
    for lot in body.get("lots", []):
        if lot.get("lot_code") == LOT_CODE:
            return int(lot["id"]), lot
    # 终态后批次可能不在可调度栏：全量列表兜底
    code, body = http_request("GET", f"{base}/api/lots", token)
    if code == 200:
        for lot in body.get("lots", []):
            if lot.get("lot_code") == LOT_CODE:
                return int(lot["id"]), lot
    return None, body


# ---------------------------------------------------------------------------
# 决斗
# ---------------------------------------------------------------------------

def run_duel(base: str, token: str, lot_id: int) -> dict[str, tuple[int, dict[str, Any]]]:
    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict[str, Any]]] = {}
    lock = threading.Lock()

    def worker(route: str, path: str, payload: dict[str, Any]) -> None:
        barrier.wait(timeout=15)
        status, body = http_request("POST", f"{base}{path}", token, payload)
        with lock:
            results[route] = (status, body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                worker,
                "jia",
                "/api/dispatch/tint-reversal",
                {"lot_id": lot_id, "reason": "race_ig_f10 决斗：甲路整批冲销 inkgrind-10"},
            ),
            pool.submit(
                worker,
                "yi",
                "/api/lab/shadow-isolation",
                {"lot_id": lot_id, "reason": "race_ig_f10 决斗：乙路影子隔离 inkgrind-10"},
            ),
        ]
        for fut in futures:
            fut.result(timeout=40)
    return results


def finish_yi_if_won(base: str, token: str, duel: dict[str, tuple[int, dict[str, Any]]]) -> None:
    yi_status, yi_body = duel.get("yi", (0, {}))
    if yi_status != 200:
        return
    order = yi_body.get("order") or {}
    order_id = order.get("id")
    total = int(order.get("total_lines") or 0)
    if not order_id:
        print("  [warn] 乙路返回缺少 order.id，无法齐套升正")
        return
    for line_no in range(1, total + 1):
        status, body = http_request(
            "POST", f"{base}/api/lab/shadow-isolation/{order_id}/kit", token, {"line_no": line_no}
        )
        print(f"  齐套清点 第 {line_no} 行 -> HTTP {status}")
        if status != 200:
            print(f"  [warn] 齐套失败: {body}")
            return
    status, body = http_request(
        "POST", f"{base}/api/lab/shadow-isolation/{order_id}/complete", token, {}
    )
    print(f"  隔离单 {order_id} 齐套升正 -> HTTP {status} {body.get('order', {}).get('status', body)}")


# ---------------------------------------------------------------------------
# 五页核查与裁决
# ---------------------------------------------------------------------------

class Report:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, page: str, ok: bool, detail: str) -> bool:
        self.checks.append((page, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {page}: {detail}")
        return ok

    def all_ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def five_page_audit(base: str, token: str, db_path: Path, lot_id: int, report: Report) -> bool:
    print("\n=== 五页核查：inkgrind-10 是否半冲半留 ===")

    # 页 0：登录/操作人（先取 /api/auth/me）
    me_code, me = http_request("GET", f"{base}/api/auth/me", token)
    actor = me.get("username") if me_code == 200 else "?"
    display = me.get("display_name") if me_code == 200 else "?"
    report.check(
        "登录页/操作人",
        me_code == 200 and actor == USERNAME,
        f"当前登录 {actor}（{display}）；冲销/隔离审计 actor 应均为该账号",
    )

    snap = db_snapshot(db_path, lot_id)
    lot = snap["lot"] or {}
    slot = snap["slot"] or {}
    state = lot.get("tint_state")

    # 页 1：调度队列的可售位
    q_code, qbody = http_request("GET", f"{base}/api/dispatch/queue", token)
    queue_row = next((r for r in qbody.get("queue", []) if r.get("lot_code") == LOT_CODE), None)
    inc_code, inc_body = http_request("GET", f"{base}/api/dispatch/tint-incidents", token)
    inc = next((r for r in inc_body.get("incidents", []) if r.get("lot_code") == LOT_CODE), None)
    queue_clean = queue_row is None and bool(inc) and inc.get("sellable") is False
    report.check(
        "①调度队列·可售位",
        q_code == 200 and inc_code == 200 and queue_clean,
        f"队列中残留={queue_row is not None}；处置视图 state={state} "
        f"sellable={inc.get('sellable') if inc else '?'} slot=({slot.get('schedulable')},{slot.get('marked_retail')})",
    )

    # 页 2：色样实验室的错色标记
    tb_code, tb = http_request("GET", f"{base}/api/lab/tint-board", token)
    mark = next((r for r in tb.get("marks", []) if r.get("lot_code") == LOT_CODE), None)
    lab_ok = tb_code == 200 and mark is not None and mark.get("wrong_tint") is True and mark.get("sellable") is False
    report.check(
        "②色样实验室·错色标记",
        lab_ok,
        f"tint-board HTTP {tb_code}；标记={None if not mark else (mark.get('tint_state'), mark.get('tint_label'))} "
        f"sellable={mark.get('sellable') if mark else '?'} ΔE={mark.get('swatch_delta_e') if mark else '?'}",
    )

    # 页 3：研磨看板的批次状态
    b_code, board = http_request("GET", f"{base}/api/board", token)
    card = None
    for col in board.get("columns", []):
        card = next((c for c in col.get("cards", []) if c.get("lot_code") == LOT_CODE), None)
        if card:
            break
    tint = (card or {}).get("tint") or {}
    board_ok = b_code == 200 and tint.get("state") in ("writeoff_posted", "shadow_isolated") and tint.get("sellable") is False
    report.check(
        "③研磨看板·批次状态",
        board_ok,
        f"看板卡片 tint={tint.get('state')}/{tint.get('label')} sellable={tint.get('sellable')} "
        f"board_column={card.get('board_column') if card else '缺失'}",
    )

    # 页 4：分散釜有没有继续投这支错色（主动发一笔投料，应被 422 拦截且无登记）
    k_code, kbody = http_request("GET", f"{base}/api/kettles/1", token)
    kettle = kbody.get("kettle", {})
    before_feeds = snap["feed_count"]
    f_code, fbody = http_request(
        "POST",
        f"{base}/api/kettles/1/feed",
        token,
        {"lot_id": lot_id, "channel": "A", "wet_weight_g": 120.0,
         "solvent_reduction_g": 8.0, "same_pen_aligned": True},
    )
    snap2 = db_snapshot(db_path, lot_id)
    feed_blocked = f_code == 422 and snap2["feed_count"] == before_feeds
    report.check(
        "④分散釜·继续投料拦截",
        feed_blocked,
        f"釜1 occupied={kettle.get('occupied_lot_code')} tint={kettle.get('occupied_tint_state')}；"
        f"投料探测 HTTP {f_code}（{str(fbody.get('detail'))[:40]}）；投料登记数 {before_feeds}->{snap2['feed_count']}",
    )

    # 页 5：谁在做冲销（审计 actor）
    lot_code, lot_body = http_request("GET", f"{base}/api/lots/{lot_id}", token)
    audits = lot_body.get("audit", []) if lot_code == 200 else snap["audits"]
    actors = sorted({a.get("actor") for a in audits if a.get("actor")})
    actor_ok = actor in actors and any(
        ("冲销" in (a.get("detail") or "") or "隔离" in (a.get("detail") or "")) for a in audits
    )
    report.check(
        "⑤登录页·冲销操作人留痕",
        actor_ok,
        f"审计 actors={actors}；最近处置明细="
        + " | ".join((a.get("detail") or "")[:36] for a in audits[-2:]),
    )

    # ---- 不变量：整批口径唯一，不许半冲半留 / 两路都改正式可售 ----
    posted = [e for e in snap["ledger"] if e.get("status") == "posted"]
    orders = snap["orders"]
    jia_final = state == "writeoff_posted"
    yi_final = state == "shadow_isolated"
    mixed = bool(orders) and len(posted) >= 2 and any(
        e.get("idempotency_key", "").endswith(":writeoff") or e.get("actor") == actor and e.get("reason", "").startswith("race")
        for e in posted
    ) and any(o.get("status") == "promoted" for o in orders)
    invariant_ok = (jia_final or yi_final) and not mixed
    if jia_final:
        invariant_ok = invariant_ok and len(posted) == 2 and sum(e["quantity_g"] for e in posted) == 1000.0 \
            and slot.get("schedulable") == 0 and slot.get("marked_retail") == 0 and not orders
    if yi_final:
        promoted = [o for o in orders if o.get("status") == "promoted"]
        invariant_ok = invariant_ok and len(promoted) == 1 and slot.get("schedulable") == 0 \
            and slot.get("marked_retail") == 0 and len(posted) == 1
    report.check(
        "不变量·整批单一口径",
        invariant_ok,
        f"state={state}；正式分录 {len(posted)} 笔/{sum(e['quantity_g'] for e in posted):g}g；"
        f"隔离单 {[(o['status'], o['kit_lines'], o['total_lines']) for o in orders]}；"
        f"可售位=({slot.get('schedulable')},{slot.get('marked_retail')})；混用={mixed}",
    )
    return report.all_ok()


def main() -> int:
    parser = argparse.ArgumentParser(description="inkgrind-10 冲销/隔离并发决斗")
    parser.add_argument("--base-url", default="http://127.0.0.1:13511")
    parser.add_argument("--db", default=str(ROOT / "data" / "inkgrind.sqlite3"))
    parser.add_argument("--no-seed", action="store_true", help="不直接重建事故现场")
    parser.add_argument("--rounds", type=int, default=1, help="决斗轮数（每轮重置现场）")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    db_path = Path(args.db)

    health_code, health = http_request("GET", f"{base}/api/health")
    if health_code != 200:
        print(f"[fatal] 服务未就绪 {base}（HTTP {health_code}）：{health}")
        print("        先启动：/workspace/.venv/bin/uvicorn backend.main:app --port 13511")
        return 2
    print(f"服务健康: {health} @ {base}")

    login_code, login = http_request(
        "POST", f"{base}/api/auth/login", payload={"username": USERNAME, "password": PASSWORD}
    )
    if login_code != 200:
        print(f"[fatal] 登录失败 HTTP {login_code}: {login}")
        return 2
    token = login["token"]
    print(f"登录成功: {login['user']}")

    overall = True
    for round_no in range(1, args.rounds + 1):
        print(f"\n########## 决斗第 {round_no}/{args.rounds} 轮 ##########")
        if not args.no_seed:
            seed_result = seed_incident(db_path)
            print(f"已重建事故现场: lot_id={seed_result['lot_id']} "
                  f"两条库存行各 500g，A 桶已有半截正式冲销分录")
        lot_id, _ = resolve_lot_id(base, token)
        if lot_id is None:
            print("[fatal] 找不到批次 inkgrind-10（可用 --db 指定服务库，或去掉 --no-seed）")
            return 2
        print(f"目标批次 lot_id={lot_id}")

        duel = run_duel(base, token, lot_id)
        for route, (code, body) in sorted(duel.items()):
            detail = body.get("detail") or body.get("tint_state") or body.get("order", {}).get("status")
            print(f"  并发提交 {route:3s} -> HTTP {code}  {detail}")
        codes = {r: c for r, (c, _) in duel.items()}
        successes = [r for r, c in codes.items() if c == 200]
        if len(successes) != 1:
            print(f"[fatal] 决斗结果异常：成功路={successes}（应恰好一路）")
            overall = False
            continue
        print(f"决斗赢家: {successes[0]}（负路已被争用守卫拒绝，未改写正式可售）")

        finish_yi_if_won(base, token, duel)

        report = Report()
        ok = five_page_audit(base, token, db_path, lot_id, report)
        overall = overall and ok

    print("\n=== 总结 ===")
    if overall:
        print("✅ 五页核查与不变量全部通过：inkgrind-10 已整批冲销或整批隔离，无半冲半留、无两路混用。")
        return 0
    print("❌ 存在未通过核查项，见上方 [FAIL]。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
