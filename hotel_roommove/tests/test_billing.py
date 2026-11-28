"""夜间房费日结（night audit）端到端测试。"""

from concurrent.futures import ThreadPoolExecutor

from tests.conftest import add_due_in, add_in_house, add_room, run_step, active_steps


def add_room2(c, rid):
    add_room(c, rid)


def set_prices(c, day, prices, expect=200):
    r = c.post("/billing/prices", json={
        "business_date": day,
        "prices": [{"room_id": rid, "price_cents": p} for rid, p in prices],
    })
    assert r.status_code == expect, r.text
    return r.json()


def settle(c, day, expect=200):
    r = c.post("/billing/settle", json={"business_date": day})
    assert r.status_code == expect, r.text
    return r.json()


def advance(c, to):
    r = c.post("/time/advance", json={"to": to})
    assert r.status_code == 200, r.text
    return r.json()


def correct(c, day, room, version, new_price, op, reason=None, expect=200):
    r = c.post("/billing/corrections", json={
        "business_date": day, "room_id": room, "expected_version": version,
        "new_price_cents": new_price, "operation_id": op, "reason": reason,
    })
    assert r.status_code == expect, r.text
    return r.json()


# ---------- 1. 基本结账：按营业日次日零点前一刻的占房出账 ----------

def test_settle_day_bills_room_nightly(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-29T12:00:00")
    advance(client, "2026-11-28T10:00:00")   # 已过 11-27 那晚
    set_prices(client, "2026-11-27", [("101", 10000)])
    bill = settle(client, "2026-11-27")
    assert bill["status"] == "SETTLED"
    assert bill["cutoff_at"] == "2026-11-28T00:00:00"
    assert bill["net_cents"] == 10000 and bill["original_total_cents"] == 10000
    assert len(bill["lines"]) == 1
    line = bill["lines"][0]
    assert line["business_date"] == "2026-11-27"
    assert line["group_id"] == "G1" and line["room_id"] == "101"
    assert line["price_cents"] == 10000 and line["price_version"] == 1


def test_cannot_settle_before_night_has_elapsed(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-29T12:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    r = client.post("/billing/settle", json={"business_date": "2026-11-27"})
    assert r.status_code == 409
    assert "过夜" in str(r.json()["detail"]) or "截止" in str(r.json()["detail"])


def test_unknown_bill_is_404(client):
    assert client.get("/billing/bills/2026-11-27").status_code == 404


# ---------- 2. 一房一笔、整组按实际房间计 ----------

def test_one_line_per_occupied_room_group_whole(client):
    add_room(client, "101"); add_room(client, "102"); add_room(client, "103")
    add_in_house(client, "G1", "101", companions=["同行1", "同行2"])
    add_in_house(client, "G2", "102")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000), ("102", 12000)])
    bill = settle(client, "2026-11-27")
    assert {ln["room_id"] for ln in bill["lines"]} == {"101", "102"}
    assert bill["net_cents"] == 22000
    # 空房 103 不计费、也不缺价
    assert all(ln["room_id"] != "103" for ln in bill["lines"])


# ---------- 3. 缺价整日拒绝并指出缺价房间，补齐后重试 ----------

def test_missing_price_rejects_whole_day_and_lists_rooms(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101"); add_in_house(client, "G2", "102")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])  # 102 缺价
    r = client.post("/billing/settle", json={"business_date": "2026-11-27"})
    assert r.status_code == 409
    assert r.json()["detail"]["missing_price_rooms"] == ["102"]
    assert client.get("/billing/bills/2026-11-27").status_code == 404  # 未出账
    # 补齐后重试成功
    set_prices(client, "2026-11-27", [("102", 9000)])
    bill = settle(client, "2026-11-27")
    assert bill["net_cents"] == 19000


def test_zero_price_is_valid_not_missing(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 0)])
    bill = settle(client, "2026-11-27")
    assert bill["net_cents"] == 0 and bill["lines"][0]["price_cents"] == 0


def test_negative_price_rejected(client):
    add_room(client, "101")
    r = client.post("/billing/prices", json={
        "business_date": "2026-11-27",
        "prices": [{"room_id": "101", "price_cents": -1}]})
    assert r.status_code == 400


# ---------- 4. 同一日只结一次：重复、并发、重启都不重复出账 ----------

