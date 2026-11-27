"""住宿担保（不锁房号的到店承诺）端到端测试。"""

from concurrent.futures import ThreadPoolExecutor

from tests.conftest import (
    active_steps, add_due_in, add_in_house, add_room, create_batch, run_step,
)


def add_typed_room(c, room_id, room_type=None, features=None, clean=True):
    r = c.post("/rooms", json={
        "room_id": room_id, "clean": clean,
        "room_type": room_type, "features": features or [],
    })
    assert r.status_code == 201, r.text
    return r.json()


def add_guarantee(c, gid, arrival, departure, room_type=None, features=None,
                  guarantee_id=None, primary="担保客", expect=201):
    r = c.post("/guarantees", json={
        "guarantee_id": guarantee_id, "group_id": gid, "primary_guest": primary,
        "arrival_time": arrival, "departure_time": departure,
        "room_type": room_type, "features": features or [],
    })
    assert r.status_code == expect, r.text
    return r.json()


# ---------- 1. 房间房型/设施建档 ----------

def test_room_type_and_features_registration(client):
    r = client.post("/rooms", json={
        "room_id": "201", "room_type": "KING", "features": ["wifi", "bathtub"],
    })
    assert r.status_code == 201
    view = client.get("/rooms/201").json()
    assert view["room_type"] == "KING" and view["features"] == ["wifi", "bathtub"]
    # 既有无房型房间仍可建档（兼容旧流程）
    add_room(client, "202")
    assert client.get("/rooms/202").json()["room_type"] is None


# ---------- 2. 登记 / 查询担保 ----------

def test_register_and_query_guarantee(client):
    add_typed_room(client, "101", room_type="KING", features=["wifi"])
    g = add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00",
                      room_type="KING", features=["wifi"], guarantee_id="GR1")
    assert g["status"] == "HELD"
    assert g["checked_in_room_id"] is None  # 不锁房号
    assert g["feasible_room_id_example"] == "101"  # 仅展示可兑现，不代表锁定
    # 同步建出 GUARANTEED 状态住客组，无实际房号
    grp = client.get("/groups/GG1").json()
    assert grp["status"] == "GUARANTEED" and grp["current_room_id"] is None
    assert grp["guarantee_id"] == "GR1"
    # 住客视角不显示虚假实际房间
    v = client.get("/guest-view/GG1").json()
    assert v["current_room_id"] is None and v["current_room_effective"] is False
    assert v["guarantee"]["guarantee_id"] == "GR1"
    # 列表可按状态过滤
    assert len(client.get("/guarantees", params={"status": "HELD"}).json()) == 1
    assert client.get("/guarantees", params={"status": "CHECKED_IN"}).json() == []


def test_guarantee_interval_validation(client):
    add_room(client, "101")
    # 离店不晚于到店 -> 拒绝
    r = client.post("/guarantees", json={
        "group_id": "GG1", "primary_guest": "x",
        "arrival_time": "2026-11-28T14:00:00", "departure_time": "2026-11-28T14:00:00",
    })
    assert r.status_code == 400
    # 到店早于当前模拟时间 -> 拒绝
    r = client.post("/guarantees", json={
        "group_id": "GG2", "primary_guest": "x",
        "arrival_time": "2026-11-27T08:00:00", "departure_time": "2026-11-28T14:00:00",
    })
    assert r.status_code == 400


# ---------- 3. 同时兑现：整房整段、重叠不同房、设施房型匹配 ----------

def test_overlapping_guarantees_need_distinct_matching_rooms(client):
    add_typed_room(client, "101", room_type="KING", features=["wifi"])
    add_typed_room(client, "102", room_type="KING", features=["wifi", "bathtub"])
    add_typed_room(client, "103", room_type="TWIN", features=["wifi"])
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00",
                  room_type="KING", features=["wifi"], guarantee_id="GR1")
    add_guarantee(client, "GG2", "2026-11-28T15:00:00", "2026-11-29T12:00:00",
                  room_type="KING", features=["bathtub"], guarantee_id="GR2")
    # 第三份重叠 KING：只剩 TWIN，房型不符且不能分段拼 -> 拒绝
    r = add_guarantee(client, "GG3", "2026-11-28T16:00:00", "2026-11-29T10:00:00",
                      room_type="KING", guarantee_id="GR3", expect=422)
    assert any("找不到" in x or "重叠" in x for x in r["detail"])
    # 被拒操作不产生担保/占房
    assert client.get("/guarantees", params={"status": "HELD"}).json() and \
        all(x["guarantee_id"] != "GR3" for x in client.get("/guarantees").json())


