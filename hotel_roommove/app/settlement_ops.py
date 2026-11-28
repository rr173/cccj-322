"""公司/住客房费结算的业务实现（以 mixin 形式并入 HotelService）。

能力边界：
- 只对**已日结**的房费出结算凭证，绝不改写日结账单、更正记录或前台流程；
- 不接支付、税控或外部系统；金额一律整数分，额度与承担上限不能为负。

模型与规则：
- 公司：每家公司登记一个全酒店共用的挂账额度；总占用 = 有效草稿冻结额
  + 已签发公司凭证净额（原结算 + 补差）。
- 草稿：为入住单选一笔或多笔尚未签发的日结房费，指定公司与每笔公司承担上限；
  公司承担 min(当前净额, 上限)，其余归住客；一笔房费不能同时在两个有效草稿里；
  草稿按公司份额冻结额度，撤销归还；额度不足整次拒绝。
- 签发：逐笔核对价格版本，任一笔已更正则拒绝且不释放额度（财务撤销后重做）；
  成功后同一份额度由“草稿冻结”转为“公司挂账”，草稿不可再撤销、凭证不可改写；
  重复签发已签发草稿返回原凭证。
- 补差：按原约定上限与当前净额逐笔重算两方应承担额，再扣除该笔已签发给该方的
  累计额，差额可正可负；公司补差按本次净增减计入额度，额度不足则两方都不签发；
  操作编号全局幂等，两方各笔均无差额时记为已完成、不出新的金额明细。

所有写操作在 BEGIN IMMEDIATE 事务 + 进程级锁内串行，与更正并发的结果等价于某个
串行顺序；全部状态落 SQLite，重启后可继续查询与处理。
"""

from __future__ import annotations

from .billing import CURRENCY, new_id, request_fingerprint
from .errors import ApiError

PARTY_COMPANY = "COMPANY"
PARTY_GUEST = "GUEST"
PARTIES = (PARTY_COMPANY, PARTY_GUEST)

KIND_ORIGINAL = "ORIGINAL"
KIND_TOPUP = "TOPUP"

DRAFT_DRAFT = "DRAFT"
DRAFT_ISSUED = "ISSUED"
DRAFT_CANCELLED = "CANCELLED"


def non_negative_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ApiError(400, f"{field}必须是非负整数分")
    return value


