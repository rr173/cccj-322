"""公司/住客房费结算端到端测试（额度、草稿、签发、补差、并发与重启）。"""

from concurrent.futures import ThreadPoolExecutor

from tests.conftest import add_in_house, add_room


# ---------- 辅助 ----------

def advance(c, to):
    r = c.post("/time/advance", json={"to": to})
    assert r.status_code == 200, r.text
    return r.json()


def set_prices(c, day, prices):
    r = c.post("/billing/prices", json={
        "business_date": day,
        "prices": [{"room_id": rid, "price_cents": p} for rid, p in prices],
    })
    assert r.status_code == 200, r.text
    return r.json()


def settle(c, day):
    r = c.post("/billing/settle", json={"business_date": day})
    assert r.status_code == 200, r.text
    return r.json()


def correct(c, day, room, version, new_price, op, reason=None):
    r = c.post("/billing/corrections", json={
        "business_date": day, "room_id": room, "expected_version": version,
        "new_price_cents": new_price, "operation_id": op, "reason": reason,
    })
    assert r.status_code == 200, r.text
    return r.json()


def register_company(c, cid, limit, name=None, expect=201):
    r = c.post("/settlement/companies", json={
        "company_id": cid, "name": name, "credit_limit_cents": limit})
    assert r.status_code == expect, r.text
    return r.json()


def prepare(c, group_id, company_id, caps, expect=201):
    r = c.post("/settlement/drafts", json={
        "group_id": group_id, "company_id": company_id,
        "lines": [{"line_id": lid, "company_cap_cents": cap} for lid, cap in caps]})
    assert r.status_code == expect, r.text
    return r.json()


def issue(c, draft_id, expect=200):
    r = c.post(f"/settlement/drafts/{draft_id}/issue")
    assert r.status_code == expect, r.text
    return r.json()


def cancel(c, draft_id, expect=200):
    r = c.post(f"/settlement/drafts/{draft_id}/cancel")
    assert r.status_code == expect, r.text
    return r.json()


def topup(c, voucher_id, op, expect=200):
    r = c.post(f"/settlement/vouchers/{voucher_id}/topup", json={"operation_id": op})
    assert r.status_code == expect, r.text
    return r.json()


def setup_two_nights(client):
    """G1 住 101、G2 住 102，结两晚账；返回 line_id 映射。"""
    add_room(client, "101")
    add_room(client, "102")
    add_in_house(client, "G1", "101", dep="2026-12-02T12:00:00")
    add_in_house(client, "G2", "102", dep="2026-12-02T12:00:00")
    set_prices(client, "2026-11-27", [("101", 10000), ("102", 20000)])
    set_prices(client, "2026-11-28", [("101", 11000), ("102", 22000)])
    advance(client, "2026-11-29T09:00:00")
    b1 = settle(client, "2026-11-27")
    b2 = settle(client, "2026-11-28")
    lines = {}
    for b, day in ((b1, "2026-11-27"), (b2, "2026-11-28")):
        for ln in b["lines"]:
            lines[(day, ln["room_id"])] = ln["line_id"]
    return lines


def voucher_lines(v, party):
    return {ln["line_id"]: ln for ln in v["lines"] if ln["party"] == party}


# ---------- 1. 公司额度登记与查询 ----------

def test_register_company_and_credit_view(client):
    co = register_company(client, "CO1", 100000, name="甲方")
    assert co["credit_limit_cents"] == 100000
    assert co["occupied_cents"] == 0 and co["available_cents"] == 100000
    assert client.get("/settlement/companies").json()[0]["company_id"] == "CO1"


def test_negative_credit_limit_rejected(client):
    r = client.post("/settlement/companies",
                    json={"company_id": "CO1", "credit_limit_cents": -1})
    assert r.status_code == 400
    r = client.post("/settlement/companies",
                    json={"company_id": "CO2", "credit_limit_cents": True})
    assert r.status_code in (400, 422)  # 布尔值不是整数分，校验拒绝（4xx）


def test_duplicate_company_rejected(client):
    register_company(client, "CO1", 10000)
    assert register_company(client, "CO1", 20000, expect=409)["detail"]


def test_unknown_company_and_draft_404(client):
    assert client.get("/settlement/companies/NOPE").status_code == 404
    assert client.get("/settlement/drafts/NOPE").status_code == 404
    assert client.get("/settlement/vouchers/NOPE").status_code == 404


# ---------- 2. 草稿准备：承担分摊、额度冻结 ----------