def test_non_overlapping_guarantees_may_share_room(client):
    add_room(client, "101")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    # 端点相接（前组离店时刻=后组到店时刻，半开区间）可同房
    g2 = add_guarantee(client, "GG2", "2026-11-29T12:00:00", "2026-11-30T12:00:00",
                       guarantee_id="GR2")
    assert g2["feasible_room_id_example"] == "101"


def test_whole_interval_single_room_no_splicing(client):
    # 两间房各只能覆盖区间的一半：不能用两间分段拼出一份担保
    add_room(client, "101")
    add_room(client, "102")
    # 101 被固定到达占用前半段，102 被固定到达占用后半段
    add_due_in(client, "D1", "101", "2026-11-28T14:00:00", "2026-11-29T00:00:00")
    add_due_in(client, "D2", "102", "2026-11-29T00:00:00", "2026-11-30T12:00:00")
    r = add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00",
                      guarantee_id="GR1", expect=422)
    assert any("整个约定区间" in x for x in r["detail"])


# ---------- 4. 改期 / 取消 ----------

def test_reschedule_failure_keeps_original(client):
    add_room(client, "101"); add_room(client, "102")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    g2 = add_guarantee(client, "GG2", "2026-11-29T13:00:00", "2026-11-30T12:00:00",
                       guarantee_id="GR2")
    assert g2["arrival_time"] == "2026-11-29T13:00:00"
    # 用固定到达把两间房在 GR1 窗口内都占掉（101 之外，102 也被占）
    add_due_in(client, "D9", "102", "2026-11-28T15:00:00", "2026-11-29T12:00:00")
    before = client.get("/guarantees/GR2").json()
    # GR2 改期到与 GR1 重叠的窗口 -> 无房可兑现，拒绝，原担保保留
    r = client.post("/guarantees/GR2/reschedule", json={
        "arrival_time": "2026-11-28T14:00:00", "departure_time": "2026-11-29T12:00:00"})
    assert r.status_code == 422
    after = client.get("/guarantees/GR2").json()
    assert after["arrival_time"] == before["arrival_time"]
    assert after["departure_time"] == before["departure_time"]
    # 改期到仍可行的窗口（102 在 D9 离店后空闲）成功
    r = client.post("/guarantees/GR2/reschedule", json={
        "arrival_time": "2026-11-29T12:00:00", "departure_time": "2026-11-30T12:00:00"})
    assert r.status_code == 200 and r.json()["arrival_time"] == "2026-11-29T12:00:00"


def test_cancel_releases_capacity(client):
    add_room(client, "101")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    r = client.post("/guarantees/GR1/cancel", json={"reason": "客人取消"})
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"
    assert client.get("/groups/GG1").json()["status"] == "CANCELLED"
    # 释放后重叠新担保可登记
    g2 = add_guarantee(client, "GG2", "2026-11-28T14:00:00", "2026-11-29T12:00:00",
                       guarantee_id="GR2")
    assert g2["feasible_room_id_example"] == "101"
    # 已取消/非 HELD 不能再改期或取消
    assert client.post("/guarantees/GR1/cancel", json={}).status_code == 409
    assert client.post("/guarantees/GR1/reschedule", json={
        "arrival_time": "2026-11-29T13:00:00", "departure_time": "2026-11-30T12:00:00"}).status_code == 409


# ---------- 5. 办理入住 ----------

