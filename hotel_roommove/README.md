# 酒店连住换房后端

Python + FastAPI + SQLite 实现的连住换房（room move）后端，**不含售卖与支付**。
所有操作使用**本地模拟时间**（无时区 ISO 本地时间），由库内时钟表统一提供。

## 运行

```bash
pip install -r requirements.txt
cd hotel_roommove
python3 -m uvicorn app.main:app --reload
# 可选环境变量：
#   HOTEL_DB         SQLite 文件路径（默认 ./hotel.db）
#   HOTEL_SIM_START  模拟时钟起点（默认 2026-11-27T09:00:00）
```

交互式文档：`http://127.0.0.1:8000/docs`
测试：`python3 -m pytest tests/ -q`（18 个用例覆盖下文全部规则）

## 领域模型

| 概念 | 说明 |
|---|---|
| 住客组（入住单） | 主客 + 同行人作为**一组**，任何移动都整组进行，绝不拆开。字段：当前实际房间、计划离店时间；未来住客为 `DUE_IN`，带确定到达房间与到达时间 |
| 房间 | `clean`（清洁回执状态）、`blocked`（房务临时封锁）。住客离开（换出/离店）后自动转未清洁，仅房务提交清洁回执后可交下一组 |
| 换房批次 | 一组“住客组 → 最终目标房”的指定 + 指定周转房，系统求出**可实际完成**的逐步编排 |
| 编排步骤 | 有序步骤（组、起点、终点）。只允许按序逐步执行；版本号区分重新编排前后的方案；已确认步骤永久保留 |
| 模拟时钟 | `clock` 表唯一一行；推进时自动处理到点离店（房间转未清洁）与到点到达（受阻则记录冲突） |

## 核心规则落点

- **目标房约束**：不能仍有住客（批次内互换/循环除外）；在“换入至计划离店”期间
  不能有已确定的到达安排（`DUE_IN` 到达时间 < 该组计划离店时间即冲突）。
- **周转房**：必须指定、已清洁、空房、未封锁，且在“换入至计划离店”期间无确定到达
  （按批次内最大计划离店时间计）。两组互换等纯循环必须借助周转房打破，否则批次
  以 `FAILED` 落账并给出原因。
- **编排假设**：可假设腾出的房间届时清洁完成（允许把将被腾出的房/脏空房排入计划），
  但**不可假设封锁解除**（封锁房一律不得作为计划目标或周转房）。
- **实际交接**：分“发起（initiate）/ 确认（confirm）”两阶段。确认时**重查**：
  ① 房务（目标房已清洁、未封锁、无新确定到达）；② 入住单（组仍在店且实际位于
  计划起点）；③ **下一步是否仍合规**（其目标房未被封、其组位置与计划一致等）。
  确认失败则交接未发生，步骤退回待执行并记录卡点。
- **已确认步骤不可抹掉**：整批取消只取消未确认步骤；已确认步骤及其账面效果保留。
- **房务独立**：清洁完成 / 临时封锁 / 解除封锁由房务独立提交。封锁可发生在计划后
  或已确认若干步之后；**不会把已在该房的住客从账面移走**，但会阻止新交接进入该房。
- **重新编排**：`POST /batches/{id}/replan` 以**当前实际房位**为未到位住客重新求
  解；可整体替换周转房指定；旧步骤标记 `SUPERSEDED` 保留审计；编排失败批次落
  `FAILED` 且原因可查。
- **住客视角**：`GET /guest-view/{group_id}` 只展示已确认交接后的实际房间；
  待执行换房以 `pending_move.effective=false` 提示，**不显示为已搬**。
- **可查卡点**：`GET /batches/{id}` 给出每组实际房间、是否到位、队首步骤、
  `stuck_points`（待清洁回执 / 封锁 / 住客已离店 / 到达冲突等）；批次失败、
  确认竞争（`CONFIRM_RACE`）、确认失败（`CONFIRM_FAILED`）等均在 `/events` 可查。
- **并发**：所有写操作在 `BEGIN IMMEDIATE` 事务 + 进程级锁内串行执行；并发确认
  同一步骤时恰好一个成功，另一个收到 409 并记录竞争事件。

## API 一览

| 方法/路径 | 说明 |
|---|---|
| `GET /time` · `POST /time/advance` | 查询/推进模拟时间（`to` 或 `minutes`）；推进时自动处理离店与到达 |
| `POST /rooms` · `GET /rooms` · `GET /rooms/{id}` | 房间建档与查询（含占用、下一到达、批次预留） |
| `POST /groups` · `GET /groups` · `GET /groups/{id}` | 入住单建档（`in_house` / `due_in`）与查询 |
| `GET /guest-view/{group_id}` | 住客视角（仅实际房位生效） |
| `POST /housekeeping/clean` · `/block` · `/unblock` | 房务：清洁回执 / 临时封锁 / 解除 |
| `GET /housekeeping/events` | 房务事件流水 |
| `POST /batches` | 提交一批换房（含周转房指定）；校验/编排失败返回 422 且批次以 FAILED 落账 |
| `GET /batches` · `GET /batches/{id}` | 批次列表 / 详情（每组实际房间 + 当前卡点） |
| `POST /batches/{id}/steps/{sid}/initiate` | 按编排顺序发起该步交接 |
| `POST /batches/{id}/steps/{sid}/confirm` | 确认交接（重查房务、入住单、下一步合规） |
| `POST /batches/{id}/replan` | 以当前实际房位重新编排未到位住客 |
| `POST /batches/{id}/cancel` | 取消批次（已确认步骤保持有效） |
| `GET /events` | 审计事件（可按批次/组/房间/类型过滤） |

## 典型流程示例（两组互换）

```bash
# 1. 建档：101/102 在住，103 为干净空房
curl -X POST :8000/batches -d '{"assignments":[
  {"group_id":"G1","target_room_id":"102"},
  {"group_id":"G2","target_room_id":"101"}],
  "buffer_room_ids":["103"]}'
# => 编排为 3 步：G1 101→103，G2 102→101，G1 103→102

# 2. 逐步执行：发起 -> 确认；若目标房待清洁，确认 409，
#    房务提交 /housekeeping/clean 后重新发起并确认
curl -X POST :8000/batches/B-xxx/steps/S-1/initiate
curl -X POST :8000/batches/B-xxx/steps/S-1/confirm

# 3. 中途 101 被房务封锁：批次详情 stuck_points 可见卡点；
#    可 /housekeeping/unblock 后继续，或 /replan 换周转房重排
```

## 目录结构

```
app/
  planner.py   编排算法（链式直接移动 + 周转房破环）
  db.py        SQLite 连接、事务（BEGIN IMMEDIATE 串行化写）、表结构
  services.py  全部业务规则（校验、交接、房务、时间推进、卡点计算）
  main.py      FastAPI 路由与请求模型
tests/
  test_roommove.py  18 个端到端用例
```