class SettlementOpsMixin:
    # ---------------- 基础查询 ----------------

    def _get_company_row(self, conn, company_id):
        row = conn.execute(
            "SELECT * FROM companies WHERE company_id=?", (company_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, f"公司 {company_id} 不存在")
        return row

    def _get_draft_row(self, conn, draft_id):
        row = conn.execute(
            "SELECT * FROM settlement_drafts WHERE draft_id=?", (draft_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, f"结算草稿 {draft_id} 不存在")
        return row

    def _get_voucher_row(self, conn, voucher_id):
        row = conn.execute(
            "SELECT * FROM settlement_vouchers WHERE voucher_id=?", (voucher_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, f"结算凭证 {voucher_id} 不存在")
        return row

    def _bill_line_row(self, conn, line_id):
        return conn.execute(
            "SELECT * FROM bill_lines WHERE line_id=?", (line_id,)
        ).fetchone()

    def _line_current(self, conn, line):
        """已日结房费的当前净额与当前价格版本（原账 + 追加更正，派生计算）。"""
        cors = self._line_corrections(conn, line["bill_id"], line["room_id"])
        net = line["price_cents"] + sum(c["delta_cents"] for c in cors)
        version = max([line["price_version"]] + [c["new_version"] for c in cors])
        return net, version

    def _company_usage(self, conn, company_id):
        """公司当前额度占用：有效草稿冻结额 + 已签发公司凭证净额。

        已签发公司凭证净额 = 全部 COMPANY 明细金额之和（原结算非负 + 补差可负）。
        """
        reserved = conn.execute(
            "SELECT COALESCE(SUM(dl.reserved_cents),0) AS n FROM settlement_drafts d "
            "JOIN settlement_draft_lines dl ON dl.draft_id=d.draft_id "
            "WHERE d.company_id=? AND d.status='DRAFT'",
            (company_id,),
        ).fetchone()["n"]
        posted = conn.execute(
            "SELECT COALESCE(SUM(vl.amount_cents),0) AS n "
            "FROM settlement_voucher_lines vl "
            "JOIN settlement_vouchers v ON v.voucher_id=vl.voucher_id "
            "WHERE v.company_id=? AND vl.party='COMPANY'",
            (company_id,),
        ).fetchone()["n"]
        return reserved, posted

    # ---------------- 公司额度 ----------------

    def register_company(self, company_id, credit_limit_cents, name=None):
        non_negative_int(credit_limit_cents, "挂账额度")
        with self.db.tx() as conn:
            now = self.now(conn)
            if conn.execute("SELECT 1 FROM companies WHERE company_id=?",
                            (company_id,)).fetchone():
                raise ApiError(409, f"公司 {company_id} 已登记")
            conn.execute(
                "INSERT INTO companies(company_id, name, credit_limit_cents, created_at, updated_at) "
                "VALUES (?,?,?,?,?)",
                (company_id, name, credit_limit_cents, now, now),
            )
            self.log(conn, "COMPANY_REGISTERED",
                     f"公司 {company_id} 登记挂账额度 {credit_limit_cents} 分")
            return self.company_view(conn, company_id)

    def update_credit_limit(self, company_id, credit_limit_cents):
        non_negative_int(credit_limit_cents, "挂账额度")
        with self.db.tx() as conn:
            company = self._get_company_row(conn, company_id)
            reserved, posted = self._company_usage(conn, company_id)
            used = reserved + posted
            if credit_limit_cents < used:
                raise ApiError(
                    409,
                    {"company_id": company_id,
                     "requested_credit_limit_cents": credit_limit_cents,
                     "occupied_cents": used, "draft_reserved_cents": reserved,
                     "posted_cents": posted,
                     "reason": "新额度不能低于当前已占用额（有效草稿冻结 + 已签发公司凭证净额）"},
                )
            now = self.now(conn)
            conn.execute(
                "UPDATE companies SET credit_limit_cents=?, updated_at=? WHERE company_id=?",
                (credit_limit_cents, now, company_id),
            )
            self.log(conn, "COMPANY_LIMIT_UPDATED",
                     f"公司 {company_id} 挂账额度 {company['credit_limit_cents']} -> "
                     f"{credit_limit_cents} 分（当前占用 {used}）")
            return self.company_view(conn, company_id)

    def company_view(self, conn, company_id):
        company = self._get_company_row(conn, company_id)
        reserved, posted = self._company_usage(conn, company_id)
        return {
            "company_id": company_id,
            "name": company["name"],
            "credit_limit_cents": company["credit_limit_cents"],
            "draft_reserved_cents": reserved,
            "posted_cents": posted,
            "occupied_cents": reserved + posted,
            "available_cents": company["credit_limit_cents"] - reserved - posted,
            "updated_at": company["updated_at"],
        }

    def get_company(self, company_id):
        with self.db.read() as conn:
            return self.company_view(conn, company_id)

    def list_companies(self):
        with self.db.read() as conn:
            return [
                self.company_view(conn, r["company_id"])
                for r in conn.execute("SELECT company_id FROM companies ORDER BY company_id")
            ]

    # ---------------- 草稿：准备 ----------------

    def prepare_settlement_draft(self, group_id, company_id, lines):
        """为入住单准备结算草稿：整次校验、整次成功或整次拒绝。"""
        if not lines:
            raise ApiError(400, "请至少选择一笔已日结房费")
        # 请求级参数校验（在事务外先做，避免脏写失败事件）
        seen_lines = set()
        for it in lines:
            line_id = it["line_id"]
            if line_id in seen_lines:
                raise ApiError(400, f"房费 {line_id} 在本请求中重复")
            seen_lines.add(line_id)
            non_negative_int(it["company_cap_cents"], f"房费 {line_id} 的公司承担上限")

        with self.db.tx() as conn:
            now = self.now(conn)
            self.get_group(conn, group_id)
            self._get_company_row(conn, company_id)

            prepared = []
            total_reserve = 0
            for it in lines:
                line_id = it["line_id"]
                cap = it["company_cap_cents"]
                line = self._bill_line_row(conn, line_id)
                if line is None:
                    raise ApiError(404, f"房费 {line_id} 不存在（须为已日结房费明细）")
                if line["group_id"] != group_id:
                    raise ApiError(
                        409,
                        f"房费 {line_id} 属于入住单 {line['group_id']}，不属于本次入住单 {group_id}",
                    )
                # 已签发过原结算的房费不能再次进入草稿（部分唯一索引是并发最终防线）
                already = conn.execute(
                    "SELECT 1 FROM settlement_voucher_lines vl "
                    "JOIN settlement_vouchers v ON v.voucher_id=vl.voucher_id "
                    "WHERE vl.line_id=? AND vl.kind='ORIGINAL' LIMIT 1",
                    (line_id,),
                ).fetchone()
                if already:
                    raise ApiError(
                        409, f"房费 {line_id} 已签发过原结算凭证，不能再次准备草稿"
                    )
                # 一笔房费不能同时在两个有效草稿里
                lock = conn.execute(
                    "SELECT 1 FROM settlement_active_locks WHERE line_id=?", (line_id,)
                ).fetchone()
                if lock:
                    raise ApiError(409, f"房费 {line_id} 已在另一个有效结算草稿中")
                net, version = self._line_current(conn, line)
                reserve = min(net, cap)
                prepared.append({
                    "line": line, "cap": cap, "net": net, "version": version,
                    "reserve": reserve,
                })
                total_reserve += reserve

            # 额度总占用含本次冻结；不足则整次拒绝，不写入任何草稿/锁
            reserved, posted = self._company_usage(conn, company_id)
            company = self._get_company_row(conn, company_id)
            if reserved + posted + total_reserve > company["credit_limit_cents"]:
                raise ApiError(
                    409,
                    {"company_id": company_id,
                     "credit_limit_cents": company["credit_limit_cents"],
                     "occupied_cents": reserved + posted,
                     "draft_reserved_cents": reserved, "posted_cents": posted,
                     "requested_reserve_cents": total_reserve,
                     "reason": "公司挂账额度不足，本次草稿整次拒绝"},
                )

            draft_id = new_id("DRAFT")
            conn.execute(
                "INSERT INTO settlement_drafts(draft_id, group_id, company_id, status, "
                "created_at, updated_at) VALUES (?,?,?, 'DRAFT', ?, ?)",
                (draft_id, group_id, company_id, now, now),
            )
            for p in prepared:
                ln = p["line"]
                conn.execute(
                    "INSERT INTO settlement_draft_lines(draft_id, line_id, company_cap_cents, "
                    "snapshot_net_cents, snapshot_price_version, reserved_cents, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (draft_id, ln["line_id"], p["cap"], p["net"], p["version"],
                     p["reserve"], now),
                )
                conn.execute(
                    "INSERT INTO settlement_active_locks(line_id, draft_id) VALUES (?,?)",
                    (ln["line_id"], draft_id),
                )
            self.log(conn, "SETTLEMENT_DRAFT_PREPARED",
                     f"入住单 {group_id} 结算草稿 {draft_id}（公司 {company_id}）："
                     f"{len(prepared)} 笔房费，冻结公司额度 {total_reserve} 分",
                     group_id=group_id)
            return self.draft_view(conn, self._get_draft_row(conn, draft_id))

    # ---------------- 草稿：撤销 / 签发 ----------------

    def cancel_settlement_draft(self, draft_id):
        with self.db.tx() as conn:
            draft = self._get_draft_row(conn, draft_id)
            if draft["status"] != DRAFT_DRAFT:
                raise ApiError(
                    409,
                    f"草稿状态为 {draft['status']}：已签发草稿不能撤销，已撤销草稿不能重复撤销",
                )
            now = self.now(conn)
            released = conn.execute(
                "SELECT COALESCE(SUM(reserved_cents),0) AS n "
                "FROM settlement_draft_lines WHERE draft_id=?", (draft_id,)
            ).fetchone()["n"]
            conn.execute(
                "UPDATE settlement_drafts SET status='CANCELLED', updated_at=? WHERE draft_id=?",
                (now, draft_id),
            )
            conn.execute("DELETE FROM settlement_active_locks WHERE draft_id=?", (draft_id,))
            self.log(conn, "SETTLEMENT_DRAFT_CANCELLED",
                     f"结算草稿 {draft_id} 撤销，归还公司冻结额度 {released} 分",
                     group_id=draft["group_id"])
            return self.draft_view(conn, self._get_draft_row(conn, draft_id))

    def issue_settlement_draft(self, draft_id):
        """核对价格版本后签发原结算凭证；重复签发返回原凭证。"""
        with self.db.tx() as conn:
            draft = self._get_draft_row(conn, draft_id)

            # 幂等：已签发草稿重复签发，返回原凭证（即使之后房费又被更正）
            if draft["status"] == DRAFT_ISSUED:
                self.log(conn, "SETTLEMENT_ISSUE_REPLAY",
                         f"草稿 {draft_id} 已签发，重复签发返回原凭证 {draft['issued_voucher_id']}")
                view = self.voucher_view(
                    conn, self._get_voucher_row(conn, draft["issued_voucher_id"])
                )
                view["replayed"] = True
                return view
            if draft["status"] != DRAFT_DRAFT:
                raise ApiError(409, f"草稿状态为 {draft['status']}，不能签发")

            now = self.now(conn)
            dlines = conn.execute(
                "SELECT * FROM settlement_draft_lines WHERE draft_id=? ORDER BY id",
                (draft_id,),
            ).fetchall()

            # 签发前逐笔核对价格版本：任一笔已更正则整份草稿拒绝，
            # 不自动释放额度（锁与冻结保留），财务撤销后可重做。
            changed = []
            current = {}
            for dl in dlines:
                line = self._bill_line_row(conn, dl["line_id"])
                net, version = self._line_current(conn, line)
                current[dl["line_id"]] = (line, net, version)
                if version != dl["snapshot_price_version"]:
                    changed.append({
                        "line_id": dl["line_id"],
                        "business_date": line["business_date"],
                        "room_id": line["room_id"],
                        "snapshot_price_version": dl["snapshot_price_version"],
                        "current_price_version": version,
                    })
            if changed:
                self.log(conn, "SETTLEMENT_ISSUE_REJECTED",
                         f"草稿 {draft_id} 含 {len(changed)} 笔已更正房费，拒绝签发且不释放额度",
                         group_id=draft["group_id"])
                raise ApiError(
                    409,
                    {"draft_id": draft_id, "changed_lines": changed,
                     "reason": "草稿中存在已更正房费，价格版本不一致；请撤销草稿后按当前价格重做"},
                )

            voucher_id = new_id("VOUCH")
            conn.execute(
                "INSERT INTO settlement_vouchers(voucher_id, draft_id, group_id, company_id, "
                "kind, operation_id, original_voucher_id, currency, created_at) "
                "VALUES (?,?,?,?, 'ORIGINAL', NULL, NULL, ?, ?)",
                (voucher_id, draft_id, draft["group_id"], draft["company_id"], CURRENCY, now),
            )

            company_total = guest_total = 0
            for dl in dlines:
                line, net, version = current[dl["line_id"]]
                company_amt = min(net, dl["company_cap_cents"])
                guest_amt = net - company_amt
                common = (voucher_id, dl["line_id"], line["business_date"],
                          line["room_id"], line["group_id"], KIND_ORIGINAL,
                          dl["company_cap_cents"], version, now)
                conn.execute(
                    "INSERT INTO settlement_voucher_lines(voucher_id, line_id, party, kind, "
                    "business_date, room_id, group_id, amount_cents, net_cents, "
                    "company_cap_cents, price_version, created_at) "
                    "VALUES (?,?, 'COMPANY', ?,?,?,?,?,?,?,?,?)",
                    (common[0], common[1], common[5], common[2], common[3], common[4],
                     company_amt, net, common[6], common[7], common[8]),
                )
                conn.execute(
                    "INSERT INTO settlement_voucher_lines(voucher_id, line_id, party, kind, "
                    "business_date, room_id, group_id, amount_cents, net_cents, "
                    "company_cap_cents, price_version, created_at) "
                    "VALUES (?,?, 'GUEST', ?,?,?,?,?,?,?,?,?)",
                    (common[0], common[1], common[5], common[2], common[3], common[4],
                     guest_amt, net, common[6], common[7], common[8]),
                )
                company_total += company_amt
                guest_total += guest_amt

            # 同一份额度由“草稿冻结”转为“公司挂账”：删锁、草稿置已签发
            conn.execute("DELETE FROM settlement_active_locks WHERE draft_id=?", (draft_id,))
            conn.execute(
                "UPDATE settlement_drafts SET status='ISSUED', updated_at=?, issued_at=?, "
                "issued_voucher_id=? WHERE draft_id=?",
                (now, now, voucher_id, draft_id),
            )
            self.log(conn, "SETTLEMENT_VOUCHER_ISSUED",
                     f"草稿 {draft_id} 签发原结算凭证 {voucher_id}：公司 {company_total} 分、"
                     f"住客 {guest_total} 分，冻结额度转为公司挂账",
                     group_id=draft["group_id"])
            return self.voucher_view(conn, self._get_voucher_row(conn, voucher_id))

    # ---------------- 补差 ----------------

    def issue_topup(self, original_voucher_id, operation_id):
        """对整份原结算签发补差；操作编号全局幂等，额度不足两方都不签发。"""
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ApiError(400, "必须提供操作编号 operation_id")
        operation_id = operation_id.strip()
        fingerprint = request_fingerprint({
            "original_voucher_id": original_voucher_id,
            "operation_id": operation_id,
        })

        with self.db.tx() as conn:
            # 编号幂等优先：同编号重试永远返回原结果
            prior = conn.execute(
                "SELECT * FROM settlement_topup_requests WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if prior is not None:
                if prior["request_fingerprint"] != fingerprint or \
                        prior["original_voucher_id"] != original_voucher_id:
                    raise ApiError(
                        409,
                        f"操作编号 {operation_id} 已用于另一结算的补差请求，不能复用",
                    )
                self.log(conn, "SETTLEMENT_TOPUP_REPLAY",
                         f"补差操作编号 {operation_id} 重发，返回原结果",
                         group_id=original_voucher_id)
                return self._topup_result(conn, prior, replay=True)

            original = self._get_voucher_row(conn, original_voucher_id)
            if original["kind"] != KIND_ORIGINAL:
                raise ApiError(409, f"凭证 {original_voucher_id} 不是原结算凭证，不能对其补差")

            now = self.now(conn)
            # 原凭证的逐笔明细（以房费 + 方为粒度），按原约定上限与当前净额重算
            base_rows = conn.execute(
                "SELECT * FROM settlement_voucher_lines WHERE voucher_id=? AND kind='ORIGINAL' "
                "ORDER BY id",
                (original_voucher_id,),
            ).fetchall()
            # line_id -> 基础行（取一行公共字段即可，cap/version 两方一致）
            line_calc = []
            for base in base_rows:
                if base["party"] != PARTY_COMPANY:
                    continue
                line = self._bill_line_row(conn, base["line_id"])
                net, version = self._line_current(conn, line)
                target_company = min(net, base["company_cap_cents"])
                target_guest = net - target_company
                line_calc.append({
                    "line": line, "cap": base["company_cap_cents"], "net": net,
                    "version": version, "target_company": target_company,
                    "target_guest": target_guest,
                })

            details = []
            company_delta_sum = guest_delta_sum = 0
            any_delta = False
            for calc in line_calc:
                line = calc["line"]
                issued = self._issued_by_party(
                    conn, line["line_id"], original_voucher_id
                )
                d_company = calc["target_company"] - issued[PARTY_COMPANY]
                d_guest = calc["target_guest"] - issued[PARTY_GUEST]
                if d_company != 0 or d_guest != 0:
                    any_delta = True
                company_delta_sum += d_company
                guest_delta_sum += d_guest
                details.append({
                    "line_id": line["line_id"],
                    "business_date": line["business_date"],
                    "room_id": line["room_id"],
                    "group_id": line["group_id"],
                    "company_cap_cents": calc["cap"],
                    "current_net_cents": calc["net"],
                    "current_price_version": calc["version"],
                    "target_company_cents": calc["target_company"],
                    "target_guest_cents": calc["target_guest"],
                    "issued_company_cents": issued[PARTY_COMPANY],
                    "issued_guest_cents": issued[PARTY_GUEST],
                    "company_delta_cents": d_company,
                    "guest_delta_cents": d_guest,
                })

            # 无任何差额：记为已完成，不出新凭证/明细
            if not any_delta:
                conn.execute(
                    "INSERT INTO settlement_topup_requests(operation_id, original_voucher_id, "
                    "request_fingerprint, result_voucher_id, no_delta, created_at) "
                    "VALUES (?,?,?,NULL,1,?)",
                    (operation_id, original_voucher_id, fingerprint, now),
                )
                self.log(conn, "SETTLEMENT_TOPUP_NO_DELTA",
                         f"原结算 {original_voucher_id} 补差（编号 {operation_id}）："
                         f"两方各笔均无差额，记为已完成，不出新凭证",
                         group_id=original["group_id"])
                return {
                    "operation_id": operation_id,
                    "original_voucher_id": original_voucher_id,
                    "no_delta": True,
                    "voucher": None,
                    "details": details,
                    "replayed": False,
                }

            # 公司补差按本次净增减计入额度；不足则两方都不签发，也不记完成编号，
            # 不影响房价更正与既有凭证，调用方可在额度恢复后用同编号重试。
            reserved, posted = self._company_usage(conn, original["company_id"])
            company = self._get_company_row(conn, original["company_id"])
            if reserved + posted + company_delta_sum > company["credit_limit_cents"]:
                raise ApiError(
                    409,
                    {"company_id": original["company_id"],
                     "credit_limit_cents": company["credit_limit_cents"],
                     "occupied_cents": reserved + posted,
                     "company_topup_delta_cents": company_delta_sum,
                     "guest_topup_delta_cents": guest_delta_sum,
                     "reason": "公司挂账额度不足，本次补差两方均不签发；不影响更正与既有凭证"},
                )

            voucher_id = new_id("VTOP")
            conn.execute(
                "INSERT INTO settlement_vouchers(voucher_id, draft_id, group_id, company_id, "
                "kind, operation_id, original_voucher_id, currency, created_at) "
                "VALUES (?,NULL,?,?, 'TOPUP', ?,?, ?,?)",
                (voucher_id, original["group_id"], original["company_id"],
                 operation_id, original_voucher_id, CURRENCY, now),
            )
            for d in details:
                if d["company_delta_cents"] == 0 and d["guest_delta_cents"] == 0:
                    continue  # 无差额的笔不出明细；累计口径仍由已签发明细派生
                line = self._bill_line_row(conn, d["line_id"])
                for party, delta in (
                    (PARTY_COMPANY, d["company_delta_cents"]),
                    (PARTY_GUEST, d["guest_delta_cents"]),
                ):
                    if delta == 0:
                        continue
                    conn.execute(
                        "INSERT INTO settlement_voucher_lines(voucher_id, line_id, party, kind, "
                        "business_date, room_id, group_id, amount_cents, net_cents, "
                        "company_cap_cents, price_version, created_at) "
                        "VALUES (?,?,?,?, 'TOPUP',?,?,?,?,?,?,?)",
                        (voucher_id, d["line_id"], party, d["business_date"], d["room_id"],
                         d["group_id"], delta, d["current_net_cents"],
                         d["company_cap_cents"], d["current_price_version"], now),
                    )
            conn.execute(
                "INSERT INTO settlement_topup_requests(operation_id, original_voucher_id, "
                "request_fingerprint, result_voucher_id, no_delta, created_at) "
                "VALUES (?,?,?,?,0,?)",
                (operation_id, original_voucher_id, fingerprint, voucher_id, now),
            )
            self.log(conn, "SETTLEMENT_TOPUP_ISSUED",
                     f"原结算 {original_voucher_id} 签发补差凭证 {voucher_id}（编号 {operation_id}）："
                     f"公司差额 {company_delta_sum:+d}、住客差额 {guest_delta_sum:+d}",
                     group_id=original["group_id"])
            return {
                "operation_id": operation_id,
                "original_voucher_id": original_voucher_id,
                "no_delta": False,
                "voucher": self.voucher_view(
                    conn, self._get_voucher_row(conn, voucher_id)
                ),
                "details": details,
                "replayed": False,
            }

    def _topup_result(self, conn, request_row, replay=False):
        """补差编号重放：返回与首次完成时一致的原结果（含 no_delta）。"""
        if request_row["no_delta"]:
            return {
                "operation_id": request_row["operation_id"],
                "original_voucher_id": request_row["original_voucher_id"],
                "no_delta": True,
                "voucher": None,
                "details": [],
                "replayed": replay,
            }
        voucher = self._get_voucher_row(conn, request_row["result_voucher_id"])
        return {
            "operation_id": request_row["operation_id"],
            "original_voucher_id": request_row["original_voucher_id"],
            "no_delta": False,
            "voucher": self.voucher_view(conn, voucher),
            "details": self._topup_details(conn, request_row["original_voucher_id"]),
            "replayed": replay,
        }

    def _topup_details(self, conn, original_voucher_id):
        """当前视角下逐笔重算的补差明细（含本次应补差与已签发累计），供查询与结果展示。"""
        base_rows = conn.execute(
            "SELECT * FROM settlement_voucher_lines WHERE voucher_id=? AND kind='ORIGINAL' "
            "AND party='COMPANY' ORDER BY id",
            (original_voucher_id,),
        ).fetchall()
        details = []
        for base in base_rows:
            line = self._bill_line_row(conn, base["line_id"])
            net, version = self._line_current(conn, line)
            target_company = min(net, base["company_cap_cents"])
            target_guest = net - target_company
            issued = self._issued_by_party(conn, line["line_id"], original_voucher_id)
            details.append({
                "line_id": line["line_id"],
                "business_date": line["business_date"],
                "room_id": line["room_id"],
                "group_id": line["group_id"],
                "company_cap_cents": base["company_cap_cents"],
                "current_net_cents": net,
                "current_price_version": version,
                "target_company_cents": target_company,
                "target_guest_cents": target_guest,
                "issued_company_cents": issued[PARTY_COMPANY],
                "issued_guest_cents": issued[PARTY_GUEST],
                "company_delta_cents": target_company - issued[PARTY_COMPANY],
                "guest_delta_cents": target_guest - issued[PARTY_GUEST],
            })
        return details

    # ---------------- 查询：草稿 / 凭证 / 入住单视角 ----------------

    def _issued_by_party(self, conn, line_id, original_voucher_id):
        """某笔房费在指定原结算链路下，已签发给各方的累计金额。

        链路 = 原凭证本身 + 所有 original_voucher_id 指向它的补差凭证；
        原结算非负、补差差额可正可负，累计为两方各自的代数和。
        """
        out = {}
        for party in PARTIES:
            out[party] = conn.execute(
                "SELECT COALESCE(SUM(vl.amount_cents),0) AS n "
                "FROM settlement_voucher_lines vl "
                "JOIN settlement_vouchers v ON v.voucher_id=vl.voucher_id "
                "WHERE vl.line_id=? AND vl.party=? "
                "AND (v.voucher_id=? OR v.original_voucher_id=?)",
                (line_id, party, original_voucher_id, original_voucher_id),
            ).fetchone()["n"]
        return out

    def _draft_line_view(self, conn, dl):
        line = self._bill_line_row(conn, dl["line_id"])
        net, version = self._line_current(conn, line)
        return {
            "line_id": dl["line_id"],
            "bill_id": line["bill_id"],
            "business_date": line["business_date"],
            "room_id": line["room_id"],
            "group_id": line["group_id"],
            "company_cap_cents": dl["company_cap_cents"],
            "snapshot_net_cents": dl["snapshot_net_cents"],
            "snapshot_price_version": dl["snapshot_price_version"],
            "reserved_cents": dl["reserved_cents"],
            "current_net_cents": net,
            "current_price_version": version,
            "price_changed": version != dl["snapshot_price_version"],
        }

    def draft_view(self, conn, draft):
        lines = [
            self._draft_line_view(conn, dl)
            for dl in conn.execute(
                "SELECT * FROM settlement_draft_lines WHERE draft_id=? ORDER BY id",
                (draft["draft_id"],),
            )
        ]
        return {
            "draft_id": draft["draft_id"],
            "group_id": draft["group_id"],
            "company_id": draft["company_id"],
            "status": draft["status"],
            "created_at": draft["created_at"],
            "updated_at": draft["updated_at"],
            "issued_at": draft["issued_at"],
            "issued_voucher_id": draft["issued_voucher_id"],
            "reserved_cents": sum(l["reserved_cents"] for l in lines),
            "line_count": len(lines),
            "lines": lines,
        }

    def get_draft(self, draft_id):
        with self.db.read() as conn:
            return self.draft_view(conn, self._get_draft_row(conn, draft_id))

    def list_drafts(self, group_id=None, company_id=None, status=None):
        with self.db.read() as conn:
            q, args = "SELECT * FROM settlement_drafts WHERE 1=1", []
            if group_id is not None:
                q += " AND group_id=?"
                args.append(group_id)
            if company_id is not None:
                q += " AND company_id=?"
                args.append(company_id)
            if status is not None:
                q += " AND status=?"
                args.append(status)
            q += " ORDER BY created_at, draft_id"
            return [self.draft_view(conn, r) for r in conn.execute(q, args)]

    def _voucher_line_view(self, vl):
        return {
            "line_id": vl["line_id"],           # 逐笔对回原始日结房费
            "party": vl["party"],
            "kind": vl["kind"],
            "business_date": vl["business_date"],
            "room_id": vl["room_id"],
            "group_id": vl["group_id"],
            "amount_cents": vl["amount_cents"],  # 原结算非负；补差差额可正可负
            "net_cents": vl["net_cents"],
            "company_cap_cents": vl["company_cap_cents"],
            "price_version": vl["price_version"],
        }

    def voucher_view(self, conn, voucher):
        lines = [
            self._voucher_line_view(vl)
            for vl in conn.execute(
                "SELECT * FROM settlement_voucher_lines WHERE voucher_id=? ORDER BY id",
                (voucher["voucher_id"],),
            )
        ]
        company_total = sum(
            vl["amount_cents"] for vl in lines if vl["party"] == PARTY_COMPANY
        )
        guest_total = sum(
            vl["amount_cents"] for vl in lines if vl["party"] == PARTY_GUEST
        )
        return {
            "voucher_id": voucher["voucher_id"],
            "draft_id": voucher["draft_id"],
            "group_id": voucher["group_id"],
            "company_id": voucher["company_id"],
            "kind": voucher["kind"],
            "operation_id": voucher["operation_id"],
            "original_voucher_id": voucher["original_voucher_id"],
            "currency": voucher["currency"],
            "created_at": voucher["created_at"],
            "company_total_cents": company_total,
            "guest_total_cents": guest_total,
            "lines": lines,
        }

    def get_voucher(self, voucher_id):
        with self.db.read() as conn:
            return self.voucher_view(conn, self._get_voucher_row(conn, voucher_id))

    def list_vouchers(self, group_id=None, company_id=None, kind=None):
        with self.db.read() as conn:
            q, args = "SELECT * FROM settlement_vouchers WHERE 1=1", []
            if group_id is not None:
                q += " AND group_id=?"
                args.append(group_id)
            if company_id is not None:
                q += " AND company_id=?"
                args.append(company_id)
            if kind is not None:
                q += " AND kind=?"
                args.append(kind)
            q += " ORDER BY created_at, voucher_id"
            return [self.voucher_view(conn, r) for r in conn.execute(q, args)]

    def group_settlement(self, group_id):
        """入住单结算总览：区分原凭证、已签发补差与当前待补差。"""
        with self.db.read() as conn:
            self.get_group(conn, group_id)
            drafts = [
                self.draft_view(conn, r)
                for r in conn.execute(
                    "SELECT * FROM settlement_drafts WHERE group_id=? "
                    "ORDER BY created_at, draft_id", (group_id,)
                )
            ]
            vouchers = [
                self.voucher_view(conn, r)
                for r in conn.execute(
                    "SELECT * FROM settlement_vouchers WHERE group_id=? "
                    "ORDER BY created_at, voucher_id", (group_id,)
                )
            ]
            originals = [v for v in vouchers if v["kind"] == KIND_ORIGINAL]
            original_out = []
            for ov in originals:
                topups = [
                    self.voucher_view(conn, r)
                    for r in conn.execute(
                        "SELECT * FROM settlement_vouchers WHERE original_voucher_id=? "
                        "ORDER BY created_at, voucher_id", (ov["voucher_id"],)
                    )
                ]
                pending = self._topup_details(conn, ov["voucher_id"])
                pending_lines = [d for d in pending
                                 if d["company_delta_cents"] != 0 or d["guest_delta_cents"] != 0]
                original_out.append({
                    "original_voucher": ov,
                    "issued_topups": topups,
                    "pending_topup_lines": pending_lines,
                    "has_pending_topup": bool(pending_lines),
                })
            return {
                "group_id": group_id,
                "drafts": drafts,
                "vouchers": vouchers,
                "original_settlements": original_out,
            }