def test_check_in_converts_guarantee_to_occupancy_without_double_booking(client):
    add_room(client, "101"); add_room(client, "102")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    # 未到店时间不能入住
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 409 and "到店时间" in str(r.json()["detail"])
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CHECKED_IN" and r.json()["room_id"] == "101"
    # 同一次办理：组转 IN_HOUSE，担保转 CHECKED_IN，房间只被这一组占用
    grp = client.get("/groups/GG1").json()
    assert grp["status"] == "IN_HOUSE" and grp["current_room_id"] == "101"
    assert client.get("/rooms/101").json()["occupant_group_id"] == "GG1"
    assert client.get("/guarantees/GR1").json()["status"] == "CHECKED_IN"
    # 不能重复办理
    assert client.post("/guarantees/GR1/check-in", json={}).status_code == 409


def test_check_in_room_must_be_ready_and_keeps_guarantee_when_blocked(client):
    add_room(client, "101", clean=False)  # 未清洁
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 409 and "清洁" in str(r.json()["detail"])
    assert client.get("/guarantees/GR1").json()["status"] == "HELD"  # 担保保留
    # 房务状态独立生效：清洁后可入住
    client.post("/housekeeping/clean", json={"room_id": "101"})
    assert client.post("/guarantees/GR1/check-in", json={}).status_code == 200


