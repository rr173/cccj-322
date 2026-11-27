"""覆盖需求要点的端到端测试。"""

from concurrent.futures import ThreadPoolExecutor

from tests.conftest import (
    SIM_START, active_steps, add_due_in, add_in_house, add_room, confirm,
    create_batch, initiate, run_step, step_of,
)


# ---------- 1. 基本直接换房 ----------

def test_direct_move_and_guest_view(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101", primary="张三", companions=["张太", "小张"])

    # 待执行的换房不能向住客显示为已搬
    b = create_batch(client, [("G1", "102")])
    assert b["status"] == "PLANNED"
    assert len(active_steps(b)) == 1
    v = client.get("/guest-view/G1").json()
    assert v["current_room_id"] == "101"
    assert v["current_room_effective"] is True
    assert v["pending_move"]["effective"] is False
    assert v["pending_move"]["scheduled_target_room_id"] == "102"

    step = active_steps(b)[0]
    b = run_step(client, b["batch_id"], step["step_id"])
    assert b["status"] == "COMPLETED"

    # 交接确认后：账面变更，原房间转未清洁，整组（含同行人）一起移动
    v = client.get("/guest-view/G1").json()
    assert v["current_room_id"] == "102"
    assert v["pending_move"] is None
    assert v["guests"] == ["张三", "张太", "小张"]
    r101 = client.get("/rooms/101").json()
    assert r101["clean"] is False and r101["occupant_group_id"] is None


# ---------- 2. 两组互换（需要周转房，逐步腾空，等待清洁回执） ----------

def test_swap_two_groups_with_buffer(client):
    for r in ("101", "102", "103"):
        add_room(client, r)
    add_in_house(client, "G1", "101", primary="甲")
    add_in_house(client, "G2", "102", primary="乙")

    b = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"])
    steps = active_steps(b)
    assert len(steps) == 3  # G1->103, G2->101, G1->102
    assert [(s["group_id"], s["from_room_id"], s["to_room_id"]) for s in steps] == [
        ("G1", "101", "103"), ("G2", "102", "101"), ("G1", "103", "102"),
    ]
    bid = b["batch_id"]

    # 第 1 步：G1 入周转房，101 转未清洁
    b = run_step(client, bid, steps[0]["step_id"])
    assert client.get("/groups/G1").json()["current_room_id"] == "103"
    assert client.get("/rooms/101").json()["clean"] is False

    # 第 2 步目标房 101 未清洁：确认被拒绝，须等房务清洁回执
    initiate(client, bid, steps[1]["step_id"])
    r = confirm(client, bid, steps[1]["step_id"], expect=409)
    assert "清洁" in str(r["detail"])
    assert client.get("/groups/G2").json()["current_room_id"] == "102"  # 未搬动
    stuck = client.get(f"/batches/{bid}").json()["stuck_points"]
    assert any("清洁" in s for s in stuck)

    client.post("/housekeeping/clean", json={"room_id": "101"})
    b = run_step(client, bid, steps[1]["step_id"])
    assert client.get("/groups/G2").json()["current_room_id"] == "101"

    # 第 3 步同理：102 须先清洁
    client.post("/housekeeping/clean", json={"room_id": "102"})
    b = run_step(client, bid, steps[2]["step_id"])
    assert b["status"] == "COMPLETED"
    assert client.get("/groups/G1").json()["current_room_id"] == "102"
    # 周转房使用后也转未清洁
    assert client.get("/rooms/103").json()["clean"] is False


def test_swap_without_buffer_fails_and_is_queryable(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "102")
    r = create_batch(client, [("G1", "102"), ("G2", "101")], expect=422)
    bid = r["detail"]["batch_id"]
    assert any("周转房" in e for e in r["detail"]["errors"])
    # 批次失败可查询
    b = client.get(f"/batches/{bid}").json()
    assert b["status"] == "FAILED"
    assert "周转房" in b["failure_reason"]
    assert any("批次失败" in s for s in b["stuck_points"])


# ---------- 3. 目标房校验 ----------

def test_target_room_rules(client):
    add_room(client, "101"); add_room(client, "102"); add_room(client, "104")
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    add_in_house(client, "G3", "102", primary="外人")

    # 仍有住客的目标房（非批次内）不可用
    r = create_batch(client, [("G1", "102")], expect=422)
    assert any("仍有住客" in e for e in r["detail"]["errors"])

    # 换入至计划离店期间已有确定到达安排 -> 拒绝
    add_due_in(client, "G9", "104", "2026-11-28T15:00:00", "2026-11-29T12:00:00")
    r = create_batch(client, [("G1", "104")], expect=422)
    assert any("确定到达" in e for e in r["detail"]["errors"])

    # 到达晚于计划离店 -> 允许
    add_room(client, "105")
    add_due_in(client, "G10", "105", "2026-12-01T15:00:00", "2026-12-03T12:00:00")
    b = create_batch(client, [("G1", "105")])
    assert b["status"] == "PLANNED"


def test_buffer_room_rules(client):
    add_room(client, "101"); add_room(client, "102")
    add_room(client, "103", clean=False)  # 未清洁
    add_room(client, "105")
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "102")
    add_in_house(client, "G8", "105")

    # 周转房未清洁 -> 拒绝
    r = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"], expect=422)
    assert any("已清洁" in e for e in r["detail"]["errors"])
    # 周转房仍有住客 -> 拒绝
    r = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["105"], expect=422)
    assert any("仍有住客" in e for e in r["detail"]["errors"])
    # 周转房在换入至计划离店期间有确定到达 -> 拒绝
    add_room(client, "106")
    add_due_in(client, "G9", "106", "2026-11-28T15:00:00", "2026-11-29T12:00:00")
    r = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["106"], expect=422)
    assert any("确定到达" in e for e in r["detail"]["errors"])
    # 周转房被封锁 -> 拒绝（不可假设封锁解除）
    add_room(client, "107")
    client.post("/housekeeping/block", json={"room_id": "107", "reason": "维修"})
    r = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["107"], expect=422)
    assert any("封锁" in e for e in r["detail"]["errors"])


