"""夜间房费日结（night audit）的基础工具：营业日、实际占房时段与占房快照。

营业日 D 的一晚以 **D 次日零点前一刻** 的实际占房为准。系统把“实际住处”的每次
变化记录成半开区间 ``[start_at, end_at)`` 的占房时段，因此：

- 离店时刻恰为 D+1 00:00 的住客组仍计入 D 这一晚（零点才离店，零点前一刻仍在店）；
- 到达时刻恰为 D+1 00:00 的住客组不计入 D 这一晚（零点才到店，零点前一刻尚未在店）。

只有真正改变实际住处的事件才写占房时段：直接入住、担保入住、固定房号到达成功、
已确认换房。DUE_IN 的到达计划、未兑现担保、未确认换房都不写占房时段。
日结完全依据历史占房时段出账，绝不按结算时的当前房态重新归属。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, time, timedelta

from .errors import ApiError

CURRENCY = "CNY"
BILL_STATUS_SETTLED = "SETTLED"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def fmt(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def parse_dt(value: str, field: str = "时间") -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{field}格式无效：{value!r}，请使用 ISO 本地时间，如 2026-11-27T15:00:00")


def parse_business_date(value) -> date:
    """营业日为本地日期 YYYY-MM-DD（不接受带时分秒的时间戳）。"""
    hint = "请使用 YYYY-MM-DD，如 2026-11-27"
    if not isinstance(value, str) or len(value) != 10:
        raise ApiError(400, f"营业日格式无效：{value!r}，{hint}")
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ApiError(400, f"营业日格式无效：{value!r}，{hint}")
    if d.isoformat() != value:
        raise ApiError(400, f"营业日格式无效：{value!r}，{hint}")
    return d


def business_cutoff(d: date) -> str:
    """营业日 D 的截止时刻：D 次日 00:00:00（零点本身不计入刚结束的一晚）。"""
    return fmt(datetime.combine(d + timedelta(days=1), time.min))


# ---------------- 实际占房时段 ----------------

def close_occupancy(conn, group_id: str, at: str):
    """结束该住客组当前开放的实际占房时段；结束时刻不早于时段起点。"""
    for row in conn.execute(
        "SELECT id, start_at FROM occupancy_periods WHERE group_id=? AND end_at IS NULL",
        (group_id,),
    ).fetchall():
        end = at if at >= row["start_at"] else row["start_at"]
        conn.execute("UPDATE occupancy_periods SET end_at=? WHERE id=?", (end, row["id"]))


def open_occupancy(conn, group_id: str, room_id: str, at: str, now: str):
    """开启一段实际占房：先结束该组仍开放的时段，保证同组最多一段开放占房。"""
    close_occupancy(conn, group_id, at)
    conn.execute(
        "INSERT INTO occupancy_periods(group_id, room_id, start_at, end_at, created_at) "
        "VALUES (?,?,?,NULL,?)",
        (group_id, room_id, at, now),
    )


def move_occupancy(conn, group_id: str, new_room_id: str, at: str, now: str):
    """已确认换房：同一时刻结束旧房时段、开启新房时段。"""
    open_occupancy(conn, group_id, new_room_id, at, now)


def occupancy_before(conn, at: str):
    """取时刻 ``at`` **前一刻** 的实际占房快照：room_id -> group_id。

    半开区间语义下 “at 前一刻在店” 等价于：``start_at < at`` 且
    ``end_at IS NULL or at <= end_at``。于是恰在 at 离店（end==at）仍算在店，
    恰在 at 到店（start==at）不算在店。
    """
    rows = conn.execute(
        "SELECT id, room_id, group_id FROM occupancy_periods "
        "WHERE start_at < ? AND (end_at IS NULL OR ? <= end_at) "
        "ORDER BY id",
        (at, at),
    ).fetchall()
    snap = {}
    for r in rows:
        snap[r["room_id"]] = r["group_id"]  # 正常不重叠；防御性后写覆盖
    return snap


def repair_open_occupancy(conn, now: str):
    """旧库升级：为当前在店组从启用时刻起接续开放占房时段（不补造更早记录）。"""
    for g in conn.execute(
        "SELECT group_id, current_room_id FROM groups "
        "WHERE status='IN_HOUSE' AND current_room_id IS NOT NULL ORDER BY group_id"
    ).fetchall():
        has_open = conn.execute(
            "SELECT 1 FROM occupancy_periods WHERE group_id=? AND end_at IS NULL",
            (g["group_id"],),
        ).fetchone()
        if not has_open:
            open_occupancy(conn, g["group_id"], g["current_room_id"], now, now)


def request_fingerprint(payload) -> str:
    """请求内容的稳定指纹，用于操作编号的幂等重放判定。"""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