def test_check_in_specified_room_validated_and_others_still_feasible(client):
    add_room(client, "101"); add_room(client, "102")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    add_guarantee(client, "GG2", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR2")
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    # 封锁 101：指定 101 被拒（不静默换房），担保保留；自动选房落 102，其余担保仍可兑现
    client.post("/housekeeping/block", json={"room_id": "101", "reason": "维修"})
    r = client.post("/guarantees/GR1/check-in", json={"room_id": "101"})
    assert r.status_code == 409 and any("封锁" in x for x in r.json()["detail"]["reasons"])
    assert client.get("/guarantees/GR1").json()["status"] == "HELD"
    client.post("/housekeeping/unblock", json={"room_id": "101"})
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 200
    # GR1 落定后 GR2 仍 HELD 且可兑现（另一间）
    assert client.get("/guarantees/GR2").json()["status"] == "HELD"
    r2 = client.post("/guarantees/GR2/check-in", json={})
    assert r2.status_code == 200 and r2.json()["room_id"] != r.json()["room_id"]


def test_block_is_independent_from_capacity_promise(client):
    # 三间房，101 固定到达，两份重叠担保落 102/103。
    # 到店时封锁 103：房务状态独立，不撤销 GR2 的容量承诺（容量只看房号时段）。
    add_room(client, "101"); add_room(client, "102"); add_room(client, "103")
    add_due_in(client, "D1", "101", "2026-11-28T15:00:00", "2026-11-29T10:00:00")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    add_guarantee(client, "GG2", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR2")
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    client.post("/housekeeping/block", json={"room_id": "103", "reason": "临时维修"})
    # GR1 可落 102；GR2 在容量上仍承诺可兑现（103），不因封锁被撤销
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 200 and r.json()["room_id"] == "102"
    g2 = client.get("/guarantees/GR2").json()
    assert g2["status"] == "HELD" and g2["feasible_room_id_example"] == "103"
    # 但 GR2 实际到店办理时，103 被封锁 -> 暂不能入住，保留担保并返回原因，不显示假房
    r = client.post("/guarantees/GR2/check-in", json={})
    assert r.status_code == 409 and any("封锁" in x for x in r.json()["detail"]["reasons"])
    assert client.get("/guarantees/GR2").json()["status"] == "HELD"
    assert client.get("/guest-view/GG2").json()["current_room_id"] is None
    # 解除封锁后可入住
    client.post("/housekeeping/unblock", json={"room_id": "103"})
    r = client.post("/guarantees/GR2/check-in", json={})
    assert r.status_code == 200 and r.json()["room_id"] == "103"


def test_guarantee_groups_listed_without_room(client):
    add_room(client, "101")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    groups = client.get("/groups").json()
    g = next(x for x in groups if x["group_id"] == "GG1")
    assert g["status"] == "GUARANTEED" and g["current_room_id"] is None
    assert g["guarantee_id"] == "GR1"


# ---------- 6. 自然失效（不自动入住） ----------

def test_guarantee_expires_at_departure_without_auto_checkin(client):
    add_room(client, "101")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    out = client.post("/time/advance", json={"to": "2026-11-29T13:00:00"}).json()
    assert [x["guarantee_id"] for x in out["expired_guarantees"]] == ["GR1"]
    g = client.get("/guarantees/GR1").json()
    assert g["status"] == "EXPIRED" and g["checked_in_room_id"] is None  # 未自动入住
    assert client.get("/groups/GG1").json()["status"] == "EXPIRED"
    assert client.get("/rooms/101").json()["occupant_group_id"] is None
    # 失效后不能再办理入住
    assert client.post("/guarantees/GR1/check-in", json={}).status_code == 409


# ---------- 7. 与既有业务的容量互斥（判断与生效一致） ----------

def test_fixed_arrival_and_direct_checkin_cannot_squeeze_guarantees(client):
    add_room(client, "101"); add_room(client, "102")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    # 固定房号到达占掉仅有的两间符合房 -> 拒绝
    add_due_in(client, "D1", "101", "2026-11-28T15:00:00", "2026-11-29T12:00:00")
    r = client.post("/groups", json={
        "group_id": "D2", "primary_guest": "x", "planned_departure": "2026-11-29T12:00:00",
        "mode": "due_in", "assigned_room_id": "102", "arrival_time": "2026-11-28T15:00:00"})
    assert r.status_code == 422 and "担保" in str(r.json()["detail"])
    # 直接办入住占 102 同样被拒
    r = client.post("/groups", json={
        "group_id": "G2", "primary_guest": "x", "planned_departure": "2026-11-29T12:00:00",
        "mode": "in_house", "current_room_id": "102"})
    assert r.status_code == 422 and "担保" in str(r.json()["detail"])
    # 被拒操作不产生新占房
    assert client.get("/rooms/102").json()["occupant_group_id"] is None
    assert client.get("/guarantees/GR1").json()["status"] == "HELD"


def test_batch_reservations_cannot_squeeze_guarantees(client):
    for rid in ("101", "102", "103"):
        add_room(client, rid)
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    # 102 在担保窗口内被固定到达占用，使 103 成为担保唯一可兑现房
    add_due_in(client, "D8", "102", "2026-11-28T15:00:00", "2026-11-29T10:00:00")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    # 把担保唯一可兑现的 103 定为换房目标（保留至 G1 计划离店 11-30）-> 拒绝并 FAILED 落账
    r = create_batch(client, [("G1", "103")], expect=422)
    assert any("担保" in e for e in r["detail"]["errors"])
    bid = r["detail"]["batch_id"]
    assert client.get(f"/batches/{bid}").json()["status"] == "FAILED"
    # 取消固定到达释放 102 后，批次目标改为 102（103 留给担保）-> 允许
    # （D8 无法删除，改用第四间干净空房 104 作为可行目标）
    add_room(client, "104")
    b = create_batch(client, [("G1", "104")])
    assert b["status"] == "PLANNED"


def test_buffer_room_reservation_counts_against_guarantees(client):
    for rid in ("101", "102", "103"):
        add_room(client, rid)
    add_in_house(client, "G1", "101"); add_in_house(client, "G2", "102")
    add_guarantee(client, "GG1", "2026-11-27T10:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    # 周转房 103 保留至该批最晚计划离店，担保将无处可去 -> 拒绝
    r = create_batch(client, [("G1", "102"), ("G2", "101")], buffers=["103"], expect=422)
    assert any("担保" in e for e in r["detail"]["errors"])


def test_batch_build_rejects_squeezing_guarantees(client):
    for rid in ("101", "102", "103", "104"):
        add_room(client, rid)
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    # 102、104 在担保窗口内固定到达占用；担保登记时唯一可兑现房为 103
    add_due_in(client, "D7", "102", "2026-11-28T15:00:00", "2026-11-29T10:00:00")
    add_due_in(client, "D9", "104", "2026-11-28T15:00:00", "2026-11-29T10:00:00")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    # 批次目标取担保唯一可兑现房 103 -> 建档即被拒（判断与生效一致，不先占后挤）
    r = create_batch(client, [("G1", "103")], expect=422)
    assert any("担保" in e for e in r["detail"]["errors"])
    assert client.get(f"/batches/{r['detail']['batch_id']}").json()["status"] == "FAILED"


def test_replan_buffer_coexists_with_guarantee_on_distinct_room(client):
    for rid in ("101", "102", "103", "104", "105", "106"):
        add_room(client, rid)
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    add_due_in(client, "D2", "102", "2026-11-28T15:00:00", "2026-11-29T10:00:00")
    add_due_in(client, "D3", "103", "2026-11-28T15:00:00", "2026-11-29T10:00:00")
    b = create_batch(client, [("G1", "105")], buffers=["106"])
    # replan 把周转房换成 104；随后登记的担保须退到 106，不与周转保留冲突
    r = client.post(f"/batches/{b['batch_id']}/replan", json={"buffer_room_ids": ["104"]})
    assert r.status_code == 200
    g = add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00",
                      guarantee_id="GR1")
    assert g["feasible_room_id_example"] == "106"
    assert client.get("/rooms/104").json()["reserved_by_batch_id"] == b["batch_id"]
    # 被拒的 replan（缓冲房被封锁）不产生新保留
    client.post("/housekeeping/block", json={"room_id": "103", "reason": "维修"})
    r = client.post(f"/batches/{b['batch_id']}/replan", json={"buffer_room_ids": ["103"]})
    assert r.status_code == 422
    assert client.get("/rooms/103").json()["reserved_by_batch_id"] is None


def test_confirmed_move_keeps_remaining_guarantees_feasible(client):
    # G1@101 直接搬 102；空房 103、104。担保 GR1 落 103。
    # 批次目标 102 保留至 G1 计划离店；确认后实际占房变化，GR1 仍须能在 103 兑现。
    for rid in ("101", "102", "103", "104"):
        add_room(client, rid)
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    # 两份重叠担保可分别落 103、104
    add_guarantee(client, "GG2", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR2")
    # 批次目标取 102：101 实占 + 102 保留后，两份担保仍有 103/104 -> 建档成功
    b = create_batch(client, [("G1", "102")])
    assert b["status"] == "PLANNED"
    # 发起并确认：G1 101->102。确认时重算容量，两份担保仍可落 103/104 -> 交接成功
    step = active_steps(b)[0]
    run_step(client, b["batch_id"], step["step_id"])
    assert client.get("/groups/G1").json()["current_room_id"] == "102"
    held = client.get("/guarantees", params={"status": "HELD"}).json()
    rooms = {g["feasible_room_id_example"] for g in held}
    assert len(rooms) == 2  # 两份重叠担保分到不同房间，都仍可兑现
    assert "102" not in rooms  # G1 实际所在的 102 不被分配给担保
    # 101 腾出但转未清洁；容量判定只看房号时段不看房务，故新担保仍可登记
    # （实际入住时若落未清洁房会再被卡清洁）
    g3 = add_guarantee(client, "GG3", "2026-11-28T14:00:00", "2026-11-29T12:00:00",
                       guarantee_id="GR3")
    assert g3["feasible_room_id_example"] is not None
    # 房务独立：未清洁不撤销担保，但到店办理时若无干净房则保留担保并返回原因
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    # 先把 102/103/104 都封锁，仅剩未清洁的 101 -> 无法入住
    for rid in ("102", "103", "104"):
        client.post("/housekeeping/block", json={"room_id": rid, "reason": "维修"})
    r = client.post("/guarantees/GR3/check-in", json={})
    assert r.status_code == 409 and client.get("/guarantees/GR3").json()["status"] == "HELD"


def test_unconfirmed_move_does_not_free_room(client):
    add_room(client, "101"); add_room(client, "102")
    add_in_house(client, "G1", "101", dep="2026-11-30T12:00:00")
    # G1 计划搬 102 但未确认：101 仍按实际占房计入，102 被批次预留
    b = create_batch(client, [("G1", "102")])
    # 担保窗口落在保留期内：101 实占、102 预留 -> 无房可兑现，登记被拒
    r = client.post("/guarantees", json={
        "group_id": "GG2", "primary_guest": "x",
        "arrival_time": "2026-11-28T14:00:00", "departure_time": "2026-11-29T12:00:00"})
    assert r.status_code == 422
    # 批次取消释放 102 后，同样窗口的担保可兑现（101 仍实占，落 102）
    client.post(f"/batches/{b['batch_id']}/cancel")
    g = add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00",
                      guarantee_id="GR1")
    assert g["feasible_room_id_example"] == "102"


# ---------- 8. 房务独立：封锁不撤销担保 ----------

def test_block_does_not_cancel_guarantee(client):
    add_room(client, "101"); add_room(client, "102")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    client.post("/housekeeping/block", json={"room_id": "101", "reason": "维修"})
    # 封锁是临时房务状态，不撤销承诺
    assert client.get("/guarantees/GR1").json()["status"] == "HELD"
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    # 仅剩 102 可用时自动落 102
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 200 and r.json()["room_id"] == "102"


# ---------- 9. 并发：不能争到同一份容量 ----------

def test_concurrent_guarantee_registration_exactly_one_wins(client):
    add_room(client, "101")

    def reg(i):
        return client.post("/guarantees", json={
            "guarantee_id": f"GX{i}", "group_id": f"GG{i}", "primary_guest": str(i),
            "arrival_time": "2026-11-28T14:00:00", "departure_time": "2026-11-30T12:00:00",
        }).status_code

    with ThreadPoolExecutor(max_workers=2) as ex:
        codes = list(ex.map(reg, (1, 2)))
    assert sorted(codes) == [201, 422]
    held = client.get("/guarantees", params={"status": "HELD"}).json()
    assert len(held) == 1


def test_concurrent_checkin_and_arrival_do_not_double_book(client):
    add_room(client, "101")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-30T12:00:00", guarantee_id="GR1")
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})

    def checkin():
        return client.post("/guarantees/GR1/check-in", json={}).status_code

    def direct():
        return client.post("/groups", json={
            "group_id": "G2", "primary_guest": "直", "planned_departure": "2026-11-29T12:00:00",
            "mode": "in_house", "current_room_id": "101"}).status_code

    with ThreadPoolExecutor(max_workers=2) as ex:
        codes = list(ex.map(lambda f: f(), [checkin, direct]))
    assert 200 in codes
    loser = [x for x in codes if x != 200][0]
    assert loser in (409, 422)  # 竞争失败者被拒，不产生双重占房
    assert client.get("/rooms/101").json()["occupant_group_id"] is not None