# ---------- 4. 封锁与交接的竞争 ----------

def test_block_between_initiate_and_confirm(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    b = create_batch(client, [("G1", "102")])
    bid = b["batch_id"]
    step = active_steps(b)[0]

    initiate(client, bid, step["step_id"])
    # 发起后、确认前房务封锁目标房
    blk = client.post("/housekeeping/block", json={"room_id": "102", "reason": "水管爆裂"}).json()
    assert blk["affected_steps"][0]["batch_id"] == bid

    r = confirm(client, bid, step["step_id"], expect=409)
    assert any("封锁" in f for f in r["detail"])
    # 卡点可查询
    stuck = client.get(f"/batches/{bid}").json()["stuck_points"]
    assert any("封锁" in s for s in stuck)
    # 事件可查询
    evs = client.get("/events", params={"batch_id": bid, "type": "CONFIRM_FAILED"}).json()
    assert len(evs) == 1

    # 解除封锁后可继续
    client.post("/housekeeping/unblock", json={"room_id": "102"})
    b = run_step(client, bid, step["step_id"])
    assert b["status"] == "COMPLETED"


def test_block_occupied_room_keeps_guest_on_books(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    # 封锁有住客的房间：住客仍在账面
    r = client.post("/housekeeping/block", json={"room_id": "101", "reason": "异味"}).json()
    assert r["occupant_group_id"] == "G1"
    assert client.get("/groups/G1").json()["current_room_id"] == "101"
    # 但阻止新交接进入该房
    add_in_house(client, "G2", "102")
    r = create_batch(client, [("G2", "101")], expect=422)
    assert any("封锁" in e for e in r["detail"]["errors"])


def test_next_step_compliance_rechecked_at_confirm(client):
    # 链式：G1(101)->102，G2(103)->101；确认第 1 步时会重查第 2 步
    add_room(client, "101"); add_room(client, "102"); add_room(client, "103")
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "103")
    b = create_batch(client, [("G1", "102"), ("G2", "101")])
    steps = active_steps(b)
    assert [(s["group_id"], s["from_room_id"], s["to_room_id"]) for s in steps] == [
        ("G1", "101", "102"), ("G2", "103", "101"),
    ]
    bid = b["batch_id"]
    initiate(client, bid, steps[0]["step_id"])
    # 下一步的目标房 101 被封锁 -> 当前步确认也应被拒绝
    client.post("/housekeeping/block", json={"room_id": "101", "reason": "维修"})
    r = confirm(client, bid, steps[0]["step_id"], expect=409)
    assert any("下一步" in f and "封锁" in f for f in r["detail"])
    client.post("/housekeeping/unblock", json={"room_id": "101"})
    run_step(client, bid, steps[0]["step_id"])
    client.post("/housekeeping/clean", json={"room_id": "101"})
    b = run_step(client, bid, steps[1]["step_id"])
    assert b["status"] == "COMPLETED"


# ---------- 5. 重新编排 ----------

def test_replan_after_buffer_blocked(client):
    for r in ("101", "102", "103", "104"):
        add_room(client, r)
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "102")
    b = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"])
    bid = b["batch_id"]

    # 计划后周转房被封锁 -> 卡点出现；编排不可假设封锁解除
    client.post("/housekeeping/block", json={"room_id": "103", "reason": "漏水"})
    stuck = client.get(f"/batches/{bid}").json()["stuck_points"]
    assert any("封锁" in s for s in stuck)

    # 以当前实际房位重新编排，改指定周转房 104
    b = client.post(f"/batches/{bid}/replan", json={"buffer_room_ids": ["104"]}).json()
    assert b["plan_version"] == 2
    steps = active_steps(b)
    assert [(s["group_id"], s["from_room_id"], s["to_room_id"]) for s in steps] == [
        ("G1", "101", "104"), ("G2", "102", "101"), ("G1", "104", "102"),
    ]
    # 旧步骤保留为 SUPERSEDED 可审计
    assert any(s["status"] == "SUPERSEDED" for s in b["steps"])

    for s in steps:
        initiate(client, bid, s["step_id"])
        r = client.post(f"/batches/{bid}/steps/{s['step_id']}/confirm")
        if r.status_code == 409:
            # 目标房（刚被腾出）待清洁：等房务回执后重新发起并确认
            assert "清洁" in str(r.json()["detail"])
            client.post("/housekeeping/clean", json={"room_id": s["to_room_id"]})
            run_step(client, bid, s["step_id"])
    assert client.get(f"/batches/{bid}").json()["status"] == "COMPLETED"