def test_prepare_draft_splits_company_and_guest(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    lid = lines[("2026-11-27", "101")]  # 净额 10000
    d = prepare(client, "G1", "CO1", [(lid, 6000)])
    assert d["status"] == "DRAFT" and d["line_count"] == 1
    dl = d["lines"][0]
    assert dl["reserved_cents"] == 6000 and dl["snapshot_net_cents"] == 10000
    co = client.get("/settlement/companies/CO1").json()
    assert co["draft_reserved_cents"] == 6000 and co["occupied_cents"] == 6000
    assert co["available_cents"] == 94000


def test_company_takes_min_of_net_and_cap(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    lid = lines[("2026-11-27", "101")]  # 净额 10000，上限 30000 -> 公司只承担 10000
    d = prepare(client, "G1", "CO1", [(lid, 30000)])
    assert d["lines"][0]["reserved_cents"] == 10000


def test_zero_cap_and_zero_net_allowed(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 0)  # 零额度也可准备零占用草稿
    lid = lines[("2026-11-27", "101")]
    d = prepare(client, "G1", "CO1", [(lid, 0)])
    assert d["reserved_cents"] == 0
    v = issue(client, d["draft_id"])
    assert v["company_total_cents"] == 0 and v["guest_total_cents"] == 10000


def test_negative_cap_rejected(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    lid = lines[("2026-11-27", "101")]
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": lid, "company_cap_cents": -5}]})
    assert r.status_code == 400


def test_prepare_with_empty_lines_rejected(client):
    register_company(client, "CO1", 100000)
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1", "lines": []})
    assert r.status_code == 400


def test_insufficient_credit_rejects_whole_operation(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 15000)
    l1 = lines[("2026-11-27", "101")]  # cap 10000 -> reserve 10000
    l2 = lines[("2026-11-28", "101")]  # cap 10000 -> reserve 10000，合计 20000 > 15000
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": l1, "company_cap_cents": 10000},
                  {"line_id": l2, "company_cap_cents": 10000}]})
    assert r.status_code == 409
    assert r.json()["detail"]["requested_reserve_cents"] == 20000
    # 整次拒绝：无草稿、无锁、无冻结
    assert client.get("/settlement/drafts").json() == []
    assert client.get("/settlement/companies/CO1").json()["occupied_cents"] == 0


def test_credit_is_hotel_wide_not_per_group(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 30000)
    g1_line = lines[("2026-11-27", "101")]  # reserve 10000
    g2_line = lines[("2026-11-27", "102")]  # reserve 20000
    prepare(client, "G1", "CO1", [(g1_line, 10000)])
    # 第二份草稿在同一公司共用额度上再冻 20000，合计 30000 正好
    prepare(client, "G2", "CO1", [(g2_line, 20000)])
    co = client.get("/settlement/companies/CO1").json()
    assert co["draft_reserved_cents"] == 30000 and co["available_cents"] == 0
    # 再冻 1 分都不行
    r = client.post("/settlement/drafts", json={
        "group_id": "G2", "company_id": "CO1",
        "lines": [{"line_id": lines[("2026-11-28", "102")], "company_cap_cents": 1}]})
    assert r.status_code == 409


# ---------- 3. 房费互斥与归属校验 ----------

def test_one_charge_cannot_be_in_two_active_drafts(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    register_company(client, "CO2", 100000)
    lid = lines[("2026-11-27", "101")]
    prepare(client, "G1", "CO1", [(lid, 5000)])
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO2",
        "lines": [{"line_id": lid, "company_cap_cents": 5000}]})
    assert r.status_code == 409 and "有效" in str(r.json()["detail"])
    # 撤销后该房费可再次入草稿
    d = client.get("/settlement/drafts", params={"status": "DRAFT"}).json()[0]
    cancel(client, d["draft_id"])
    prepare(client, "G1", "CO2", [(lid, 5000)])


def test_line_must_belong_to_requested_group(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    g2_line = lines[("2026-11-27", "102")]  # 属于 G2
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": g2_line, "company_cap_cents": 1000}]})
    assert r.status_code == 409


def test_unknown_line_rejected(client):
    register_company(client, "CO1", 100000)
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": "LINE-NOPE", "company_cap_cents": 1000}]})
    assert r.status_code == 404


def test_duplicate_line_in_request_rejected(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    lid = lines[("2026-11-27", "101")]
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": lid, "company_cap_cents": 1000},
                  {"line_id": lid, "company_cap_cents": 2000}]})
    assert r.status_code == 400


# ---------- 4. 撤销与额度归还 ----------