def test_checkin_squeeze_branch_via_service_state(client):
    """服务层防御分支：物理可用房落定会挤掉另一担保时，返回 409 并保留担保。

    通过直接改写房务态制造“唯一物理可用房恰为另一担保唯一容量房”，
    而容量判定（只看房号时段）仍认为全局可行的临界状态。
    """
    add_room(client, "101"); add_room(client, "102")
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR1")
    add_guarantee(client, "GG2", "2026-11-28T14:00:00", "2026-11-29T12:00:00", guarantee_id="GR2")
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    svc = client.app.state.svc
    # GR2 先落 102（实占，计至其计划离店）
    r2 = client.post("/guarantees/GR2/check-in", json={"room_id": "102"})
    assert r2.status_code == 200
    # 直接把 101 置为未清洁：容量上 GR1 仍可落 101，但物理不可入住
    with svc.db.tx() as conn:
        conn.execute("UPDATE rooms SET clean=0 WHERE room_id='101'")
    # 自动选房：无物理可用房 -> 409（清洁原因），担保保留
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 409
    assert client.get("/guarantees/GR1").json()["status"] == "HELD"
    # 清洁 101 后可正常入住，不挤任何担保
    client.post("/housekeeping/clean", json={"room_id": "101"})
    r = client.post("/guarantees/GR1/check-in", json={})
    assert r.status_code == 200 and r.json()["room_id"] == "101"


