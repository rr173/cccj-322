"""担保容量可行性：区间房间分配的纯函数算法（不依赖数据库）。

每份未结束担保要求：在整个半开区间 [arrival, departure) 内，由**同一间**符合
房型/设施要求的房间整段容纳——不能用不同房间分段拼出空位；时间区间有重叠的
两份担保不能共用同一间房。

既有业务以“固定房间时段 (room_id, start, end)”计入，担保候选房必须在整个
约定区间内不与任何固定时段冲突；再在担保之间做带资格约束的区间分配（回溯 +
最受限优先），判定全部未结束担保能否同时兑现。
"""

from __future__ import annotations


class FeasibilityError(Exception):
    """求解过程本身异常（区别于“不可行”这一正常业务结果）。"""


def overlaps(start1, end1, start2, end2):
    """半开区间重叠判定：端点相接（一端离店与另一端到店同一时刻）不算重叠。"""
    return start1 < end2 and start2 < end1


def room_matches(room, room_type, features):
    """房间是否满足担保的房型与设施要求（设施为包含关系）。"""
    if room_type and room.get("room_type") != room_type:
        return False
    have = set(room.get("features") or [])
    return all(f in have for f in (features or []))


def _requirement_text(g):
    parts = []
    if g.get("room_type"):
        parts.append(f"房型 {g['room_type']}")
    feats = g.get("features") or []
    if feats:
        parts.append("设施 " + "/".join(feats))
    return "、".join(parts) if parts else "不限房型设施"


def _candidate_rooms(g, rooms, fixed_by_room):
    """该担保在整个约定区间内可用的房间：符合要求且无固定时段冲突。"""
    out = []
    for room in rooms:
        rid = room["room_id"]
        if not room_matches(room, g.get("room_type"), g.get("features")):
            continue
        if any(
            overlaps(g["arrival_time"], g["departure_time"], s, e)
            for s, e in fixed_by_room.get(rid, ())
        ):
            continue
        out.append(rid)
    return out


def evaluate_guarantees(guarantees, rooms, fixed_intervals, node_limit=200_000):
    """判定担保集合是否可同时兑现。

    guarantees: [{"guarantee_id", "arrival_time", "departure_time",
                  "room_type", "features"}]（时间为 datetime）
    rooms:      [{"room_id", "room_type", "features": [...]}]
    fixed_intervals: [(room_id, start_dt, end_dt), ...]

    返回 (feasible: bool, reasons: list[str], assignment: {guarantee_id: room_id})。
    """
    fixed_by_room: dict[str, list] = {}
    for rid, s, e in fixed_intervals:
        fixed_by_room.setdefault(rid, []).append((s, e))

    candidates: dict[str, list[str]] = {}
    reasons: list[str] = []
    for g in guarantees:
        cands = _candidate_rooms(g, rooms, fixed_by_room)
        candidates[g["guarantee_id"]] = cands
        if not cands:
            reasons.append(
                f"担保 {g['guarantee_id']}（{_requirement_text(g)}，"
                f"{g['arrival_time']:%Y-%m-%dT%H:%M:%S}~"
                f"{g['departure_time']:%Y-%m-%dT%H:%M:%S}）"
                "找不到任何一间能在整个约定区间内符合要求且不与既有占房/保留冲突的房间"
                "（不接受分段拼房）"
            )
    if reasons:
        return False, reasons, {}
    if not guarantees:
        return True, [], {}

    gmap = {g["guarantee_id"]: g for g in guarantees}
    # 最受限优先：候选房最少、到店最早的担保先分配
    order = sorted(
        guarantees,
        key=lambda g: (len(candidates[g["guarantee_id"]]), g["arrival_time"], g["guarantee_id"]),
    )
    rooms_by_id = {r["room_id"]: r for r in rooms}
    assignment: dict[str, str] = {}
    nodes = [0]
    failed_gid = [None]

    def flexibility(rid, remaining):
        """该房还能满足多少份剩余担保：数值越小越该先用（留给弹性大的房）。"""
        return sum(
            1
            for g in remaining
            if rid in candidates[g["guarantee_id"]]
            and room_matches(rooms_by_id[rid], g.get("room_type"), g.get("features"))
        )

    def backtrack(idx):
        if idx == len(order):
            return True
        nodes[0] += 1
        if nodes[0] > node_limit:
            raise FeasibilityError(["担保容量求解超出搜索上限，请缩小操作批量后重试"])
        g = order[idx]
        gid = g["guarantee_id"]
        remaining = order[idx + 1:]
        ranked = sorted(
            candidates[gid], key=lambda rid: (flexibility(rid, remaining), rid)
        )
        for rid in ranked:
            if any(
                orid == rid
                and overlaps(
                    g["arrival_time"],
                    g["departure_time"],
                    gmap[ogid]["arrival_time"],
                    gmap[ogid]["departure_time"],
                )
                for ogid, orid in assignment.items()
            ):
                continue
            assignment[gid] = rid
            if backtrack(idx + 1):
                return True
            del assignment[gid]
        failed_gid[0] = gid
        return False

    if backtrack(0):
        return True, [], dict(assignment)

    g = gmap[failed_gid[0]]
    reasons.append(
        f"存在时间重叠的担保需求超过符合条件房间的供给，无法同时兑现全部未结束担保；"
        f"最先无法安排的是担保 {failed_gid[0]}（{_requirement_text(g)}，"
        f"{g['arrival_time']:%Y-%m-%dT%H:%M:%S}~{g['departure_time']:%Y-%m-%dT%H:%M:%S}）"
    )
    return False, reasons, {}