def test_cancel_releases_reserved_credit(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 10000)
    lid = lines[("2026-11-27", "101")]
    d = prepare(client, "G1", "CO1", [(lid, 8000)])
    assert client.get("/settlement/companies/CO1").json()["available_cents"] == 2000
    cancel(client, d["draft_id"])
    co = client.get("/settlement/companies/CO1").json()
    assert co["draft_reserved_cents"] == 0 and co["available_cents"] == 10000
    assert client.get(f"/settlement/drafts/{d['draft_id']}").json()["status"] == "CANCELLED"


def test_cancel_twice_rejected(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    d = prepare(client, "G1", "CO1", [(lines[("2026-11-27", "101")], 1000)])
    cancel(client, d["draft_id"])
    assert cancel(client, d["draft_id"], expect=409)


# ---------- 5. 签发：两方凭证、逐笔对回原房费、额度转挂账 ----------

def test_issue_creates_two_party_voucher_traceable_to_lines(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    l1 = lines[("2026-11-27", "101")]
    l2 = lines[("2026-11-28", "101")]
    d = prepare(client, "G1", "CO1", [(l1, 6000), (l2, 20000)])
    v = issue(client, d["draft_id"])
    assert v["kind"] == "ORIGINAL" and v["draft_id"] == d["draft_id"]
    # 第一晚 10000：公司 6000、住客 4000；第二晚 11000：公司 min(11000,20000)=11000、住客 0
    comp = voucher_lines(v, "COMPANY")
    guest = voucher_lines(v, "GUEST")
    assert comp[l1]["amount_cents"] == 6000 and guest[l1]["amount_cents"] == 4000
    assert comp[l2]["amount_cents"] == 11000 and guest[l2]["amount_cents"] == 0
    assert v["company_total_cents"] == 17000 and v["guest_total_cents"] == 4000
    # 每笔明细都能对回原始房费并带版本
    for ln in v["lines"]:
        assert ln["line_id"] in (l1, l2) and ln["price_version"] == 1
        assert ln["business_date"] in ("2026-11-27", "2026-11-28")
    # 额度从草稿冻结转为公司挂账
    co = client.get("/settlement/companies/CO1").json()
    assert co["draft_reserved_cents"] == 0 and co["posted_cents"] == 17000
    assert co["occupied_cents"] == 17000
    # 草稿已签发、不能撤销
    assert cancel(client, d["draft_id"], expect=409)
    assert client.get(f"/settlement/drafts/{d['draft_id']}").json()["status"] == "ISSUED"


def test_reissue_returns_same_voucher(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    d = prepare(client, "G1", "CO1", [(lines[("2026-11-27", "101")], 6000)])
    v1 = issue(client, d["draft_id"])
    v2 = issue(client, d["draft_id"])
    assert v1["voucher_id"] == v2["voucher_id"] and v2["replayed"] is True
    assert len(client.get("/settlement/vouchers").json()) == 1


def test_issued_charge_cannot_prepare_again(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    lid = lines[("2026-11-27", "101")]
    d = prepare(client, "G1", "CO1", [(lid, 6000)])
    issue(client, d["draft_id"])
    r = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": lid, "company_cap_cents": 6000}]})
    assert r.status_code == 409 and "已签发" in str(r.json()["detail"])


# ---------- 6. 签发时价格版本核对 ----------

def test_issue_rejected_when_charge_corrected_and_credit_kept(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    l1 = lines[("2026-11-27", "101")]
    l2 = lines[("2026-11-28", "101")]
    d = prepare(client, "G1", "CO1", [(l1, 6000), (l2, 5000)])
    reserved_before = client.get("/settlement/companies/CO1").json()["draft_reserved_cents"]
    # 草稿准备后、签发前，其中一笔房费被更正
    correct(client, "2026-11-27", "101", 1, 13000, "CORR-1")
    r = client.post(f"/settlement/drafts/{d['draft_id']}/issue")
    assert r.status_code == 409
    changed = r.json()["detail"]["changed_lines"]
    assert changed[0]["line_id"] == l1
    assert changed[0]["snapshot_price_version"] == 1
    assert changed[0]["current_price_version"] == 2
    # 不自动释放额度、锁仍在
    co = client.get("/settlement/companies/CO1").json()
    assert co["draft_reserved_cents"] == reserved_before
    # 该房费仍不能进别的草稿（锁未释放）
    r2 = client.post("/settlement/drafts", json={
        "group_id": "G1", "company_id": "CO1",
        "lines": [{"line_id": l1, "company_cap_cents": 1000}]})
    assert r2.status_code == 409
    # 财务撤销后按新价格重做
    cancel(client, d["draft_id"])
    bill = client.get("/billing/bills/2026-11-27").json()
    new_version = bill["lines"][0]["current_price_version"]
    d2 = prepare(client, "G1", "CO1", [(l1, 6000), (l2, 5000)])
    assert d2["lines"][0]["snapshot_price_version"] == new_version
    v = issue(client, d2["draft_id"])
    # 新净额 13000，上限 6000 -> 公司 6000、住客 7000
    comp = voucher_lines(v, "COMPANY")
    assert comp[l1]["amount_cents"] == 6000


def test_issue_rejected_draft_still_issuable_after_cancel_only(client):
    # 被拒签发的草稿状态仍是 DRAFT，可继续撤销；未撤销不能重发新草稿
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    lid = lines[("2026-11-27", "101")]
    d = prepare(client, "G1", "CO1", [(lid, 6000)])
    correct(client, "2026-11-27", "101", 1, 13000, "CORR-1")
    assert issue(client, d["draft_id"], expect=409)
    assert client.get(f"/settlement/drafts/{d['draft_id']}").json()["status"] == "DRAFT"


# ---------- 7. 补差：重算、正负差额、幂等与额度 ----------

def _issue_original(client, lines, caps):
    register_company(client, "CO1", 1000000)
    d = prepare(client, "G1", "CO1",
                [(lines[k], cap) for k, cap in caps.items()])
    return issue(client, d["draft_id"])


def test_topup_positive_and_negative_deltas(client):
    lines = setup_two_nights(client)
    l1 = lines[("2026-11-27", "101")]  # 原净额 10000，cap 8000 -> 公司8000 住客2000
    l2 = lines[("2026-11-28", "101")]  # 原净额 11000，cap 5000 -> 公司5000 住客6000
    v = _issue_original(client, lines, {
        ("2026-11-27", "101"): 8000, ("2026-11-28", "101"): 5000})
    # 第一晚更正为 12000（+2000，公司 cap 8000 不变 -> 公司+2000、住客 0 变化？）
    correct(client, "2026-11-27", "101", 1, 12000, "C1")
    # 第二晚更正为 7000（-4000，cap 5000 -> 公司应 min(7000,5000)=5000 不变，住客 6000->2000）
    correct(client, "2026-11-28", "101", 1, 7000, "C2")
    out = topup(client, v["voucher_id"], "TOP-1")
    assert out["no_delta"] is False
    tv = out["voucher"]
    assert tv["kind"] == "TOPUP" and tv["original_voucher_id"] == v["voucher_id"]
    comp = voucher_lines(tv, "COMPANY")
    guest = voucher_lines(tv, "GUEST")
    # 第一晚：新目标公司 min(12000,8000)=8000，已发 8000 -> 公司差 0；住客目标 4000，已发 2000 -> +2000
    assert l1 not in comp
    assert guest[l1]["amount_cents"] == 2000
    # 第二晚：公司目标 5000 已发 5000 -> 0；住客目标 2000，已发 6000 -> -4000
    assert l2 not in comp
    assert guest[l2]["amount_cents"] == -4000
    assert tv["company_total_cents"] == 0 and tv["guest_total_cents"] == -2000


def test_topup_company_share_can_grow_and_shrink(client):
    lines = setup_two_nights(client)
    lid = lines[("2026-11-27", "101")]  # 10000，cap 6000 -> 公司 6000 住客 4000
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    # 涨到 15000：公司目标 min(15000,6000)=6000 不变；住客 +5000
    correct(client, "2026-11-27", "101", 1, 15000, "C1")
    out = topup(client, v["voucher_id"], "T1")
    tv = out["voucher"]
    assert tv["company_total_cents"] == 0 and tv["guest_total_cents"] == 5000
    # 降到 3000：公司目标 min(3000,6000)=3000（已发 6000）-> 公司 -3000；
    # 住客目标 0，已发累计 = 原 4000 + 首次补差 5000 = 9000 -> 住客 -9000
    correct(client, "2026-11-27", "101", 2, 3000, "C2")
    out2 = topup(client, v["voucher_id"], "T2")
    tv2 = out2["voucher"]
    comp = voucher_lines(tv2, "COMPANY")
    guest = voucher_lines(tv2, "GUEST")
    assert comp[lid]["amount_cents"] == -3000 and guest[lid]["amount_cents"] == -9000
    # 公司挂账净额 = 原 6000 + 0 + (-3000) = 3000
    co = client.get("/settlement/companies/CO1").json()
    assert co["posted_cents"] == 3000


def test_topup_no_delta_completed_without_voucher(client):
    lines = setup_two_nights(client)
    lid = lines[("2026-11-27", "101")]
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    # 无更正直接补差：两方各笔均无差额
    out = topup(client, v["voucher_id"], "T0")
    assert out["no_delta"] is True and out["voucher"] is None
    # 记为已完成：不出新凭证
    assert len(client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json()) == 0
    # 同编号重试仍返回无补差
    again = topup(client, v["voucher_id"], "T0")
    assert again["no_delta"] is True and again["replayed"] is True


def test_no_delta_completed_then_corrected_needs_new_operation_id(client):
    lines = setup_two_nights(client)
    lid = lines[("2026-11-27", "101")]
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    # 首次补差无差额，编号 T0 记为已完成
    out = topup(client, v["voucher_id"], "T0")
    assert out["no_delta"] is True
    # 之后发生更正，产生真实待补差
    correct(client, "2026-11-27", "101", 1, 15000, "C1")
    view = client.get("/settlement/groups/G1").json()
    assert view["original_settlements"][0]["has_pending_topup"] is True
    # 旧编号重放仍返回“当时”的无补差结果，不会补发
    replay = topup(client, v["voucher_id"], "T0")
    assert replay["no_delta"] is True and replay["replayed"] is True
    assert len(client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json()) == 0
    # 必须用新编号才能签发补差（住客 +5000，公司 cap 6000 不变）
    new_out = topup(client, v["voucher_id"], "T1")
    assert new_out["no_delta"] is False
    assert new_out["voucher"]["guest_total_cents"] == 5000


def test_topup_operation_id_idempotent_returns_original_result(client):
    lines = setup_two_nights(client)
    lid = lines[("2026-11-27", "101")]
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    correct(client, "2026-11-27", "101", 1, 15000, "C1")
    out1 = topup(client, v["voucher_id"], "OP-IDEM")
    # 之后又有更正
    correct(client, "2026-11-27", "101", 2, 17000, "C2")
    out2 = topup(client, v["voucher_id"], "OP-IDEM")  # 同编号重试
    assert out2["replayed"] is True
    assert out2["voucher"]["voucher_id"] == out1["voucher"]["voucher_id"]
    # 返回的是首次完成时的结果（住客差 +5000），不含后来的更正
    assert out2["voucher"]["guest_total_cents"] == 5000
    # 只产生一张补差凭证
    topups = client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json()
    assert len(topups) == 1


def test_completed_operation_id_cannot_serve_another_settlement(client):
    lines = setup_two_nights(client)
    v1 = _issue_original(client, lines, {
        ("2026-11-27", "101"): 1000, ("2026-11-28", "101"): 1000})
    # 另一家公司/入住单的原凭证
    register_company(client, "CO2", 100000)
    g2_line = lines[("2026-11-27", "102")]
    d2 = prepare(client, "G2", "CO2", [(g2_line, 1000)])
    v2 = issue(client, d2["draft_id"])
    topup(client, v1["voucher_id"], "SHARED-OP")
    r = client.post(f"/settlement/vouchers/{v2['voucher_id']}/topup",
                    json={"operation_id": "SHARED-OP"})
    assert r.status_code == 409 and "另一结算" in str(r.json()["detail"])


def test_topup_insufficient_credit_issues_neither_party(client):
    lines = setup_two_nights(client)
    l1 = lines[("2026-11-27", "101")]  # 10000，cap 10000 -> 公司 10000
    l2 = lines[("2026-11-28", "101")]  # 11000，cap 1000  -> 公司 1000
    register_company(client, "CO1", 11000)  # 额度正好覆盖原挂账 11000
    d = prepare(client, "G1", "CO1", [(l1, 10000), (l2, 1000)])
    v = issue(client, d["draft_id"])
    co = client.get("/settlement/companies/CO1").json()
    assert co["posted_cents"] == 11000 and co["available_cents"] == 0
    # l1 更正涨 3000 但 cap=10000：公司份额不变，住客 +3000，不占公司额度 -> 可签发
    correct(client, "2026-11-27", "101", 1, 13000, "C1")
    out = topup(client, v["voucher_id"], "T1")
    assert out["voucher"]["company_total_cents"] == 0
    n_topups = len(client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json())

    # 先把 l1 降到 8000：公司目标 8000（已发 10000）-> 公司 -2000，释放 2000 额度
    correct(client, "2026-11-27", "101", 2, 8000, "C2")
    topup(client, v["voucher_id"], "T2")
    co = client.get("/settlement/companies/CO1").json()
    assert co["posted_cents"] == 9000 and co["available_cents"] == 2000
    # 用另一份有效草稿冻住这 2000 可用额度（G2 的房费）
    d_block = prepare(client, "G2", "CO1",
                      [(lines[("2026-11-27", "102")], 2000)])
    assert client.get("/settlement/companies/CO1").json()["available_cents"] == 0
    # l1 再涨回 12000：公司目标 min(12000,10000)=10000，已发 8000 -> 净增 2000，额度不足
    correct(client, "2026-11-27", "101", 3, 12000, "C3")
    r = client.post(f"/settlement/vouchers/{v['voucher_id']}/topup",
                    json={"operation_id": "T3-FAIL"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["company_topup_delta_cents"] == 2000
    # 两方都不签发：无新补差凭证、编号未占用、既有凭证数量不变
    assert len(client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json()) == n_topups + 1
    # 撤销阻塞草稿释放额度后，同编号重试成功
    cancel(client, d_block["draft_id"])
    out_retry = topup(client, v["voucher_id"], "T3-FAIL")
    comp = voucher_lines(out_retry["voucher"], "COMPANY")
    assert comp[l1]["amount_cents"] == 2000

def test_topup_does_not_block_corrections_or_existing_vouchers(client):
    lines = setup_two_nights(client)
    lid = lines[("2026-11-27", "101")]
    # 额度 6000 正好覆盖原公司挂账 6000；后续让公司份额产生净增以制造额度不足
    register_company(client, "CO1", 6000)
    d = prepare(client, "G1", "CO1", [(lid, 6000)])
    v = issue(client, d["draft_id"])
    assert client.get("/settlement/companies/CO1").json()["available_cents"] == 0
    # 先降价：公司份额降到 3000，补差 -3000 释放出 3000 额度
    correct(client, "2026-11-27", "101", 1, 3000, "C1")
    topup(client, v["voucher_id"], "T-DOWN")
    # 再用 G2 的草稿冻住释放出的 3000 额度
    d_block = prepare(client, "G2", "CO1",
                      [(lines[("2026-11-27", "102")], 3000)])
    # 涨回 10000：公司目标 6000（已发 3000）-> 净增 3000，可用额度为 0 -> 补差被拒
    correct(client, "2026-11-27", "101", 2, 10000, "C2")
    r = client.post(f"/settlement/vouchers/{v['voucher_id']}/topup",
                    json={"operation_id": "TX"})
    assert r.status_code == 409
    # 补差失败不影响继续更正，也不改写既有凭证
    correct(client, "2026-11-27", "101", 3, 12000, "C3")
    got = client.get(f"/settlement/vouchers/{v['voucher_id']}").json()
    assert got["voucher_id"] == v["voucher_id"] and got["company_total_cents"] == 6000
    # 原补差凭证也保持不变（仍只有降价那一笔 -3000）
    topups = client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json()
    assert len(topups) == 1 and topups[0]["company_total_cents"] == -3000
    cancel(client, d_block["draft_id"])


def test_topup_on_non_original_voucher_rejected(client):
    lines = setup_two_nights(client)
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    correct(client, "2026-11-27", "101", 1, 12000, "C1")
    tv = topup(client, v["voucher_id"], "T1")["voucher"]
    r = client.post(f"/settlement/vouchers/{tv['voucher_id']}/topup",
                    json={"operation_id": "T2"})
    assert r.status_code == 409


# ---------- 8. 额度调整 ----------

def test_lower_limit_below_occupied_rejected(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 50000)
    d = prepare(client, "G1", "CO1", [(lines[("2026-11-27", "101")], 9000)])
    r = client.post("/settlement/companies/CO1/credit-limit",
                    json={"credit_limit_cents": 8000})
    assert r.status_code == 409
    assert r.json()["detail"]["occupied_cents"] == 9000
    # 调到等于已占用可以
    ok = client.post("/settlement/companies/CO1/credit-limit",
                     json={"credit_limit_cents": 9000})
    assert ok.status_code == 200 and ok.json()["available_cents"] == 0
    issue(client, d["draft_id"])
    # 签发后占用转为挂账，仍不能低于挂账额
    r = client.post("/settlement/companies/CO1/credit-limit",
                    json={"credit_limit_cents": 8999})
    assert r.status_code == 409


def test_raise_limit_allows_more_drafts(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 5000)
    lid = lines[("2026-11-27", "101")]
    assert prepare(client, "G1", "CO1", [(lid, 6000)], expect=409)
    client.post("/settlement/companies/CO1/credit-limit",
                json={"credit_limit_cents": 6000})
    prepare(client, "G1", "CO1", [(lid, 6000)])


# ---------- 9. 查询：原凭证 / 已签发补差 / 待补差 ----------

def test_group_settlement_distinguishes_original_topups_and_pending(client):
    lines = setup_two_nights(client)
    lid = lines[("2026-11-27", "101")]
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    correct(client, "2026-11-27", "101", 1, 12000, "C1")
    topup(client, v["voucher_id"], "T1")
    correct(client, "2026-11-27", "101", 2, 14000, "C2")  # 又有新更正，产生新待补差
    view = client.get("/settlement/groups/G1").json()
    assert view["group_id"] == "G1"
    assert len(view["original_settlements"]) == 1
    entry = view["original_settlements"][0]
    assert entry["original_voucher"]["voucher_id"] == v["voucher_id"]
    assert len(entry["issued_topups"]) == 1
    assert entry["has_pending_topup"] is True
    pending = entry["pending_topup_lines"][0]
    # 当前净额 14000、cap 6000：公司目标 6000（已发 6000，差 0）；住客目标 8000，已发 6000 -> 待 +2000
    assert pending["line_id"] == lid
    assert pending["company_delta_cents"] == 0 and pending["guest_delta_cents"] == 2000
    # 再补差后无待补差
    topup(client, v["voucher_id"], "T2")
    view2 = client.get("/settlement/groups/G1").json()
    entry2 = view2["original_settlements"][0]
    assert entry2["has_pending_topup"] is False and entry2["pending_topup_lines"] == []


def test_list_filters(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    register_company(client, "CO2", 100000)
    d1 = prepare(client, "G1", "CO1", [(lines[("2026-11-27", "101")], 1000)])
    d2 = prepare(client, "G2", "CO2", [(lines[("2026-11-27", "102")], 1000)])
    issue(client, d1["draft_id"])
    assert len(client.get("/settlement/drafts", params={"status": "DRAFT"}).json()) == 1
    assert len(client.get("/settlement/drafts", params={"company_id": "CO1"}).json()) == 1
    assert len(client.get("/settlement/vouchers", params={"group_id": "G1"}).json()) == 1
    assert len(client.get("/settlement/vouchers", params={"kind": "ORIGINAL"}).json()) == 1
    cancel(client, d2["draft_id"])
    assert len(client.get("/settlement/drafts", params={"status": "CANCELLED"}).json()) == 1


# ---------- 10. 并发：串行等价、不超额度、不重复签发 ----------

def test_concurrent_drafts_on_same_charge_only_one_wins(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    register_company(client, "CO2", 100000)
    lid = lines[("2026-11-27", "101")]

    def do(i):
        r = client.post("/settlement/drafts", json={
            "group_id": "G1", "company_id": "CO1" if i == 0 else "CO2",
            "lines": [{"line_id": lid, "company_cap_cents": 1000}]})
        return r.status_code

    with ThreadPoolExecutor(max_workers=4) as ex:
        codes = sorted(ex.map(do, range(4)))
    assert codes.count(201) == 1 and codes.count(409) == 3
    locks = client.get("/settlement/drafts", params={"status": "DRAFT"}).json()
    assert len(locks) == 1


def test_concurrent_prepare_never_overuses_credit(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 15000)
    # 两份草稿各需冻结 10000，串行等价下至多一份成功
    l1 = lines[("2026-11-27", "101")]
    l2 = lines[("2026-11-28", "101")]

    def do(i):
        return client.post("/settlement/drafts", json={
            "group_id": "G1", "company_id": "CO1",
            "lines": [{"line_id": l1 if i == 0 else l2, "company_cap_cents": 10000}]}
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as ex:
        codes = sorted(ex.map(do, range(2)))
    assert codes == [201, 409]
    co = client.get("/settlement/companies/CO1").json()
    assert co["occupied_cents"] == 10000 and co["available_cents"] == 5000


def test_concurrent_issue_exactly_one_voucher(client):
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    d = prepare(client, "G1", "CO1", [(lines[("2026-11-27", "101")], 6000)])

    def do(_):
        r = client.post(f"/settlement/drafts/{d['draft_id']}/issue")
        return r.status_code, r.json().get("voucher_id")

    with ThreadPoolExecutor(max_workers=4) as ex:
        outs = list(ex.map(do, range(4)))
    ids = {vid for _, vid in outs if vid}
    assert len(ids) == 1
    assert len(client.get("/settlement/vouchers").json()) == 1


def test_concurrent_topup_same_operation_single_result(client):
    lines = setup_two_nights(client)
    v = _issue_original(client, lines, {("2026-11-27", "101"): 6000})
    correct(client, "2026-11-27", "101", 1, 12000, "C1")

    def do(_):
        r = client.post(f"/settlement/vouchers/{v['voucher_id']}/topup",
                        json={"operation_id": "CONC-TOP"})
        return r.status_code, r.json()

    with ThreadPoolExecutor(max_workers=4) as ex:
        outs = list(ex.map(do, range(4)))
    assert all(code == 200 for code, _ in outs)
    ids = {o["voucher"]["voucher_id"] for _, o in outs if not o["no_delta"]}
    assert len(ids) == 1
    assert len(client.get("/settlement/vouchers", params={"kind": "TOPUP"}).json()) == 1


def test_correction_concurrent_with_issue_has_serial_outcome(client):
    # 更正与签发并发：要么签发成功（版本未变），要么签发被拒（草稿保留、额度不释放）
    lines = setup_two_nights(client)
    register_company(client, "CO1", 100000)
    d = prepare(client, "G1", "CO1", [(lines[("2026-11-27", "101")], 6000)])

    def do_issue():
        return client.post(f"/settlement/drafts/{d['draft_id']}/issue").status_code

    def do_correct():
        return client.post("/billing/corrections", json={
            "business_date": "2026-11-27", "room_id": "101", "expected_version": 1,
            "new_price_cents": 13000, "operation_id": "CONC-CORR"}).status_code

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(do_issue)
        f2 = ex.submit(do_correct)
        issue_code, corr_code = f1.result(), f2.result()
    assert corr_code == 200
    assert issue_code in (200, 409)
    draft = client.get(f"/settlement/drafts/{d['draft_id']}").json()
    if issue_code == 200:
        assert draft["status"] == "ISSUED"
    else:
        # 串行等价：更正先于签发 -> 草稿仍 DRAFT、冻结仍在
        assert draft["status"] == "DRAFT"
        assert client.get("/settlement/companies/CO1").json()["draft_reserved_cents"] == 6000


# ---------- 11. 服务重启：凭证可查、草稿与待补差可继续 ----------

def test_restart_preserves_vouchers_drafts_and_pending_topups(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    db = str(tmp_path / "restart.db")
    app1 = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(app1) as c:
        lines = setup_two_nights(c)
        register_company(c, "CO1", 100000)
        d1 = prepare(c, "G1", "CO1", [(lines[("2026-11-27", "101")], 6000)])
        v = issue(c, d1["draft_id"])
        correct(c, "2026-11-27", "101", 1, 13000, "C1")
        # 留一个有效草稿
        d2 = prepare(c, "G1", "CO1", [(lines[("2026-11-28", "101")], 5000)])

    app2 = create_app(db_path=db, sim_start="2026-11-27T09:00:00")
    with TestClient(app2) as c2:
        # 已签发凭证可查且内容不变
        got = c2.get(f"/settlement/vouchers/{v['voucher_id']}").json()
        assert got["company_total_cents"] == 6000
        # 有效草稿可继续处理
        d2v = c2.get(f"/settlement/drafts/{d2['draft_id']}").json()
        assert d2v["status"] == "DRAFT" and d2v["reserved_cents"] == 5000
        v2 = issue(c2, d2["draft_id"])
        assert v2["kind"] == "ORIGINAL"
        # 待补差可继续，且编号幂等在重启后仍生效
        view = c2.get("/settlement/groups/G1").json()
        entry = next(e for e in view["original_settlements"]
                     if e["original_voucher"]["voucher_id"] == v["voucher_id"])
        assert entry["has_pending_topup"] is True
        out = topup(c2, v["voucher_id"], "TOP-AFTER-RESTART")
        assert out["no_delta"] is False
        again = topup(c2, v["voucher_id"], "TOP-AFTER-RESTART")
        assert again["replayed"] is True
        # 额度占用持久化：原挂账 6000(101)+5000(102)=11000；101 补差因 cap=6000
        # 公司份额不变（仅住客 +3000），故公司挂账净额仍为 11000
        co = c2.get("/settlement/companies/CO1").json()
        assert co["posted_cents"] == 11000
        # 补差凭证的住客差额已持久化
        tv = again["voucher"]
        assert tv["guest_total_cents"] == 3000 and tv["company_total_cents"] == 0