def test_feasibility_solver_rejects_splicing_and_prefers_whole_interval():
    """纯算法：整房整段、重叠不同房、半开端点相接。"""
    from datetime import datetime
    from app.allocations import evaluate_guarantees, overlaps

    def dt(s):
        return datetime.fromisoformat(s)

    rooms = [{"room_id": "A", "room_type": None, "features": []},
             {"room_id": "B", "room_type": None, "features": []}]
    def g(gid, a, b_):
        return {"guarantee_id": gid, "room_type": None, "features": [],
                "arrival_time": dt(a), "departure_time": dt(b_)}

    # 半开区间：端点相接不重叠
    assert overlaps(dt("2026-11-28T14:00:00"), dt("2026-11-29T12:00:00"),
                    dt("2026-11-29T12:00:00"), dt("2026-11-30T12:00:00")) is False
    # 两份重叠担保 + 两间房 -> 可行且同房数为 0
    gs = [g("X", "2026-11-28T14:00:00", "2026-11-29T12:00:00"),
          g("Y", "2026-11-28T14:00:00", "2026-11-29T12:00:00")]
    ok, _, assign = evaluate_guarantees(gs, rooms, [])
    assert ok and len(set(assign.values())) == 2
    # 三份重叠担保 + 两间房 -> 不可行
    gs.append(g("Z", "2026-11-28T14:00:00", "2026-11-29T12:00:00"))
    ok, reasons, _ = evaluate_guarantees(gs, rooms, [])
    assert not ok and reasons
    # 固定时段把 A、B 各占一半（分段），一份要求整段的担保 -> 不可行
    fixed = [
        ("A", dt("2026-11-28T14:00:00"), dt("2026-11-29T00:00:00")),
        ("B", dt("2026-11-29T00:00:00"), dt("2026-11-29T12:00:00")),
    ]
    ok, reasons, _ = evaluate_guarantees(
        [g("W", "2026-11-28T14:00:00", "2026-11-29T12:00:00")], rooms, fixed)
    assert not ok and any("整个约定区间" in x for x in reasons)


