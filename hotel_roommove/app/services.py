"""业务逻辑：前台换房、编排、交接确认、房务、模拟时间推进。

关键规则落点：
- 目标房不能仍有住客（批次内住客除外），且在“换入至计划离店”期间不能有
  已确定的到达安排；周转房同样要求，且必须是指定且已清洁的空房。
- 编排可假设腾出的房间届时清洁完成，但不可假设封锁解除（封锁房一律不可
  作为计划目标/周转房）。
- 实际交接（确认）必须等到清洁回执：确认时目标房 clean 必须为真。
- 确认时重查房务、入住单以及下一步是否仍合规；已确认步骤不随整批取消抹掉。
- 所有时间戳取自本地模拟时钟。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

from .errors import ApiError
from .planner import PlanError, plan_steps

ACTIVE_BATCH = ("PLANNED", "IN_PROGRESS")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def parse_dt(value: str, field: str = "时间") -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{field}格式无效：{value!r}，请使用 ISO 本地时间，如 2026-11-27T15:00:00")


def fmt(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class HotelService:
    def __init__(self, db):
        self.db = db

    # ---------------- 基础工具 ----------------

    def now(self, conn) -> str:
        return conn.execute("SELECT now FROM clock WHERE id=1").fetchone()["now"]

    def log(self, conn, type_, detail, batch_id=None, group_id=None, room_id=None):
        conn.execute(
            "INSERT INTO events(at, type, batch_id, group_id, room_id, detail) VALUES (?,?,?,?,?,?)",
            (self.now(conn), type_, batch_id, group_id, room_id, detail),
        )

    def hk_log(self, conn, room_id, type_, note=None):
        conn.execute(
            "INSERT INTO housekeeping_events(room_id, event_type, at, note) VALUES (?,?,?,?)",
            (room_id, type_, self.now(conn), note),
        )

    def get_room(self, conn, room_id):
        r = conn.execute("SELECT * FROM rooms WHERE room_id=?", (room_id,)).fetchone()
        if not r:
            raise ApiError(404, f"房间 {room_id} 不存在")
        return r

    def get_group(self, conn, group_id):
        g = conn.execute("SELECT * FROM groups WHERE group_id=?", (group_id,)).fetchone()
        if not g:
            raise ApiError(404, f"住客组 {group_id} 不存在")
        return g

    def get_batch(self, conn, batch_id):
        b = conn.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        if not b:
            raise ApiError(404, f"批次 {batch_id} 不存在")
        return b

    def get_step(self, conn, batch_id, step_id):
        s = conn.execute("SELECT * FROM steps WHERE step_id=?", (step_id,)).fetchone()
        if not s or s["batch_id"] != batch_id:
            raise ApiError(404, f"步骤 {step_id} 不属于批次 {batch_id}")
        return s

    def occupancy(self, conn):
        """room_id -> group_id 的当前账面占用。"""
        return {
            r["current_room_id"]: r["group_id"]
            for r in conn.execute(
                "SELECT group_id, current_room_id FROM groups "
                "WHERE status='IN_HOUSE' AND current_room_id IS NOT NULL"
            )
        }

    def arrival_conflict(self, conn, room_id, planned_departure):
        """房间内是否存在早于 planned_departure 的确定到达安排（含逾期未处理的）。"""
        return conn.execute(
            "SELECT group_id, arrival_time FROM groups "
            "WHERE status='DUE_IN' AND assigned_room_id=? AND arrival_time < ? "
            "ORDER BY arrival_time LIMIT 1",
            (room_id, planned_departure),
        ).fetchone()

    def reserved_rooms(self, conn, exclude_batch_id=None):
        """未完结批次已预留的房间（最终目标房 + 周转房）-> batch_id。"""
        res = {}
        for row in conn.execute(
            "SELECT ba.final_target_room_id AS room, ba.batch_id FROM batch_assignments ba "
            "JOIN batches b ON b.batch_id=ba.batch_id WHERE b.status IN ('PLANNED','IN_PROGRESS')"
        ):
            res[row["room"]] = row["batch_id"]
        for row in conn.execute(
            "SELECT bb.room_id AS room, bb.batch_id FROM batch_buffers bb "
            "JOIN batches b ON b.batch_id=bb.batch_id WHERE b.status IN ('PLANNED','IN_PROGRESS')"
        ):
            res[row["room"]] = row["batch_id"]
        if exclude_batch_id:
            res = {k: v for k, v in res.items() if v != exclude_batch_id}
        return res

    def groups_in_active_batches(self, conn, exclude_batch_id=None):
        out = {}
        for r in conn.execute(
            "SELECT ba.group_id, ba.batch_id FROM batch_assignments ba "
            "JOIN batches b ON b.batch_id=ba.batch_id WHERE b.status IN ('PLANNED','IN_PROGRESS')"
        ):
            if r["batch_id"] != exclude_batch_id:
                out[r["group_id"]] = r["batch_id"]
        return out

    @staticmethod
    def in_place(g, target):
        """住客组是否已到位（在店且在实际目标房，或已从目标房离店）。"""
        if g["status"] == "IN_HOUSE":
            return g["current_room_id"] == target
        if g["status"] == "DEPARTED":
            return g["last_room_id"] == target
        return False

    # ---------------- 房间 ----------------

    def create_room(self, room_id, clean=True):
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM rooms WHERE room_id=?", (room_id,)).fetchone():
                raise ApiError(409, f"房间 {room_id} 已存在")
            conn.execute("INSERT INTO rooms(room_id, clean) VALUES (?,?)", (room_id, 1 if clean else 0))
            self.log(conn, "ROOM_CREATED", f"房间 {room_id} 建档", room_id=room_id)
            return self.room_view(conn, self.get_room(conn, room_id))

    def room_view(self, conn, r):
        occ = self.occupancy(conn)
        arrival = conn.execute(
            "SELECT group_id, arrival_time FROM groups WHERE status='DUE_IN' AND assigned_room_id=? "
            "ORDER BY arrival_time LIMIT 1",
            (r["room_id"],),
        ).fetchone()
        return {
            "room_id": r["room_id"],
            "clean": bool(r["clean"]),
            "blocked": bool(r["blocked"]),
            "block_reason": r["block_reason"],
            "blocked_at": r["blocked_at"],
            "occupant_group_id": occ.get(r["room_id"]),
            "next_arrival": dict(arrival) if arrival else None,
            "reserved_by_batch_id": self.reserved_rooms(conn).get(r["room_id"]),
        }

    def list_rooms(self):
        with self.db.read() as conn:
            return [self.room_view(conn, r) for r in conn.execute("SELECT * FROM rooms ORDER BY room_id")]

    def get_room_view(self, room_id):
        with self.db.read() as conn:
            return self.room_view(conn, self.get_room(conn, room_id))

    # ---------------- 住客组（入住单） ----------------

    def create_group(self, p):
        with self.db.tx() as conn:
            gid = p.group_id or new_id("G")
            if conn.execute("SELECT 1 FROM groups WHERE group_id=?", (gid,)).fetchone():
                raise ApiError(409, f"住客组 {gid} 已存在")
            dep = fmt(parse_dt(p.planned_departure, "计划离店时间"))
            now = self.now(conn)
            occ = self.occupancy(conn)

            if p.mode == "in_house":
                if not p.current_room_id:
                    raise ApiError(400, "在店住客必须指定当前房间 current_room_id")
                room = self.get_room(conn, p.current_room_id)
                if p.current_room_id in occ:
                    raise ApiError(409, f"房间 {p.current_room_id} 已有住客 {occ[p.current_room_id]}")
                if room["blocked"]:
                    raise ApiError(409, f"房间 {p.current_room_id} 处于房务封锁")
                if not room["clean"]:
                    raise ApiError(409, f"房间 {p.current_room_id} 未清洁，不能入住")
                reserved = self.reserved_rooms(conn)
                if p.current_room_id in reserved:
                    raise ApiError(409, f"房间 {p.current_room_id} 已被未完结批次 {reserved[p.current_room_id]} 预留")
                status, cur, assigned, arr = "IN_HOUSE", p.current_room_id, None, None
            else:
                if not p.assigned_room_id or not p.arrival_time:
                    raise ApiError(400, "未来住客必须指定 assigned_room_id 与 arrival_time")
                self.get_room(conn, p.assigned_room_id)
                arr = fmt(parse_dt(p.arrival_time, "到达时间"))
                if arr >= dep:
                    raise ApiError(400, "到达时间必须早于计划离店时间")
                occupant = occ.get(p.assigned_room_id)
                if occupant:
                    og = self.get_group(conn, occupant)
                    if og["planned_departure"] > arr:
                        raise ApiError(
                            409,
                            f"房间 {p.assigned_room_id} 现住客 {occupant} 计划 {og['planned_departure']} 离店，"
                            f"晚于到达时间 {arr}",
                        )
                for r in conn.execute(
                    "SELECT group_id, arrival_time, planned_departure FROM groups "
                    "WHERE status='DUE_IN' AND assigned_room_id=?",
                    (p.assigned_room_id,),
                ):
                    if r["arrival_time"] < dep and arr < r["planned_departure"]:
                        raise ApiError(
                            409,
                            f"房间 {p.assigned_room_id} 在 {r['arrival_time']}~{r['planned_departure']} "
                            f"已有确定到达计划 {r['group_id']}",
                        )
                # 与未完结批次的最终目标房 / 周转房冲突检查
                for r in conn.execute(
                    "SELECT ba.batch_id, g.planned_departure FROM batch_assignments ba "
                    "JOIN batches b ON b.batch_id=ba.batch_id "
                    "JOIN groups g ON g.group_id=ba.group_id "
                    "WHERE b.status IN ('PLANNED','IN_PROGRESS') AND ba.final_target_room_id=?",
                    (p.assigned_room_id,),
                ):
                    if arr < r["planned_departure"]:
                        raise ApiError(
                            409,
                            f"房间 {p.assigned_room_id} 已被批次 {r['batch_id']} 定为换入目标，"
                            f"该组计划 {r['planned_departure']} 离店",
                        )
                for r in conn.execute(
                    "SELECT bb.batch_id, MAX(g.planned_departure) AS maxdep FROM batch_buffers bb "
                    "JOIN batches b ON b.batch_id=bb.batch_id "
                    "JOIN batch_assignments ba ON ba.batch_id=b.batch_id "
                    "JOIN groups g ON g.group_id=ba.group_id "
                    "WHERE b.status IN ('PLANNED','IN_PROGRESS') AND bb.room_id=? GROUP BY bb.batch_id",
                    (p.assigned_room_id,),
                ):
                    if arr < r["maxdep"]:
                        raise ApiError(409, f"房间 {p.assigned_room_id} 已被批次 {r['batch_id']} 指定为周转房")
                status, cur, assigned = "DUE_IN", None, p.assigned_room_id

            conn.execute(
                "INSERT INTO groups(group_id, primary_guest, companions, status, current_room_id, "
                "assigned_room_id, arrival_time, planned_departure, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    gid,
                    p.primary_guest,
                    json.dumps(p.companions or [], ensure_ascii=False),
                    status,
                    cur,
                    assigned,
                    arr,
                    dep,
                    now,
                ),
            )
            self.log(conn, "GROUP_CREATED", f"住客组 {gid}（{p.primary_guest} 一行）建档：{status}",
                     group_id=gid, room_id=cur or assigned)
            return self.group_view(conn, self.get_group(conn, gid))

    def group_view(self, conn, g):
        companions = json.loads(g["companions"])
        return {
            "group_id": g["group_id"],
            "primary_guest": g["primary_guest"],
            "companions": companions,
            "guests": [g["primary_guest"]] + companions,
            "status": g["status"],
            "current_room_id": g["current_room_id"],
            "last_room_id": g["last_room_id"],
            "assigned_room_id": g["assigned_room_id"],
            "arrival_time": g["arrival_time"],
            "planned_departure": g["planned_departure"],
            "departed_at": g["departed_at"],
        }

    def list_groups(self):
        with self.db.read() as conn:
            return [self.group_view(conn, g) for g in conn.execute("SELECT * FROM groups ORDER BY group_id")]

    def get_group_view(self, group_id):
        with self.db.read() as conn:
            return self.group_view(conn, self.get_group(conn, group_id))

    def guest_view(self, group_id):
        """住客视角：只反映已确认交接后的实际房间；待执行换房不显示为已搬。"""
        with self.db.read() as conn:
            g = self.get_group(conn, group_id)
            pending = conn.execute(
                "SELECT ba.batch_id, ba.final_target_room_id, b.status FROM batch_assignments ba "
                "JOIN batches b ON b.batch_id=ba.batch_id "
                "WHERE ba.group_id=? AND b.status IN ('PLANNED','IN_PROGRESS')",
                (group_id,),
            ).fetchone()
            move_notice = None
            if pending:
                move_notice = {
                    "batch_id": pending["batch_id"],
                    "batch_status": pending["status"],
                    "scheduled_target_room_id": pending["final_target_room_id"],
                    "effective": False,
                    "note": "换房安排尚未生效，当前房间以实际房位为准",
                }
            return {
                "group_id": g["group_id"],
                "guests": [g["primary_guest"]] + json.loads(g["companions"]),
                "status": g["status"],
                "current_room_id": g["current_room_id"],
                "current_room_effective": True,
                "planned_departure": g["planned_departure"],
                "pending_move": move_notice,
            }

    # ---------------- 房务 ----------------

    def hk_clean(self, room_id):
        with self.db.tx() as conn:
            room = self.get_room(conn, room_id)
            occ = self.occupancy(conn)
            if room_id in occ:
                raise ApiError(409, f"房间 {room_id} 有住客 {occ[room_id]} 在住，离店清洁回执只适用于空房")
            if room["clean"]:
                return {"room_id": room_id, "clean": True, "note": "房间本已清洁"}
            conn.execute("UPDATE rooms SET clean=1 WHERE room_id=?", (room_id,))
            self.hk_log(conn, room_id, "CLEANED", "房务提交清洁完成回执")
            self.log(conn, "ROOM_CLEANED", f"房间 {room_id} 清洁完成，可交付下一组", room_id=room_id)
            return {"room_id": room_id, "clean": True, "note": "清洁完成回执已登记"}

    def hk_block(self, room_id, reason=None):
        with self.db.tx() as conn:
            room = self.get_room(conn, room_id)
            if room["blocked"]:
                raise ApiError(409, f"房间 {room_id} 已处于封锁状态")
            now = self.now(conn)
            conn.execute(
                "UPDATE rooms SET blocked=1, block_reason=?, blocked_at=? WHERE room_id=?",
                (reason, now, room_id),
            )
            self.hk_log(conn, room_id, "BLOCKED", reason)
            occ = self.occupancy(conn)
            occupant = occ.get(room_id)  # 住客仍在账面，封锁不移走
            # 受影响的未完结批次步骤（目标房为该房、尚未确认）
            affected = [
                {"batch_id": r["batch_id"], "step_id": r["step_id"], "seq": r["seq"]}
                for r in conn.execute(
                    "SELECT s.batch_id, s.step_id, s.seq FROM steps s "
                    "JOIN batches b ON b.batch_id=s.batch_id "
                    "WHERE s.to_room_id=? AND s.status IN ('PENDING','INITIATED') "
                    "AND b.status IN ('PLANNED','IN_PROGRESS')",
                    (room_id,),
                )
            ]
            self.log(conn, "ROOM_BLOCKED",
                     f"房间 {room_id} 被房务临时封锁：{reason or '未说明'}；"
                     f"在房住客 {occupant or '无'} 保持账面不动，新交接被阻止",
                     room_id=room_id, group_id=occupant)
            return {
                "room_id": room_id,
                "blocked": True,
                "block_reason": reason,
                "blocked_at": now,
                "occupant_group_id": occupant,
                "affected_steps": affected,
            }

    def hk_unblock(self, room_id):
        with self.db.tx() as conn:
            room = self.get_room(conn, room_id)
            if not room["blocked"]:
                raise ApiError(409, f"房间 {room_id} 并未处于封锁状态")
            conn.execute(
                "UPDATE rooms SET blocked=0, block_reason=NULL, blocked_at=NULL WHERE room_id=?",
                (room_id,),
            )
            self.hk_log(conn, room_id, "UNBLOCKED", "房务解除临时封锁")
            self.log(conn, "ROOM_UNBLOCKED", f"房间 {room_id} 封锁解除", room_id=room_id)
            return {"room_id": room_id, "blocked": False}

    def hk_events(self, room_id=None):
        with self.db.read() as conn:
            if room_id:
                rows = conn.execute(
                    "SELECT * FROM housekeeping_events WHERE room_id=? ORDER BY id", (room_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM housekeeping_events ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    # ---------------- 编排校验 ----------------

    def build_plan(self, conn, pairs, buffer_ids, exclude_batch_id=None):
        """校验一批“组->最终目标房”安排并给出步骤序列。校验失败抛 ApiError(422)。"""
        errors = []
        if not pairs:
            raise ApiError(422, ["换房批次至少需要一组住客安排"])

        seen_g, seen_t = set(), set()
        grows = {}
        for gid, tgt in pairs:
            if gid in seen_g:
                errors.append(f"住客组 {gid} 在批次中被重复指定")
            seen_g.add(gid)
            g = conn.execute("SELECT * FROM groups WHERE group_id=?", (gid,)).fetchone()
            if not g:
                errors.append(f"住客组 {gid} 不存在")
                continue
            grows[gid] = g
            if g["status"] != "IN_HOUSE":
                errors.append(f"住客组 {gid}（{g['primary_guest']}）当前不在店（{g['status']}），无法编排换房")
            if tgt in seen_t:
                errors.append(f"目标房 {tgt} 被重复指定")
            seen_t.add(tgt)
        if errors:
            raise ApiError(422, errors)

        occ = self.occupancy(conn)
        reserved = self.reserved_rooms(conn, exclude_batch_id)
        in_other = self.groups_in_active_batches(conn, exclude_batch_id)
        cur_rooms = {g["current_room_id"] for g in grows.values()}

        for gid, tgt in pairs:
            g = grows[gid]
            if gid in in_other:
                errors.append(f"住客组 {gid} 已属于未完结批次 {in_other[gid]}")
            room = conn.execute("SELECT * FROM rooms WHERE room_id=?", (tgt,)).fetchone()
            if not room:
                errors.append(f"目标房 {tgt} 不存在")
                continue
            if room["blocked"]:
                errors.append(
                    f"目标房 {tgt} 被房务封锁（{room['block_reason'] or '未说明'}）：编排不可假设封锁解除"
                )
            occupant = occ.get(tgt)
            if occupant and occupant not in seen_g:
                errors.append(f"目标房 {tgt} 仍有住客 {occupant}，不能作为目标房")
            if tgt in reserved:
                errors.append(f"目标房 {tgt} 已被未完结批次 {reserved[tgt]} 预留")
            c = self.arrival_conflict(conn, tgt, g["planned_departure"])
            if c:
                errors.append(
                    f"目标房 {tgt} 在换入至计划离店（{g['planned_departure']}）期间已有确定到达安排："
                    f"{c['group_id']} 于 {c['arrival_time']} 到达"
                )

        bufs = list(dict.fromkeys(buffer_ids or []))
        max_dep = max(g["planned_departure"] for g in grows.values())
        for b in bufs:
            room = conn.execute("SELECT * FROM rooms WHERE room_id=?", (b,)).fetchone()
            if not room:
                errors.append(f"周转房 {b} 不存在")
                continue
            if room["blocked"]:
                errors.append(f"周转房 {b} 被房务封锁：不可假设封锁解除")
            if not room["clean"]:
                errors.append(f"周转房 {b} 未清洁：周转房须为指定且已清洁的房间")
            if occ.get(b):
                errors.append(f"周转房 {b} 仍有住客 {occ[b]}")
            if b in seen_t:
                errors.append(f"周转房 {b} 同时被指定为最终目标房")
            if b in cur_rooms:
                errors.append(f"周转房 {b} 是批次内住客的当前房间")
            if b in reserved:
                errors.append(f"周转房 {b} 已被未完结批次 {reserved[b]} 预留")
            c = self.arrival_conflict(conn, b, max_dep)
            if c:
                errors.append(
                    f"周转房 {b} 在换入至计划离店（{max_dep}）期间已有确定到达安排："
                    f"{c['group_id']} 于 {c['arrival_time']} 到达"
                )
        if errors:
            raise ApiError(422, errors)

        positions = {gid: grows[gid]["current_room_id"] for gid in seen_g}
        targets = {gid: tgt for gid, tgt in pairs}
        try:
            return plan_steps(positions, targets, bufs)
        except PlanError as e:
            raise ApiError(422, [str(e)])

    # ---------------- 批次 ----------------

    def create_batch(self, p):
        with self.db.tx() as conn:
            now = self.now(conn)
            batch_id = new_id("B")
            pairs = [(a.group_id, a.target_room_id) for a in p.assignments]
            buffers = list(dict.fromkeys(p.buffer_room_ids or []))
            try:
                planned = self.build_plan(conn, pairs, buffers)
            except ApiError as e:
                # 批次失败也要落账，便于查询
                reason = "；".join(e.detail) if isinstance(e.detail, list) else str(e.detail)
                conn.execute(
                    "INSERT INTO batches(batch_id, status, note, failure_reason, plan_version, created_at, updated_at) "
                    "VALUES (?,?,?,?,1,?,?)",
                    (batch_id, "FAILED", p.note, reason, now, now),
                )
                for gid, tgt in pairs:
                    conn.execute(
                        "INSERT OR IGNORE INTO batch_assignments VALUES (?,?,?)", (batch_id, gid, tgt)
                    )
                for b in buffers:
                    conn.execute("INSERT OR IGNORE INTO batch_buffers VALUES (?,?)", (batch_id, b))
                self.log(conn, "BATCH_FAILED", reason, batch_id=batch_id)
                raise ApiError(422, {"batch_id": batch_id, "errors": e.detail})

            status = "PLANNED" if planned else "COMPLETED"
            conn.execute(
                "INSERT INTO batches(batch_id, status, note, failure_reason, plan_version, created_at, updated_at) "
                "VALUES (?,?,?,NULL,1,?,?)",
                (batch_id, status, p.note, now, now),
            )
            for gid, tgt in pairs:
                conn.execute("INSERT INTO batch_assignments VALUES (?,?,?)", (batch_id, gid, tgt))
            for b in buffers:
                conn.execute("INSERT INTO batch_buffers VALUES (?,?)", (batch_id, b))
            for i, (g, f, t) in enumerate(planned, start=1):
                conn.execute(
                    "INSERT INTO steps(step_id, batch_id, version, seq, group_id, from_room_id, to_room_id, status) "
                    "VALUES (?,?,1,?,?,?,?,'PENDING')",
                    (new_id("S"), batch_id, i, g, f, t),
                )
            self.log(
                conn, "BATCH_CREATED",
                f"批次 {batch_id} 建档：{len(pairs)} 组住客，{len(planned)} 步编排，周转房 {buffers or '无'}",
                batch_id=batch_id,
            )
            return self.batch_status(conn, batch_id)

    def list_batches(self):
        with self.db.read() as conn:
            out = []
            for b in conn.execute("SELECT * FROM batches ORDER BY created_at, batch_id"):
                n_confirmed = conn.execute(
                    "SELECT COUNT(*) AS n FROM steps WHERE batch_id=? AND status='CONFIRMED'",
                    (b["batch_id"],),
                ).fetchone()["n"]
                out.append({
                    "batch_id": b["batch_id"],
                    "status": b["status"],
                    "note": b["note"],
                    "failure_reason": b["failure_reason"],
                    "plan_version": b["plan_version"],
                    "created_at": b["created_at"],
                    "confirmed_steps": n_confirmed,
                })
            return out

    def stuck_points(self, conn, batch):
        """当前卡点：返回 (卡点列表, 队首步骤id, 队首是否可发起)。"""
        if batch["status"] == "FAILED":
            return [f"批次失败：{batch['failure_reason']}"], None, False
        if batch["status"] == "CANCELLED":
            return ["批次已取消；已确认步骤仍然有效，未到位住客需重新提交批次"], None, False
        if batch["status"] == "COMPLETED":
            return [], None, False
        head = conn.execute(
            "SELECT * FROM steps WHERE batch_id=? AND version=? AND status IN ('PENDING','INITIATED') "
            "ORDER BY seq LIMIT 1",
            (batch["batch_id"], batch["plan_version"]),
        ).fetchone()
        if not head:
            return [], None, False
        pts = []
        g = self.get_group(conn, head["group_id"])
        tag = f"步骤{head['seq']}（{head['group_id']}：{head['from_room_id']}→{head['to_room_id']}）"
        if g["status"] != "IN_HOUSE":
            pts.append(f"{tag}：住客组已离店（{g['departed_at']}），需重新编排或取消批次")
        elif g["current_room_id"] != head["from_room_id"]:
            pts.append(f"{tag}：住客组实际位于 {g['current_room_id']}，与计划起点不符，需重新编排")
        room = self.get_room(conn, head["to_room_id"])
        if room["blocked"]:
            pts.append(
                f"{tag}：目标房被房务封锁（{room['block_reason'] or '未说明'}），"
                f"不可假设解除，可等待房务或重新编排"
            )
        if not room["clean"]:
            pts.append(f"{tag}：目标房尚未清洁，实际交接须等待房务清洁回执")
        c = self.arrival_conflict(conn, head["to_room_id"], g["planned_departure"])
        if c:
            pts.append(f"{tag}：目标房在换入至计划离店期间已有确定到达 {c['group_id']}（{c['arrival_time']}）")
        ready = not pts and head["status"] == "PENDING"
        return pts, head["step_id"], ready

    def batch_status(self, conn, batch_id):
        batch = self.get_batch(conn, batch_id)
        assigns = []
        for a in conn.execute(
            "SELECT * FROM batch_assignments WHERE batch_id=? ORDER BY group_id", (batch_id,)
        ):
            g = self.get_group(conn, a["group_id"])
            nxt = conn.execute(
                "SELECT step_id, seq, status, from_room_id, to_room_id FROM steps "
                "WHERE batch_id=? AND version=? AND group_id=? AND status IN ('PENDING','INITIATED') "
                "ORDER BY seq LIMIT 1",
                (batch_id, batch["plan_version"], a["group_id"]),
            ).fetchone()
            assigns.append({
                "group_id": a["group_id"],
                "guests": [g["primary_guest"]] + json.loads(g["companions"]),
                "group_status": g["status"],
                "actual_room_id": g["current_room_id"],
                "last_room_id": g["last_room_id"],
                "final_target_room_id": a["final_target_room_id"],
                "in_place": self.in_place(g, a["final_target_room_id"]),
                "next_step": dict(nxt) if nxt else None,
            })
        steps = [
            dict(s)
            for s in conn.execute(
                "SELECT * FROM steps WHERE batch_id=? ORDER BY version, seq", (batch_id,)
            )
        ]
        buffers = [
            r["room_id"]
            for r in conn.execute("SELECT room_id FROM batch_buffers WHERE batch_id=?", (batch_id,))
        ]
        stuck, head_id, ready = self.stuck_points(conn, batch)
        return {
            "batch_id": batch["batch_id"],
            "status": batch["status"],
            "note": batch["note"],
            "failure_reason": batch["failure_reason"],
            "plan_version": batch["plan_version"],
            "created_at": batch["created_at"],
            "updated_at": batch["updated_at"],
            "assignments": assigns,
            "buffer_room_ids": buffers,
            "steps": steps,
            "head_step_id": head_id,
            "head_step_ready": ready,
            "stuck_points": stuck,
        }

    def get_batch_status(self, batch_id):
        with self.db.read() as conn:
            return self.batch_status(conn, batch_id)

    # ---------------- 交接：发起 / 确认 ----------------

    def _check_head(self, conn, batch, step):
        earlier = conn.execute(
            "SELECT step_id, seq FROM steps WHERE batch_id=? AND version=? AND seq<? AND status!='CONFIRMED' "
            "ORDER BY seq LIMIT 1",
            (batch["batch_id"], batch["plan_version"], step["seq"]),
        ).fetchone()
        if earlier:
            raise ApiError(409, f"前序步骤{earlier['seq']}（{earlier['step_id']}）尚未确认，须按编排顺序逐步腾空")

    def initiate_step(self, batch_id, step_id):
        with self.db.tx() as conn:
            batch = self.get_batch(conn, batch_id)
            step = self.get_step(conn, batch_id, step_id)
            if batch["status"] not in ACTIVE_BATCH:
                raise ApiError(409, f"批次状态为 {batch['status']}，不能发起交接")
            if step["version"] != batch["plan_version"]:
                raise ApiError(409, "该步骤属于旧版编排，已被取代")
            if step["status"] == "INITIATED":
                self.log(conn, "INITIATE_RACE", f"步骤{step['seq']} 交接已发起，重复发起被拒绝",
                         batch_id, step["group_id"], step["to_room_id"])
                raise ApiError(409, f"步骤{step['seq']} 交接已发起（发起竞争），请勿重复操作")
            if step["status"] != "PENDING":
                raise ApiError(409, f"步骤当前状态为 {step['status']}，不能发起交接")
            self._check_head(conn, batch, step)

            errs = []
            g = self.get_group(conn, step["group_id"])
            if g["status"] != "IN_HOUSE":
                errs.append(f"住客组 {g['group_id']} 已离店，入住单不再有效")
            elif g["current_room_id"] != step["from_room_id"]:
                errs.append(
                    f"住客组 {g['group_id']} 实际位于 {g['current_room_id']}，"
                    f"与计划起点 {step['from_room_id']} 不符"
                )
            room = self.get_room(conn, step["to_room_id"])
            if room["blocked"]:
                errs.append(f"目标房 {room['room_id']} 被房务封锁（{room['block_reason'] or '未说明'}），阻止新交接")
            if errs:
                conn.execute("UPDATE steps SET last_failure=? WHERE step_id=?", ("；".join(errs), step_id))
                self.log(conn, "INITIATE_FAILED", "；".join(errs), batch_id, step["group_id"], step["to_room_id"])
                raise ApiError(409, errs)

            now = self.now(conn)
            conn.execute(
                "UPDATE steps SET status='INITIATED', initiated_at=?, last_failure=NULL WHERE step_id=?",
                (now, step_id),
            )
            if batch["status"] == "PLANNED":
                conn.execute("UPDATE batches SET status='IN_PROGRESS', updated_at=? WHERE batch_id=?",
                             (now, batch_id))
            self.log(conn, "STEP_INITIATED",
                     f"步骤{step['seq']}：{step['group_id']} {step['from_room_id']}→{step['to_room_id']} 交接已发起",
                     batch_id, step["group_id"], step["to_room_id"])
            return self.batch_status(conn, batch_id)

    def confirm_step(self, batch_id, step_id):
        with self.db.tx() as conn:
            batch = self.get_batch(conn, batch_id)
            step = self.get_step(conn, batch_id, step_id)
            if step["status"] == "CONFIRMED":
                self.log(conn, "CONFIRM_RACE", f"步骤{step['seq']} 已被确认，重复确认被拒绝",
                         batch_id, step["group_id"], step["to_room_id"])
                raise ApiError(409, f"步骤{step['seq']} 已被确认（确认竞争），本次确认无效")
            if batch["status"] not in ACTIVE_BATCH:
                raise ApiError(409, f"批次状态为 {batch['status']}，不能确认交接")
            if step["version"] != batch["plan_version"]:
                raise ApiError(409, "该步骤属于旧版编排，已被取代")
            if step["status"] != "INITIATED":
                raise ApiError(409, f"步骤当前状态为 {step['status']}，须先发起交接")
            self._check_head(conn, batch, step)

            now = self.now(conn)
            failures = []
            # 1) 重查入住单
            g = self.get_group(conn, step["group_id"])
            if g["status"] != "IN_HOUSE":
                failures.append(f"住客组 {g['group_id']} 已离店（{g['departed_at']}），入住单不再有效")
            elif g["current_room_id"] != step["from_room_id"]:
                failures.append(
                    f"住客组 {g['group_id']} 实际位于 {g['current_room_id']}，"
                    f"与计划起点 {step['from_room_id']} 不符"
                )
            # 2) 重查房务（清洁回执 + 封锁 + 到达安排）
            room = self.get_room(conn, step["to_room_id"])
            if room["blocked"]:
                failures.append(f"目标房 {room['room_id']} 已被房务封锁（{room['block_reason'] or '未说明'}），阻止新交接")
            if not room["clean"]:
                failures.append(f"目标房 {room['room_id']} 尚未清洁，实际交接必须等待清洁回执")
            c = self.arrival_conflict(conn, step["to_room_id"], g["planned_departure"])
            if c:
                failures.append(
                    f"目标房 {room['room_id']} 在换入至计划离店期间已有确定到达：{c['group_id']}（{c['arrival_time']}）"
                )
            # 3) 重查下一步是否仍合规
            nxt = conn.execute(
                "SELECT * FROM steps WHERE batch_id=? AND version=? AND seq>? AND status IN ('PENDING','INITIATED') "
                "ORDER BY seq LIMIT 1",
                (batch_id, batch["plan_version"], step["seq"]),
            ).fetchone()
            if nxt:
                gn = self.get_group(conn, nxt["group_id"])
                tag = f"下一步骤{nxt['seq']}（{nxt['group_id']}：{nxt['from_room_id']}→{nxt['to_room_id']}）"
                if gn["status"] != "IN_HOUSE":
                    failures.append(f"{tag}不再合规：住客组已离店")
                else:
                    expected = (
                        step["to_room_id"] if nxt["group_id"] == step["group_id"] else gn["current_room_id"]
                    )
                    if expected != nxt["from_room_id"]:
                        failures.append(
                            f"{tag}不再合规：住客组届时位于 {expected}，与计划起点 {nxt['from_room_id']} 不符"
                        )
                    rn = self.get_room(conn, nxt["to_room_id"])
                    if rn["blocked"]:
                        failures.append(
                            f"{tag}不再合规：目标房 {rn['room_id']} 被封锁（{rn['block_reason'] or '未说明'}），"
                            f"不可假设解除"
                        )
                    c2 = self.arrival_conflict(conn, nxt["to_room_id"], gn["planned_departure"])
                    if c2:
                        failures.append(
                            f"{tag}不再合规：目标房 {rn['room_id']} 已有确定到达 {c2['group_id']}（{c2['arrival_time']}）"
                        )
            if failures:
                # 交接未发生：步骤退回待执行，卡点落账可查询
                conn.execute(
                    "UPDATE steps SET status='PENDING', initiated_at=NULL, last_failure=? WHERE step_id=?",
                    ("；".join(failures), step_id),
                )
                self.log(conn, "CONFIRM_FAILED", "；".join(failures),
                         batch_id, step["group_id"], step["to_room_id"])
                raise ApiError(409, failures)

            # 应用交接：账面房间变更，腾出房间转未清洁
            conn.execute(
                "UPDATE steps SET status='CONFIRMED', confirmed_at=?, last_failure=NULL WHERE step_id=?",
                (now, step_id),
            )
            conn.execute("UPDATE groups SET current_room_id=? WHERE group_id=?",
                         (step["to_room_id"], step["group_id"]))
            conn.execute("UPDATE rooms SET clean=0 WHERE room_id=?", (step["from_room_id"],))
            self.hk_log(conn, step["from_room_id"], "VACATED",
                        f"住客组 {step['group_id']} 换出，房间转未清洁")
            self.log(conn, "STEP_CONFIRMED",
                     f"步骤{step['seq']}：{step['group_id']} {step['from_room_id']}→{step['to_room_id']} 交接确认",
                     batch_id, step["group_id"], step["to_room_id"])
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM steps WHERE batch_id=? AND version=? AND status!='CONFIRMED'",
                (batch_id, batch["plan_version"]),
            ).fetchone()["n"]
            new_status = "COMPLETED" if remaining == 0 else "IN_PROGRESS"
            conn.execute("UPDATE batches SET status=?, updated_at=? WHERE batch_id=?",
                         (new_status, now, batch_id))
            if new_status == "COMPLETED":
                self.log(conn, "BATCH_COMPLETED", "全部步骤确认完成", batch_id=batch_id)
            return self.batch_status(conn, batch_id)

    # ---------------- 重新编排 / 取消 ----------------

    def replan_batch(self, batch_id, buffer_room_ids=None):
        """以当前实际房位，为未到位的住客组重新编排。已确认步骤保留不动。"""
        with self.db.tx() as conn:
            batch = self.get_batch(conn, batch_id)
            if batch["status"] not in ("PLANNED", "IN_PROGRESS", "FAILED"):
                raise ApiError(409, f"批次状态为 {batch['status']}，不能重新编排")
            now = self.now(conn)
            assigns = conn.execute(
                "SELECT * FROM batch_assignments WHERE batch_id=?", (batch_id,)
            ).fetchall()
            departed, not_in_place = [], []
            for a in assigns:
                g = self.get_group(conn, a["group_id"])
                if self.in_place(g, a["final_target_room_id"]):
                    continue
                if g["status"] != "IN_HOUSE":
                    departed.append(
                        f"住客组 {g['group_id']} 已离店且未到位"
                        f"（最后房间 {g['last_room_id']}，目标 {a['final_target_room_id']}）"
                    )
                else:
                    not_in_place.append((g["group_id"], a["final_target_room_id"]))
            if departed:
                reason = "；".join(departed)
                conn.execute("UPDATE batches SET status='FAILED', failure_reason=?, updated_at=? WHERE batch_id=?",
                             (reason, now, batch_id))
                self.log(conn, "BATCH_FAILED", reason, batch_id=batch_id)
                raise ApiError(422, {"batch_id": batch_id, "errors": departed})
            if not not_in_place:
                conn.execute(
                    "UPDATE steps SET status='SUPERSEDED' WHERE batch_id=? AND version=? AND status IN ('PENDING','INITIATED')",
                    (batch_id, batch["plan_version"]),
                )
                conn.execute("UPDATE batches SET status='COMPLETED', updated_at=? WHERE batch_id=?",
                             (now, batch_id))
                self.log(conn, "BATCH_COMPLETED", "全部住客组已到位", batch_id=batch_id)
                return self.batch_status(conn, batch_id)

            if buffer_room_ids is None:
                buffers = [
                    r["room_id"]
                    for r in conn.execute("SELECT room_id FROM batch_buffers WHERE batch_id=?", (batch_id,))
                ]
            else:
                buffers = list(dict.fromkeys(buffer_room_ids))
            try:
                planned = self.build_plan(conn, not_in_place, buffers, exclude_batch_id=batch_id)
            except ApiError as e:
                reason = "；".join(e.detail) if isinstance(e.detail, list) else str(e.detail)
                conn.execute("UPDATE batches SET status='FAILED', failure_reason=?, updated_at=? WHERE batch_id=?",
                             (reason, now, batch_id))
                self.log(conn, "BATCH_FAILED", reason, batch_id=batch_id)
                raise ApiError(422, {"batch_id": batch_id, "errors": e.detail})

            # 旧版未确认步骤作废（保留审计），追加新版本步骤
            conn.execute(
                "UPDATE steps SET status='SUPERSEDED' WHERE batch_id=? AND version=? AND status IN ('PENDING','INITIATED')",
                (batch_id, batch["plan_version"]),
            )
            if buffer_room_ids is not None:
                conn.execute("DELETE FROM batch_buffers WHERE batch_id=?", (batch_id,))
                for b in buffers:
                    conn.execute("INSERT INTO batch_buffers VALUES (?,?)", (batch_id, b))
            new_version = batch["plan_version"] + 1
            maxseq = conn.execute(
                "SELECT COALESCE(MAX(seq),0) AS m FROM steps WHERE batch_id=?", (batch_id,)
            ).fetchone()["m"]
            for i, (g, f, t) in enumerate(planned, start=1):
                conn.execute(
                    "INSERT INTO steps(step_id, batch_id, version, seq, group_id, from_room_id, to_room_id, status) "
                    "VALUES (?,?,?,?,?,?,?,'PENDING')",
                    (new_id("S"), batch_id, new_version, maxseq + i, g, f, t),
                )
            has_confirmed = conn.execute(
                "SELECT 1 FROM steps WHERE batch_id=? AND status='CONFIRMED' LIMIT 1", (batch_id,)
            ).fetchone()
            new_status = "IN_PROGRESS" if has_confirmed else "PLANNED"
            conn.execute(
                "UPDATE batches SET status=?, plan_version=?, failure_reason=NULL, updated_at=? WHERE batch_id=?",
                (new_status, new_version, now, batch_id),
            )
            self.log(
                conn, "BATCH_REPLANNED",
                f"以当前实际房位重新编排 {len(not_in_place)} 组未到位住客，"
                f"新增 {len(planned)} 步（版本 v{new_version}）",
                batch_id=batch_id,
            )
            return self.batch_status(conn, batch_id)

    def cancel_batch(self, batch_id):
        with self.db.tx() as conn:
            batch = self.get_batch(conn, batch_id)
            if batch["status"] in ("COMPLETED", "CANCELLED"):
                raise ApiError(409, f"批次已{batch['status']}，不能取消")
            now = self.now(conn)
            cur = conn.execute(
                "UPDATE steps SET status='CANCELLED' WHERE batch_id=? AND version=? AND status IN ('PENDING','INITIATED')",
                (batch_id, batch["plan_version"]),
            )
            conn.execute("UPDATE batches SET status='CANCELLED', updated_at=? WHERE batch_id=?",
                         (now, batch_id))
            confirmed = conn.execute(
                "SELECT COUNT(*) AS n FROM steps WHERE batch_id=? AND status='CONFIRMED'", (batch_id,)
            ).fetchone()["n"]
            self.log(
                conn, "BATCH_CANCELLED",
                f"取消 {cur.rowcount} 个未确认步骤；{confirmed} 个已确认步骤保持有效，不随整批取消抹掉",
                batch_id=batch_id,
            )
            return self.batch_status(conn, batch_id)

    # ---------------- 模拟时间 ----------------

    def get_time(self):
        with self.db.read() as conn:
            return {"now": self.now(conn)}

    def advance_time(self, to=None, minutes=None):
        if (to is None) == (minutes is None):
            raise ApiError(400, "请且仅请提供 to（目标时间）或 minutes（前进分钟数）之一")
        with self.db.tx() as conn:
            cur = parse_dt(self.now(conn))
            new = parse_dt(to, "目标时间") if to is not None else cur + timedelta(minutes=minutes)
            if new < cur:
                raise ApiError(400, "模拟时间不可回退")
            new_str = fmt(new)
            departed, arrived, conflicts = [], [], []

            # 先处理离店：计划离店时间已过的在店住客组离店，房间转未清洁
            for g in conn.execute(
                "SELECT * FROM groups WHERE status='IN_HOUSE' AND planned_departure<=? "
                "ORDER BY planned_departure",
                (new_str,),
            ):
                conn.execute(
                    "UPDATE groups SET status='DEPARTED', last_room_id=current_room_id, "
                    "current_room_id=NULL, departed_at=? WHERE group_id=?",
                    (g["planned_departure"], g["group_id"]),
                )
                conn.execute("UPDATE rooms SET clean=0 WHERE room_id=?", (g["current_room_id"],))
                self.hk_log(conn, g["current_room_id"], "VACATED",
                            f"住客组 {g['group_id']} 离店，房间转未清洁")
                self.log(conn, "GROUP_DEPARTED",
                         f"住客组 {g['group_id']} 离店，房间 {g['current_room_id']} 转未清洁",
                         group_id=g["group_id"], room_id=g["current_room_id"])
                departed.append({"group_id": g["group_id"], "room_id": g["current_room_id"],
                                 "departed_at": g["planned_departure"]})

            # 再处理到达：确定到达计划到点，房间须空、已清洁、未封锁
            for g in conn.execute(
                "SELECT * FROM groups WHERE status='DUE_IN' AND arrival_time<=? ORDER BY arrival_time",
                (new_str,),
            ):
                room_id = g["assigned_room_id"]
                room = self.get_room(conn, room_id)
                occ = self.occupancy(conn)
                reason = None
                if occ.get(room_id):
                    reason = f"房间仍被住客组 {occ[room_id]} 占用"
                elif room["blocked"]:
                    reason = f"房间被房务封锁（{room['block_reason'] or '未说明'}）"
                elif not room["clean"]:
                    reason = "房间尚未清洁"
                if reason:
                    conflicts.append({"group_id": g["group_id"], "room_id": room_id, "reason": reason})
                    self.log(conn, "ARRIVAL_CONFLICT",
                             f"住客组 {g['group_id']} 到达 {room_id} 受阻：{reason}",
                             group_id=g["group_id"], room_id=room_id)
                    continue
                conn.execute(
                    "UPDATE groups SET status='IN_HOUSE', current_room_id=? WHERE group_id=?",
                    (room_id, g["group_id"]),
                )
                self.log(conn, "GROUP_ARRIVED", f"住客组 {g['group_id']} 到达入住 {room_id}",
                         group_id=g["group_id"], room_id=room_id)
                arrived.append({"group_id": g["group_id"], "room_id": room_id})

            conn.execute("UPDATE clock SET now=? WHERE id=1", (new_str,))
            self.log(conn, "TIME_ADVANCED",
                     f"模拟时间推进至 {new_str}：离店 {len(departed)}，到达 {len(arrived)}，"
                     f"到达受阻 {len(conflicts)}")
            return {
                "now": new_str,
                "departed": departed,
                "arrived": arrived,
                "arrival_conflicts": conflicts,
            }

    # ---------------- 事件查询 ----------------

    def list_events(self, batch_id=None, group_id=None, room_id=None, type_=None):
        with self.db.read() as conn:
            q, args = "SELECT * FROM events WHERE 1=1", []
            if batch_id:
                q += " AND batch_id=?"
                args.append(batch_id)
            if group_id:
                q += " AND group_id=?"
                args.append(group_id)
            if room_id:
                q += " AND room_id=?"
                args.append(room_id)
            if type_:
                q += " AND type=?"
                args.append(type_)
            q += " ORDER BY id"
            return [dict(r) for r in conn.execute(q, args)]
