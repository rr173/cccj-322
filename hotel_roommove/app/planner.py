"""换房编排算法（纯函数，不依赖数据库）。

问题模型：若干住客组各有一个当前房间和一个最终目标房，每间房同一时刻
只能住一组，每组同一时刻必须有唯一落脚房。求一个可实际执行的移动序列。

- 目标房为空房 -> 直接移入（链式依次腾空）。
- 纯循环（如两组互换）-> 必须借助至少一间周转房打破环：
  环上某组先入周转房，链条随之解开，最后该组从周转房进入最终目标房。

只要存在至少一间可用周转房，任意置换均可解；没有周转房且存在环则不可行。
"""


class PlanError(Exception):
    """编排不可行。"""


def plan_steps(positions, targets, buffers):
    """计算移动序列。

    positions: {group_id: 当前房间}
    targets:   {group_id: 最终目标房}
    buffers:   [可用周转房]（当前为空房，可反复使用）

    返回 [(group_id, from_room, to_room), ...]，按顺序执行。
    无法编排时抛出 PlanError。
    """
    steps = []
    occ = {}  # room -> group
    for g, r in positions.items():
        occ[r] = g
    remaining = {g for g in targets if positions.get(g) != targets[g]}
    cur = dict(positions)
    bufs = list(dict.fromkeys(buffers or []))

    guard = 0
    limit = 10 * (len(targets) + len(bufs) + 2)
    while remaining:
        guard += 1
        if guard > limit:
            raise PlanError("编排内部错误：序列无法收敛")
        # 1) 优先直接移动：目标房当前为空
        moved = False
        for g in sorted(remaining):
            t = targets[g]
            if occ.get(t) is None:
                steps.append((g, cur[g], t))
                occ[cur[g]] = None
                occ[t] = g
                cur[g] = t
                remaining.discard(g)
                moved = True
                break
        if moved:
            continue
        # 2) 剩余为纯环，用一间空闲周转房打破
        free_buf = next((b for b in bufs if occ.get(b) is None), None)
        if free_buf is None:
            raise PlanError(
                "存在循环换房（例如两组互换），需要指定至少一间可用周转房才能编排"
            )
        g0 = sorted(remaining)[0]
        steps.append((g0, cur[g0], free_buf))
        occ[cur[g0]] = None
        occ[free_buf] = g0
        cur[g0] = free_buf
        # 环已打破，回到第 1 步依次直接移动
    return steps
