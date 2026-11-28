"""夜间房费日结的业务实现（以 mixin 形式并入 HotelService）。

对外能力：
- 登记某营业日各房间的房价（非负整数分；零价是有效价格，不视为缺价）；
- 过夜后按营业日结账：按 D+1 00:00 前一刻的实际占房快照出账，一房一笔；
- 任一应收费房间缺价则整日拒绝并列出缺价房间；
- 同一营业日只结一次（幂等、并发/重发/重启均不重复出账，读不到半份账）；
- 按营业日或入住单查询明细与净额（原账、更正与更正后净额都可查）；
- 已结账房费的价格更正：凭原账营业日、房号与账单当前价格版本登记，
  只追加新旧差额，不覆盖原账或既有更正，不按当前住客重新归属，
  过期版本不能覆盖较新结果；操作编号幂等（同内容返回原结果，异内容拒绝）。
"""

from __future__ import annotations

from .billing import (
    BILL_STATUS_SETTLED,
    CURRENCY,
    business_cutoff,
    new_id,
    occupancy_before,
    parse_business_date,
    request_fingerprint,
)
from .errors import ApiError


class BillingOpsMixin:
    # ---------------- 通用 ----------------

    def _billing_enabled_at(self, conn):
        row = conn.execute(
            "SELECT value FROM billing_meta WHERE key='enabled_at'"
        ).fetchone()
        return row["value"] if row else None

    def billing_status(self):
        """房费日结启用信息与已出账单概况（便于财务核对口径）。"""
        with self.db.read() as conn:
            bills = conn.execute(
                "SELECT business_date FROM bills ORDER BY business_date"
            ).fetchall()
            return {
                "enabled_at": self._billing_enabled_at(conn),
                "currency": CURRENCY,
                "settled_business_dates": [b["business_date"] for b in bills],
            }

    def _bill_row(self, conn, business_date):
        return conn.execute(
            "SELECT * FROM bills WHERE business_date=?", (business_date,)
        ).fetchone()

    def _price_row(self, conn, business_date, room_id):
        return conn.execute(
            "SELECT * FROM room_prices WHERE business_date=? AND room_id=?",
            (business_date, room_id),
        ).fetchone()

    def _line_corrections(self, conn, bill_id, room_id):
        return conn.execute(
            "SELECT * FROM bill_corrections WHERE bill_id=? AND room_id=? ORDER BY id",
            (bill_id, room_id),
        ).fetchall()

    @staticmethod
    def _correction_view(c):
        return {
            "correction_id": c["correction_id"],
            "operation_id": c["operation_id"],
            "bill_id": c["bill_id"],
            "business_date": c["business_date"],
            "room_id": c["room_id"],
            "group_id": c["group_id"],
            "old_price_cents": c["old_price_cents"],
            "new_price_cents": c["new_price_cents"],
            "delta_cents": c["delta_cents"],
            "old_version": c["old_version"],
            "new_version": c["new_version"],
            "reason": c["reason"],
            "net_after_cents": c["net_after_cents"],
            "created_at": c["created_at"],
        }

    def _line_view(self, conn, line):
        cors = self._line_corrections(conn, line["bill_id"], line["room_id"])
        current_price = line["price_cents"] + sum(c["delta_cents"] for c in cors)
        current_version = max([line["price_version"]] + [c["new_version"] for c in cors])
        return {
            "line_id": line["line_id"],
            "bill_id": line["bill_id"],
            "business_date": line["business_date"],
            "group_id": line["group_id"],
            "room_id": line["room_id"],
            "price_cents": line["price_cents"],                 # 原账金额（永不改写）
            "price_version": line["price_version"],             # 原账记账价格版本
            "current_price_cents": current_price,               # 含更正后的当前金额
            "current_price_version": current_version,           # 账单当前价格版本
            "corrections": [self._correction_view(c) for c in cors],
            "net_cents": current_price,
        }

    def _bill_view(self, conn, bill):
        lines = conn.execute(
            "SELECT * FROM bill_lines WHERE bill_id=? ORDER BY room_id", (bill["bill_id"],)
        ).fetchall()
        line_views = [self._line_view(conn, ln) for ln in lines]
        original_total = sum(lv["price_cents"] for lv in line_views)
        net_total = sum(lv["net_cents"] for lv in line_views)
        return {
            "bill_id": bill["bill_id"],
            "business_date": bill["business_date"],
            "status": bill["status"],
            "cutoff_at": bill["cutoff_at"],
            "currency": bill["currency"],
            "settled_at": bill["created_at"],
            "lines": line_views,
            "original_total_cents": original_total,
            "corrections_total_cents": net_total - original_total,
            "net_cents": net_total,
        }

    # ---------------- 房价登记 ----------------

    def _write_price(self, conn, business_date, room_id, price_cents, source,
                     operation_id=None, reason=None):
        cur = self._price_row(conn, business_date, room_id)
        version = (cur["version"] + 1) if cur else 1
        now = self.now(conn)
        if cur:
            conn.execute(
                "UPDATE room_prices SET price_cents=?, version=?, updated_at=? "
                "WHERE business_date=? AND room_id=?",
                (price_cents, version, now, business_date, room_id),
            )
        else:
            conn.execute(
                "INSERT INTO room_prices(business_date, room_id, price_cents, version, updated_at) "
                "VALUES (?,?,?,?,?)",
                (business_date, room_id, price_cents, version, now),
            )
        conn.execute(
            "INSERT INTO room_price_versions(business_date, room_id, version, price_cents, "
            "source, operation_id, reason, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (business_date, room_id, version, price_cents, source, operation_id, reason, now),
        )
        return version

    def set_room_prices(self, business_date, items):
        """登记/直接修改某营业日各房间房价。已结账房间的收费只能走更正。"""
        d = parse_business_date(business_date)
        d_str = d.isoformat()
        if not items:
            raise ApiError(400, "请至少提供一个房间的房价")
        # 同请求内房间不可重复
        seen = set()
        for it in items:
            room_id = it["room_id"]
            price = it["price_cents"]
            if room_id in seen:
                raise ApiError(400, f"房间 {room_id} 在本请求中重复")
            seen.add(room_id)
            if isinstance(price, bool) or not isinstance(price, int) or price < 0:
                raise ApiError(400, f"房间 {room_id} 的房价必须是非负整数分")

        with self.db.tx() as conn:
            bill = self._bill_row(conn, d_str)
            for it in items:
                room_id = it["room_id"]
                self.get_room(conn, room_id)
                if bill is not None:
                    charged = conn.execute(
                        "SELECT 1 FROM bill_lines WHERE bill_id=? AND room_id=?",
                        (bill["bill_id"], room_id),
                    ).fetchone()
                    if charged:
                        raise ApiError(
                            409,
                            f"营业日 {d_str} 房间 {room_id} 已结账，已结账的收费只能通过更正改变",
                        )
            out = []
            for it in items:
                self._write_price(conn, d_str, it["room_id"], it["price_cents"], "MANUAL")
                self.log(
                    conn, "ROOM_PRICE_SET",
                    f"营业日 {d_str} 房间 {it['room_id']} 房价登记为 {it['price_cents']} 分",
                    room_id=it["room_id"],
                )
                out.append(self._price_view(conn, d_str, it["room_id"]))
            return out

    def _price_view(self, conn, business_date, room_id):
        r = self._price_row(conn, business_date, room_id)
        return {
            "business_date": business_date,
            "room_id": room_id,
            "price_cents": r["price_cents"],
            "version": r["version"],
            "updated_at": r["updated_at"],
        }

    def list_room_prices(self, business_date=None, room_id=None):
        with self.db.read() as conn:
            q, args = "SELECT * FROM room_prices WHERE 1=1", []
            if business_date is not None:
                args.append(parse_business_date(business_date).isoformat())
                q += " AND business_date=?"
            if room_id is not None:
                args.append(room_id)
                q += " AND room_id=?"
            q += " ORDER BY business_date, room_id"
            return [
                {
                    "business_date": r["business_date"],
                    "room_id": r["room_id"],
                    "price_cents": r["price_cents"],
                    "version": r["version"],
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute(q, args)
            ]

    # ---------------- 日结 ----------------

    def settle_day(self, business_date):
        """对营业日结账：按 D+1 00:00 前一刻的实际占房快照出一房一笔。

        幂等：该营业日已有账单则原样返回，不重复出账。
        """
        d = parse_business_date(business_date)
        d_str = d.isoformat()
        cutoff = business_cutoff(d)
        with self.db.tx() as conn:
            existing = self._bill_row(conn, d_str)
            if existing is not None:
                self.log(conn, "BILL_SETTLE_REPLAY",
                         f"营业日 {d_str} 已结账，返回原账单 {existing['bill_id']}，不重复出账")
                view = self._bill_view(conn, existing)
                view["replayed"] = True
                return view

            now = self.now(conn)
            enabled_at = self._billing_enabled_at(conn)
            if enabled_at is not None and cutoff <= enabled_at:
                raise ApiError(
                    409,
                    f"营业日 {d_str} 的截止时刻 {cutoff} 不晚于房费日结启用时刻 {enabled_at}，"
                    f"不予结账（不补造启用前的记录）",
                )
            if now < cutoff:
                raise ApiError(
                    409,
                    f"营业日 {d_str} 尚未过夜（需模拟时间到达截止时刻 {cutoff}，当前 {now}），不能结账",
                )

            snap = occupancy_before(conn, cutoff)  # room_id -> group_id；无人在店则为空，出空账净额 0
            missing = sorted(
                room for room in snap if self._price_row(conn, d_str, room) is None
            )
            if missing:
                self.log(
                    conn, "BILL_SETTLE_REJECTED",
                    f"营业日 {d_str} 结账被拒：缺价房间 {'/'.join(missing)}",
                )
                raise ApiError(
                    409,
                    {"business_date": d_str, "missing_price_rooms": missing,
                     "reason": "以下应收费房间缺少房价，整日拒绝结账；补齐后可重试"},
                )

            bill_id = new_id("BILL")
            conn.execute(
                "INSERT INTO bills(bill_id, business_date, status, cutoff_at, currency, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (bill_id, d_str, BILL_STATUS_SETTLED, cutoff, CURRENCY, now),
            )
            for room_id in sorted(snap):
                group_id = snap[room_id]
                price = self._price_row(conn, d_str, room_id)
                conn.execute(
                    "INSERT INTO bill_lines(line_id, bill_id, business_date, group_id, room_id, "
                    "price_cents, price_version, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (new_id("LINE"), bill_id, d_str, group_id, room_id,
                     price["price_cents"], price["version"], now),
                )
            self.log(
                conn, "BILL_SETTLED",
                f"营业日 {d_str} 日结完成：{len(snap)} 笔房费，截止时刻 {cutoff} 前一刻的实际占房",
            )
            return self._bill_view(conn, self._bill_row(conn, d_str))

    def get_bill(self, business_date):
        d = parse_business_date(business_date)
        with self.db.read() as conn:
            bill = self._bill_row(conn, d.isoformat())
            if bill is None:
                raise ApiError(404, f"营业日 {d.isoformat()} 尚未结账")
            return self._bill_view(conn, bill)

    def list_bills(self):
        with self.db.read() as conn:
            return [
                self._bill_view(conn, b)
                for b in conn.execute("SELECT * FROM bills ORDER BY business_date")
            ]

    def group_bill(self, group_id):
        """按入住单（住客组）查房费明细与净额，跨营业日汇总。"""
        with self.db.read() as conn:
            self.get_group(conn, group_id)
            rows = conn.execute(
                "SELECT * FROM bill_lines WHERE group_id=? ORDER BY business_date, room_id",
                (group_id,),
            ).fetchall()
            line_views = [self._line_view(conn, ln) for ln in rows]
            original_total = sum(lv["price_cents"] for lv in line_views)
            net_total = sum(lv["net_cents"] for lv in line_views)
            return {
                "group_id": group_id,
                "lines": line_views,
                "original_total_cents": original_total,
                "corrections_total_cents": net_total - original_total,
                "net_cents": net_total,
            }

    # ---------------- 已结账房费的更正 ----------------

    def correct_charge(self, business_date, room_id, expected_version,
                       new_price_cents, operation_id, reason=None):
        """凭原账营业日、房号与账单当前价格版本，登记一次价格更正。

        只对原账追加新旧差额；operation_id 幂等；过期版本被拒绝。
        """
        d = parse_business_date(business_date)
        d_str = d.isoformat()
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ApiError(400, "必须提供操作编号 operation_id")
        operation_id = operation_id.strip()
        if isinstance(new_price_cents, bool) or not isinstance(new_price_cents, int) \
                or new_price_cents < 0:
            raise ApiError(400, "新价格必须是非负整数分")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) \
                or expected_version < 1:
            raise ApiError(400, "expected_version 必须是正整数（账单显示的当前价格版本）")

        fingerprint = request_fingerprint({
            "business_date": d_str,
            "room_id": room_id,
            "expected_version": expected_version,
            "new_price_cents": new_price_cents,
            "reason": reason,
        })

        with self.db.tx() as conn:
            prior = conn.execute(
                "SELECT * FROM bill_corrections WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if prior is not None:
                if prior["request_fingerprint"] == fingerprint:
                    self.log(conn, "BILL_CORRECTION_REPLAY",
                             f"操作编号 {operation_id} 重发相同更正，返回原结果",
                             room_id=prior["room_id"])
                    return self._correction_result(conn, prior, replay=True)
                self.log(conn, "BILL_CORRECTION_REJECTED",
                         f"操作编号 {operation_id} 已用于不同内容的更正请求，拒绝",
                         room_id=room_id)
                raise ApiError(
                    409,
                    f"操作编号 {operation_id} 已用于另一笔不同的更正请求，不能改用不同内容",
                )

            bill = self._bill_row(conn, d_str)
            if bill is None:
                raise ApiError(409, f"营业日 {d_str} 尚未结账，没有可更正的房费")
            line = conn.execute(
                "SELECT * FROM bill_lines WHERE bill_id=? AND room_id=?",
                (bill["bill_id"], room_id),
            ).fetchone()
            if line is None:
                raise ApiError(
                    409, f"营业日 {d_str} 房间 {room_id} 没有已结账的房费，无需更正"
                )

            cors = self._line_corrections(conn, bill["bill_id"], room_id)
            current_version = max(
                [line["price_version"]] + [c["new_version"] for c in cors]
            )
            current_price = line["price_cents"] + sum(c["delta_cents"] for c in cors)
            if expected_version != current_version:
                if expected_version < current_version:
                    raise ApiError(
                        409,
                        {"business_date": d_str, "room_id": room_id,
                         "expected_version": expected_version,
                         "current_price_version": current_version,
                         "reason": "过期版本的更正不能覆盖较新的结果；请以账单当前价格版本重新登记"},
                    )
                raise ApiError(
                    409,
                    {"business_date": d_str, "room_id": room_id,
                     "expected_version": expected_version,
                     "current_price_version": current_version,
                     "reason": "账单不存在该价格版本，请以账单显示的当前价格版本登记"},
                )

            delta = new_price_cents - current_price
            new_version = current_version + 1
            now = self.now(conn)
            correction_id = new_id("CORR")
            net_after = current_price + delta
            bill_net_after = self._bill_net(conn, bill) + delta
            conn.execute(
                "INSERT INTO bill_corrections(correction_id, operation_id, bill_id, business_date, "
                "room_id, group_id, old_price_cents, new_price_cents, delta_cents, old_version, "
                "new_version, reason, request_fingerprint, net_after_cents, bill_net_after_cents, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (correction_id, operation_id, bill["bill_id"], d_str, room_id,
                 line["group_id"], current_price, new_price_cents, delta,
                 current_version, new_version, reason, fingerprint, net_after,
                 bill_net_after, now),
            )
            # 更正只追加到 bill_corrections，绝不改写原账（bill_lines）与既有更正，
            # 也不改已结账房间的房价登记；账单“当前价格版本”由原账 + 更正派生。
            self.log(
                conn, "BILL_CORRECTION_ADDED",
                f"营业日 {d_str} 房间 {room_id} 房费更正：{current_price} -> {new_price_cents} 分"
                f"（差额 {delta:+d}，版本 v{current_version}->v{new_version}，"
                f"原住客组 {line['group_id']} 不重新归属）",
                group_id=line["group_id"], room_id=room_id,
            )
            row = conn.execute(
                "SELECT * FROM bill_corrections WHERE correction_id=?", (correction_id,)
            ).fetchone()
            return self._correction_result(conn, row)

    def _correction_result(self, conn, row, replay=False):
        """更正结果。新登记返回当前账单净额；幂等重发返回原结果（含当时的净额）。"""
        if replay:
            bill_net = row["bill_net_after_cents"]
        else:
            bill = conn.execute(
                "SELECT * FROM bills WHERE bill_id=?", (row["bill_id"],)
            ).fetchone()
            bill_net = self._bill_net(conn, bill)
        return {
            "correction": self._correction_view(row),
            "line_net_cents": row["net_after_cents"],
            "bill_net_cents": bill_net,
            "replayed": replay,
        }

    def _bill_net(self, conn, bill):
        total = 0
        for line in conn.execute(
            "SELECT * FROM bill_lines WHERE bill_id=?", (bill["bill_id"],)
        ).fetchall():
            total += line["price_cents"] + sum(
                c["delta_cents"]
                for c in self._line_corrections(conn, bill["bill_id"], line["room_id"])
            )
        return total

    def list_corrections(self, business_date=None, group_id=None, room_id=None):
        with self.db.read() as conn:
            q, args = "SELECT * FROM bill_corrections WHERE 1=1", []
            if business_date is not None:
                args.append(parse_business_date(business_date).isoformat())
                q += " AND business_date=?"
            if group_id is not None:
                args.append(group_id)
                q += " AND group_id=?"
            if room_id is not None:
                args.append(room_id)
                q += " AND room_id=?"
            q += " ORDER BY id"
            return [self._correction_view(r) for r in conn.execute(q, args)]