def test_replan_mid_batch_keeps_confirmed_steps(client):
    for r in ("101", "102", "103", "104"):
        add_room(client, r)
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "102")
    b = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"])
    bid = b["batch_id"]
    steps = active_steps(b)

    # 先确认第 1 步（G1 -> 周转房 103）
    run_step(client, bid, steps[0]["step_id"])
    assert client.get("/groups/G1").json()["current_room_id"] == "103"

    # 此时 101（G2 的目标房）被封锁：重新编排也会失败（不可假设封锁解除）
    client.post("/housekeeping/block", json={"room_id": "101", "reason": "维修"})
    r = client.post(f"/batches/{bid}/replan", json={})
    assert r.status_code == 422
    b = client.get(f"/batches/{bid}").json()
    assert b["status"] == "FAILED"
    assert any("封锁" in s for s in b["stuck_points"])

    # 解除封锁后重新编排成功：以当前实际房位（G1 在 103）继续；
    # 剩余为链式无需周转房，且 103 仍被 G1 占用，故清空周转房指定
    client.post("/housekeeping/unblock", json={"room_id": "101"})
    b = client.post(f"/batches/{bid}/replan", json={"buffer_room_ids": []}).json()
    assert b["status"] == "IN_PROGRESS"
    steps2 = active_steps(b)
    assert [(s["group_id"], s["from_room_id"], s["to_room_id"]) for s in steps2] == [
        ("G2", "102", "101"), ("G1", "103", "102"),
    ]
    # 已确认的第 1 步仍是 CONFIRMED，未被抹掉
    s1 = next(s for s in b["steps"] if s["seq"] == 1)
    assert s1["status"] == "CONFIRMED"

    client.post("/housekeeping/clean", json={"room_id": "101"})
    run_step(client, bid, steps2[0]["step_id"])
    client.post("/housekeeping/clean", json={"room_id": "102"})
    b = run_step(client, bid, steps2[1]["step_id"])
    assert b["status"] == "COMPLETED"
    assert client.get("/groups/G1").json()["current_room_id"] == "102"
    assert client.get("/groups/G2").json()["current_room_id"] == "101"