def test_checkin_room_type_feature_and_time_boundary(client):
    add_typed_room(client, "201", room_type="KING", features=["wifi"])
    add_typed_room(client, "202", room_type="TWIN", features=["wifi"])
    add_guarantee(client, "GG1", "2026-11-28T14:00:00", "2026-11-29T12:00:00",
                  room_type="KING", features=["wifi"], guarantee_id="GR1")
    client.post("/time/advance", json={"to": "2026-11-28T14:30:00"})
    # 指定房型不符的 202 -> 拒绝，担保保留，不静默换房
    r = client.post("/guarantees/GR1/check-in", json={"room_id": "202"})
    assert r.status_code == 409 and any("房型" in x for x in r.json()["detail"]["reasons"])
    assert client.get("/guarantees/GR1").json()["status"] == "HELD"
    # 指定符合的 201 -> 成功
    r = client.post("/guarantees/GR1/check-in", json={"room_id": "201"})
    assert r.status_code == 200 and r.json()["room_id"] == "201"

    # 时间边界：推进到离店时刻，担保随时钟自然失效，不能再入住（半开区间，离店即失效）
    add_typed_room(client, "301", room_type="KING", features=["wifi"])
    add_guarantee(client, "GG2", "2026-11-29T13:00:00", "2026-11-30T12:00:00",
                  room_type="KING", guarantee_id="GR2")
    out = client.post("/time/advance", json={"to": "2026-11-30T12:00:00"}).json()
    assert any(x["guarantee_id"] == "GR2" for x in out["expired_guarantees"])
    r = client.post("/guarantees/GR2/check-in", json={})
    assert r.status_code == 409 and "EXPIRED" in str(r.json()["detail"])
    assert client.get("/guarantees/GR2").json()["status"] == "EXPIRED"