def test_settle_is_idempotent_on_replay(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    b1 = settle(client, "2026-11-27")
    b2 = settle(client, "2026-11-27")
    assert b1["bill_id"] == b2["bill_id"]
    assert len(client.get("/billing/bills").json()) == 1


def test_concurrent_settle_exactly_one_bill(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101"); add_in_house(client, "G2", "102")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000), ("102", 10000)])

    def do():
        return client.post("/billing/settle", json={"business_date": "2026-11-27"}).json()

    with ThreadPoolExecutor(max_workers=4) as ex:
        outs = list(ex.map(lambda _: do(), range(4)))
    assert len({o["bill_id"] for o in outs}) == 1
    bills = client.get("/billing/bills").json()
    assert len(bills) == 1 and len(bills[0]["lines"]) == 2


def test_concurrent_same_correction_single_charge(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")

    def do(_):
        r = client.post("/billing/corrections", json={
            "business_date": "2026-11-27", "room_id": "101", "expected_version": 1,
            "new_price_cents": 12000, "operation_id": "OP-CONCURRENT"})
        return r.status_code, r.json()

    with ThreadPoolExecutor(max_workers=4) as ex:
        outs = list(ex.map(do, range(4)))
    ids = {o[1]["correction"]["correction_id"] for o in outs if o[0] == 200}
    assert len(ids) == 1  # 同一操作编号只出一笔
    assert client.get("/billing/bills/2026-11-27").json()["net_cents"] == 12000


def test_concurrent_different_corrections_same_version_only_one_wins(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")

    def do(i):
        return client.post("/billing/corrections", json={
            "business_date": "2026-11-27", "room_id": "101", "expected_version": 1,
            "new_price_cents": 12000 + i, "operation_id": f"OP-DIFF-{i}"}).status_code

    with ThreadPoolExecutor(max_workers=3) as ex:
        codes = sorted(ex.map(do, range(3)))
    assert codes.count(200) == 1 and codes.count(409) == 2  # 过期版本不覆盖较新结果
    assert len(client.get("/billing/bills/2026-11-27").json()["lines"][0]["corrections"]) == 1


def test_settle_survives_service_restart(tmp_path):
    # 用同一个 DB 文件重建 app，模拟服务重启后不重复出账
    from fastapi.testclient import TestClient
    from app.main import create_app
    db = str(tmp_path / "restart.db")
    app1 = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(app1) as c:
        add_room(c, "101")
        add_in_house(c, "G1", "101")
        advance(c, "2026-11-28T09:00:00")
        set_prices(c, "2026-11-27", [("101", 10000)])
        b1 = settle(c, "2026-11-27")
    app2 = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(app2) as c2:
        b2 = settle(c2, "2026-11-27")
        assert b2["bill_id"] == b1["bill_id"]
        assert len(c2.get("/billing/bills").json()) == 1


# ---------- 5. 跨越多晚 / 补做日结 / 不按当前房态改写 ----------

def test_advance_across_multiple_nights_then_backfill(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    # 一次推进跨过 3 晚
    advance(client, "2026-11-30T09:00:00")
    for day in ("2026-11-27", "2026-11-28", "2026-11-29"):
        set_prices(client, day, [("101", 10000)])
    for day in ("2026-11-29", "2026-11-27", "2026-11-28"):  # 乱序补做
        b = settle(client, day)
        assert b["net_cents"] == 10000
    assert len(client.get("/billing/bills").json()) == 3
    grp = client.get("/billing/groups/G1").json()
    assert grp["net_cents"] == 30000 and len(grp["lines"]) == 3


def test_settle_after_checkout_uses_historical_room_not_current(client):
    # G1 在 11-27 晚住 101，11-28 白天已离店；日结补做仍在原房号计费
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-28T12:00:00")
    advance(client, "2026-11-28T13:00:00")
    assert client.get("/groups/G1").json()["status"] == "DEPARTED"
    assert client.get("/rooms/101").json()["occupant_group_id"] is None
    set_prices(client, "2026-11-27", [("101", 10000)])
    bill = settle(client, "2026-11-27")
    assert bill["net_cents"] == 10000
    assert bill["lines"][0]["room_id"] == "101" and bill["lines"][0]["group_id"] == "G1"
    # 11-28 晚已无人在店 -> 空账净额 0（需推进过 11-29 零点）
    advance(client, "2026-11-29T09:00:00")
    assert settle(client, "2026-11-28")["net_cents"] == 0


def test_confirmed_room_move_billed_per_actual_room(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    # 11-27 晚住 101；11-28 白天确认搬到 102，11-28 晚住 102
    advance(client, "2026-11-28T10:00:00")
    b = client.post("/batches", json={"assignments": [
        {"group_id": "G1", "target_room_id": "102"}], "buffer_room_ids": []}).json()
    step = active_steps(b)[0]
    run_step(client, b["batch_id"], step["step_id"])
    assert client.get("/groups/G1").json()["current_room_id"] == "102"
    advance(client, "2026-11-29T10:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    set_prices(client, "2026-11-28", [("102", 12000)])
    b27 = settle(client, "2026-11-27")
    b28 = settle(client, "2026-11-28")
    assert b27["lines"][0]["room_id"] == "101" and b27["net_cents"] == 10000
    assert b28["lines"][0]["room_id"] == "102" and b28["net_cents"] == 12000


def test_unconfirmed_move_does_not_change_billing_room(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    # 提交但未确认的换房：11-27 那晚仍按实际 101 计
    client.post("/batches", json={"assignments": [
        {"group_id": "G1", "target_room_id": "102"}], "buffer_room_ids": []})
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000), ("102", 12000)])
    bill = settle(client, "2026-11-27")
    assert len(bill["lines"]) == 1 and bill["lines"][0]["room_id"] == "101"


# ---------- 6. 计划到达 / 未兑现担保 不改变实际占房 ----------

def test_due_in_plan_and_unrealized_guarantee_not_billed(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    # 102 的到达计划在 11-28 下午（晚于这一晚），11-27 那晚 102 空
    add_due_in(client, "D1", "102", "2026-11-28T15:00:00", "2026-11-30T12:00:00")
    # 未兑现担保不影响实际占房
    client.post("/guarantees", json={
        "group_id": "GG1", "primary_guest": "担",
        "arrival_time": "2026-11-28T16:00:00", "departure_time": "2026-11-29T12:00:00"})
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000), ("102", 12000)])
    bill = settle(client, "2026-11-27")
    assert [ln["room_id"] for ln in bill["lines"]] == ["101"]


def test_arrival_effective_at_advance_target_time(client):
    # 到达计划 11-28 15:00；推进到 11-28 20:00 时成功自动到达，按本次推进目标时刻
    # 20:00 生效。到来发生在 11-28 白天 -> 不计入 11-27 那晚，计入 11-28 那晚。
    add_room(client, "101")
    add_due_in(client, "D1", "101", "2026-11-28T15:00:00", "2026-11-30T12:00:00")
    advance(client, "2026-11-28T20:00:00")
    assert client.get("/groups/D1").json()["status"] == "IN_HOUSE"
    assert settle(client, "2026-11-27")["net_cents"] == 0
    set_prices(client, "2026-11-28", [("101", 10000)])
    advance(client, "2026-11-29T09:00:00")
    b = settle(client, "2026-11-28")
    assert b["net_cents"] == 10000 and b["lines"][0]["group_id"] == "D1"


def test_arrival_target_time_not_plan_time(client):
    # 到达计划 11-28 15:00，但一次推进到 11-29 09:00：按目标时刻 11-29 09:00 生效，
    # 因而人不计入 11-28 那晚（11-29 00:00 前一刻尚未到店）。
    add_room(client, "101")
    add_due_in(client, "D1", "101", "2026-11-28T15:00:00", "2026-11-30T12:00:00")
    advance(client, "2026-11-29T09:00:00")
    assert client.get("/groups/D1").json()["status"] == "IN_HOUSE"
    assert settle(client, "2026-11-28")["net_cents"] == 0


# ---------- 7. 已结账房价只能更正；未结账可直接改 ----------

def test_unsettled_price_editable_settled_needs_correction(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    set_prices(client, "2026-11-27", [("101", 10000)])
    set_prices(client, "2026-11-27", [("101", 11000)])  # 未结账可直接改
    assert client.get("/billing/prices", params={"business_date": "2026-11-27"}).json()[0]["price_cents"] == 11000
    advance(client, "2026-11-28T09:00:00")
    bill = settle(client, "2026-11-27")
    assert bill["net_cents"] == 11000 and bill["lines"][0]["price_version"] == 2
    # 已结账收费房间直接改价 -> 拒绝
    r = client.post("/billing/prices", json={
        "business_date": "2026-11-27",
        "prices": [{"room_id": "101", "price_cents": 12000}]})
    assert r.status_code == 409
    assert "更正" in str(r.json()["detail"])


# ---------- 8. 更正：差额补记、不覆盖、不重新归属、历史可查 ----------

def test_correction_appends_delta_preserves_history(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    bill = settle(client, "2026-11-27")
    assert bill["net_cents"] == 10000

    out = correct(client, "2026-11-27", "101", 1, 13000, "OP-1", "录错房价")
    c0 = out["correction"]
    assert c0["old_price_cents"] == 10000 and c0["new_price_cents"] == 13000
    assert c0["delta_cents"] == 3000 and c0["group_id"] == "G1"
    assert out["line_net_cents"] == 13000 and out["bill_net_cents"] == 13000

    # 原账明细金额不变，历史更正保留，净额更新
    b = client.get("/billing/bills/2026-11-27").json()
    ln = b["lines"][0]
    assert ln["price_cents"] == 10000               # 原账金额从未改写
    assert ln["price_version"] == 1
    assert ln["current_price_cents"] == 13000
    assert ln["current_price_version"] == 2
    assert len(ln["corrections"]) == 1
    assert b["net_cents"] == 13000
    assert b["corrections_total_cents"] == 3000
    # 已结账房间的房价登记不被更正改写（原账与登记历史保持原样）
    prices = client.get("/billing/prices", params={"business_date": "2026-11-27"}).json()
    assert prices[0]["price_cents"] == 10000 and prices[0]["version"] == 1


def test_multiple_corrections_accumulate_and_version_guard(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    correct(client, "2026-11-27", "101", 1, 13000, "OP-1")
    # 用旧版本 1 再更正 -> 过期版本拒绝，不覆盖较新结果
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "101",
        "expected_version": 1, "new_price_cents": 9000, "operation_id": "OP-2"})
    assert r.status_code == 409
    assert "过期" in str(r.json()["detail"])
    # 用当前版本 2 再更正 -> 追加差额
    out = correct(client, "2026-11-27", "101", 2, 11000, "OP-3")
    assert out["correction"]["old_price_cents"] == 13000
    assert out["correction"]["delta_cents"] == -2000
    assert out["bill_net_cents"] == 11000
    b = client.get("/billing/bills/2026-11-27").json()
    assert len(b["lines"][0]["corrections"]) == 2
    assert b["lines"][0]["price_cents"] == 10000


def test_correction_operation_id_idempotency(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    a = correct(client, "2026-11-27", "101", 1, 12000, "OP-X", "原因A")
    b = correct(client, "2026-11-27", "101", 1, 12000, "OP-X", "原因A")  # 同内容重发
    assert a["correction"]["correction_id"] == b["correction"]["correction_id"]
    assert b["bill_net_cents"] == 12000 and b["replayed"] is True
    # 同操作编号不同内容 -> 拒绝
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "101", "expected_version": 1,
        "new_price_cents": 15000, "operation_id": "OP-X", "reason": "原因B"})
    assert r.status_code == 409
    # 只产生一笔更正
    assert len(client.get("/billing/bills/2026-11-27").json()["lines"][0]["corrections"]) == 1


def test_correction_replay_returns_original_result_not_latest_net(client):
    # 重发旧操作编号应返回“当时”的原结果，而不是被后续更正改过的当前净额
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    a = correct(client, "2026-11-27", "101", 1, 12000, "OP-A")
    correct(client, "2026-11-27", "101", 2, 13000, "OP-B")
    replay = correct(client, "2026-11-27", "101", 1, 12000, "OP-A")  # 重发 OP-A
    assert replay["correction"]["correction_id"] == a["correction"]["correction_id"]
    assert replay["bill_net_cents"] == a["bill_net_cents"] == 12000
    assert client.get("/billing/bills/2026-11-27").json()["net_cents"] == 13000


def test_correction_does_not_reassign_by_current_guest(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    # 事后 G1 搬到 102（当前住客在 102），更正仍归属原账 G1/101
    b = client.post("/batches", json={"assignments": [
        {"group_id": "G1", "target_room_id": "102"}], "buffer_room_ids": []}).json()
    step = active_steps(b)[0]
    run_step(client, b["batch_id"], step["step_id"])
    out = correct(client, "2026-11-27", "101", 1, 12000, "OP-R")
    assert out["correction"]["group_id"] == "G1" and out["correction"]["room_id"] == "101"


def test_correction_requires_settled_room_charge(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "101",
        "expected_version": 1, "new_price_cents": 12000, "operation_id": "OP"})
    assert r.status_code == 409  # 尚未结账
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    # 102 当晚空房，无已结账房费 -> 不能更正
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "102",
        "expected_version": 1, "new_price_cents": 12000, "operation_id": "OP2"})
    assert r.status_code == 409


def test_correction_list_and_group_net_after_correction(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101"); add_in_house(client, "G2", "102")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000), ("102", 12000)])
    settle(client, "2026-11-27")
    correct(client, "2026-11-27", "101", 1, 11000, "OP-1", "调整")
    cors = client.get("/billing/corrections", params={"business_date": "2026-11-27"}).json()
    assert len(cors) == 1 and cors[0]["delta_cents"] == 1000
    g = client.get("/billing/groups/G1").json()
    assert g["net_cents"] == 11000
    b = client.get("/billing/bills/2026-11-27").json()
    assert b["net_cents"] == 11000 + 12000


# ---------- 9. 零点边界 ----------

def test_departure_exactly_at_midnight_counts_for_finished_night(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-28T00:00:00")
    advance(client, "2026-11-28T09:00:00")   # 恰好零点离店
    assert client.get("/groups/G1").json()["status"] == "DEPARTED"
    set_prices(client, "2026-11-27", [("101", 10000)])
    b = settle(client, "2026-11-27")
    assert b["net_cents"] == 10000 and b["lines"][0]["group_id"] == "G1"


# ---------- 10. 升级接续：不补造启用前记录 ----------

def test_upgrade_backfills_from_enable_time_not_before(tmp_path):
    # 先建一个不含房费占房记录的旧库：有在店住客，但没有 occupancy_periods
    import sqlite3
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE clock (id INTEGER PRIMARY KEY CHECK (id=1), now TEXT NOT NULL);
        INSERT INTO clock VALUES (1, '2026-11-27T09:00:00');
        CREATE TABLE rooms (room_id TEXT PRIMARY KEY, clean INTEGER NOT NULL DEFAULT 1,
          blocked INTEGER NOT NULL DEFAULT 0, block_reason TEXT, blocked_at TEXT,
          room_type TEXT, features TEXT NOT NULL DEFAULT '[]');
        INSERT INTO rooms(room_id) VALUES ('101');
        CREATE TABLE groups (group_id TEXT PRIMARY KEY, primary_guest TEXT NOT NULL,
          companions TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, current_room_id TEXT,
          last_room_id TEXT, assigned_room_id TEXT, arrival_time TEXT,
          planned_departure TEXT NOT NULL, departed_at TEXT, created_at TEXT NOT NULL);
        INSERT INTO groups(group_id, primary_guest, status, current_room_id, planned_departure, created_at)
          VALUES ('GOLD','旧客','IN_HOUSE','101','2026-11-30T12:00:00','2026-11-27T09:00:00');
        """
    )
    conn.commit(); conn.close()

    from fastapi.testclient import TestClient
    from app.main import create_app
    app = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(app) as c:
        # 已过 11-27 那晚：升级接续的占房从启用时刻 11-27 09:00 起，故 11-27 应可结
        advance(c, "2026-11-28T09:00:00")
        set_prices(c, "2026-11-27", [("101", 10000)])
        b = settle(c, "2026-11-27")
        assert b["net_cents"] == 10000 and b["lines"][0]["group_id"] == "GOLD"
        # 启用前的营业日（截止时刻 <= 启用时刻 11-27T09:00）不补造 -> 11-26 拒绝
        r = c.post("/billing/settle", json={"business_date": "2026-11-26"})
        assert r.status_code == 409


# ---------- 11. 更多输入校验与零点到达边界 ----------

def test_arrival_exactly_at_next_midnight_not_counted_for_finished_night(client):
    add_room(client, "101")
    add_due_in(client, "D1", "101", "2026-11-28T00:00:00", "2026-11-30T12:00:00")
    advance(client, "2026-11-28T00:00:00")   # 到达恰在 D+1 零点
    assert client.get("/groups/D1").json()["status"] == "IN_HOUSE"
    set_prices(client, "2026-11-27", [("101", 0)])
    # 11-27 那晚零点前一刻尚未到店 -> 不计
    assert settle(client, "2026-11-27")["net_cents"] == 0 and \
        settle(client, "2026-11-27")["lines"] == []


def test_business_date_format_validation(client):
    add_room(client, "101")
    for bad in ("2026/11/27", "2026-11-27T00:00:00", "20261127", "not-a-date"):
        r = client.post("/billing/prices", json={
            "business_date": bad, "prices": [{"room_id": "101", "price_cents": 1}]})
        assert r.status_code == 400, bad


def test_correction_input_validation(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    # 负数新价格
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "101", "expected_version": 1,
        "new_price_cents": -5, "operation_id": "O"})
    assert r.status_code == 400
    # 缺操作编号
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "101", "expected_version": 1,
        "new_price_cents": 5})
    assert r.status_code == 422
    # 版本号非正
    r = client.post("/billing/corrections", json={
        "business_date": "2026-11-27", "room_id": "101", "expected_version": 0,
        "new_price_cents": 5, "operation_id": "O"})
    assert r.status_code == 400


def test_reprice_unknown_room_rejected(client):
    r = client.post("/billing/prices", json={
        "business_date": "2026-11-27", "prices": [{"room_id": "NOPE", "price_cents": 100}]})
    assert r.status_code == 404


def test_billing_status_endpoint(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    settle(client, "2026-11-27")
    st = client.get("/billing").json()
    assert st["currency"] == "CNY"
    assert st["enabled_at"] == "2026-11-27T09:00:00"
    assert st["settled_business_dates"] == ["2026-11-27"]


# ---------- 12. 零点前离店/入住对“一晚”的影响 ----------

def test_departure_before_midnight_not_billed_for_that_night(client):
    add_room(client, "101")
    add_in_house(client, "G1", "101", dep="2026-11-27T20:00:00")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    # 11-27 20:00 已离店，零点前一刻不在店 -> 不计这一晚
    b = settle(client, "2026-11-27")
    assert b["net_cents"] == 0 and b["lines"] == []


def test_checkin_late_evening_counts_for_that_night(client):
    add_room(client, "101")
    # 11-27 22:00 到店，零点前一刻仍在店 -> 计入 11-27 那晚
    add_in_house(client, "G1", "101", dep="2026-11-29T12:00:00")
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    b = settle(client, "2026-11-27")
    assert b["net_cents"] == 10000 and b["lines"][0]["group_id"] == "G1"


# ---------- 13. 担保入住计入实际占房；重复打开库不重复接续 ----------

def test_guarantee_checkin_counts_as_occupancy(client):
    add_room(client, "101")
    client.post("/guarantees", json={
        "guarantee_id": "GR1", "group_id": "GG1", "primary_guest": "担保客",
        "arrival_time": "2026-11-27T14:00:00", "departure_time": "2026-11-29T12:00:00"})
    advance(client, "2026-11-27T15:00:00")
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 200 and r.json()["room_id"] == "101"
    advance(client, "2026-11-28T09:00:00")
    set_prices(client, "2026-11-27", [("101", 10000)])
    b = settle(client, "2026-11-27")
    assert b["net_cents"] == 10000 and b["lines"][0]["group_id"] == "GG1"


def test_reopening_db_does_not_duplicate_open_occupancy(tmp_path):
    import sqlite3
    from fastapi.testclient import TestClient
    from app.main import create_app
    db = str(tmp_path / "reopen.db")
    c1 = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(c1) as c:
        add_room(c, "101")
        add_in_house(c, "G1", "101")
    c2 = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(c2):
        conn = sqlite3.connect(db)
        opens = list(conn.execute("SELECT * FROM occupancy_periods WHERE end_at IS NULL"))
        assert len(opens) == 1