def test_cancel_does_not_erase_confirmed_steps(client):
    for r in ("101", "102", "103"):
        add_room(client, r)
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "102")
    b = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"])
    bid = b["batch_id"]
    steps = active_steps(b)
    run_step(client, bid, steps[0]["step_id"])  # G1 -> 103 已确认

    b = client.post(f"/batches/{bid}/cancel").json()
    assert b["status"] == "CANCELLED"
    # 已确认步骤保留，G1 账面仍在 103；未确认步骤被 CANCELLED
    assert step_of(b, 1)["status"] == "CONFIRMED"
    assert step_of(b, 2)["status"] == "CANCELLED"
    assert client.get("/groups/G1").json()["current_room_id"] == "103"
    assert client.get("/groups/G2").json()["current_room_id"] == "102"


# ---------- 6. 模拟时间：离店 / 到达 ----------

def test_time_advance_departure_and_arrival(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101", dep="2026-11-27T12:00:00")
    add_due_in(client, "G9", "101", "2026-11-27T13:00:00", "2026-11-29T12:00:00")
    add_due_in(client, "G10", "102", "2026-11-27T13:00:00", "2026-11-29T12:00:00")
    add_in_house(client, "G2", "102", dep="2026-11-30T12:00:00")

    r = client.post("/time/advance", json={"to": "2026-11-27T14:00:00"}).json()
    assert r["now"] == "2026-11-27T14:00:00"
    assert [d["group_id"] for d in r["departed"]] == ["G1"]
    # G9 到达时 101 未清洁 -> 受阻；G10 到达时 102 仍被占 -> 受阻
    reasons = {c["group_id"]: c["reason"] for c in r["arrival_conflicts"]}
    assert "清洁" in reasons["G9"] and "占用" in reasons["G10"]
    assert client.get("/groups/G9").json()["status"] == "DUE_IN"

    # 清洁 101 后再次推进（0 分钟重处理），G9 入住
    client.post("/housekeeping/clean", json={"room_id": "101"})
    r = client.post("/time/advance", json={"minutes": 0}).json()
    assert [a["group_id"] for a in r["arrived"]] == ["G9"]
    assert client.get("/groups/G9").json()["current_room_id"] == "101"

    # 时间不可回退
    assert client.post("/time/advance", json={"to": SIM_START}).status_code == 400


def test_group_departed_mid_batch(client):
    for r in ("101", "102", "103"):
        add_room(client, r)
    add_in_house(client, "G1", "101", dep="2026-11-27T10:00:00")
    add_in_house(client, "G2", "102", dep="2026-11-30T12:00:00")
    b = create_batch(client, [("G1", "102"), ("G2", "103")])
    bid = b["batch_id"]
    steps = active_steps(b)
    assert steps[0]["group_id"] == "G2"  # G2->103 先行（103 为空）
    run_step(client, bid, steps[0]["step_id"])

    # 模拟时间越过 G1 计划离店 -> G1 自动离店，后续步骤卡住
    client.post("/time/advance", json={"to": "2026-11-27T11:00:00"})
    initiate(client, bid, steps[1]["step_id"], expect=409)
    b = client.get(f"/batches/{bid}").json()
    assert any("已离店" in s for s in b["stuck_points"])
    # 重新编排失败（住客已离店），可取消；已确认的 G2 步骤保持有效
    assert client.post(f"/batches/{bid}/replan", json={}).status_code == 422
    b = client.post(f"/batches/{bid}/cancel").json()
    assert b["status"] == "CANCELLED"
    assert client.get("/groups/G2").json()["current_room_id"] == "103"


# ---------- 7. 确认竞争 ----------

def test_confirm_race_exactly_one_wins(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101")
    b = create_batch(client, [("G1", "102")])
    bid = b["batch_id"]
    step = active_steps(b)[0]
    initiate(client, bid, step["step_id"])

    # 顺序重复确认：第二次被拒绝并记录 CONFIRM_RACE
    confirm(client, bid, step["step_id"])
    r = confirm(client, bid, step["step_id"], expect=409)
    assert "确认竞争" in str(r["detail"])
    evs = client.get("/events", params={"batch_id": bid, "type": "CONFIRM_RACE"}).json()
    assert len(evs) == 1

    # 并发确认：恰好一个成功
    add_room(client, "105"); add_room(client, "106")
    add_in_house(client, "G5", "105")
    b2 = create_batch(client, [("G5", "106")])
    bid2 = b2["batch_id"]
    step2 = active_steps(b2)[0]
    initiate(client, bid2, step2["step_id"])

    def do_confirm():
        return client.post(f"/batches/{bid2}/steps/{step2['step_id']}/confirm").status_code

    with ThreadPoolExecutor(max_workers=2) as ex:
        codes = list(ex.map(lambda _: do_confirm(), range(2)))
    assert sorted(codes) == [200, 409]
    assert client.get("/groups/G5").json()["current_room_id"] == "106"


# ---------- 8. 其他约束 ----------

def test_batch_reservations_and_group_exclusivity(client):
    add_room(client, "101"); add_room(client, "102"); add_room(client, "103")
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "103")
    b = create_batch(client, [("G1", "102")])
    # 目标房被未完结批次预留
    r = create_batch(client, [("G2", "102")], expect=422)
    assert any("预留" in e for e in r["detail"]["errors"])
    # 住客组已在未完结批次中
    r = create_batch(client, [("G1", "103")], expect=422)
    assert any("未完结批次" in e for e in r["detail"]["errors"])
    # 原批次取消后释放
    client.post(f"/batches/{b['batch_id']}/cancel")
    b2 = create_batch(client, [("G2", "102")])
    assert b2["status"] == "PLANNED"


def test_housekeeping_clean_rules(client):
    add_room(client, "101"); add_room(client, "102", clean=False)
    add_in_house(client, "G1", "101")
    # 有住客的房间不能提交离店清洁回执
    r = client.post("/housekeeping/clean", json={"room_id": "101"})
    assert r.status_code == 409
    # 空房清洁回执
    r = client.post("/housekeeping/clean", json={"room_id": "102"}).json()
    assert r["clean"] is True
    evs = client.get("/housekeeping/events", params={"room_id": "102"}).json()
    assert evs[-1]["event_type"] == "CLEANED"


def test_dirty_vacant_target_waits_for_cleaning(client):
    add_room(client, "101"); add_room(client, "102", clean=False)
    add_in_house(client, "G1", "101")
    # 编排可假设空房届时清洁完成 -> 计划成功
    b = create_batch(client, [("G1", "102")])
    step = active_steps(b)[0]
    bid = b["batch_id"]
    # 但实际交接必须等到清洁回执
    initiate(client, bid, step["step_id"])
    r = confirm(client, bid, step["step_id"], expect=409)
    assert any("清洁" in f for f in r["detail"])
    client.post("/housekeeping/clean", json={"room_id": "102"})
    b = run_step(client, bid, step["step_id"])
    assert b["status"] == "COMPLETED"
    assert client.get("/groups/G1").json()["current_room_id"] == "102"


def test_out_of_order_step_rejected(client):
    add_room(client, "101"); add_room(client, "102"); add_room(client, "103")
    add_in_house(client, "G1", "101")
    add_in_house(client, "G2", "102")
    b = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"])
    bid = b["batch_id"]
    steps = active_steps(b)
    # 跳过前序步骤直接发起后面的交接 -> 拒绝
    r = initiate(client, bid, steps[1]["step_id"], expect=409)
    assert "前序" in str(r["detail"])
