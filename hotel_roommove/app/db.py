"""SQLite 数据层：单连接 + 可重入锁，写操作用 BEGIN IMMEDIATE 串行化。"""

import sqlite3
import threading
from contextlib import contextmanager

from .errors import ApiError

SCHEMA = """
-- 本地模拟时钟：所有操作的时间戳都取自这里
CREATE TABLE IF NOT EXISTS clock (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  now TEXT NOT NULL
);

-- 房间：clean 表示“可交付下一组”的清洁回执状态；blocked 为房务临时封锁
-- room_type 为房型；features 为该房具备的设施（JSON 字符串数组）
CREATE TABLE IF NOT EXISTS rooms (
  room_id TEXT PRIMARY KEY,
  clean INTEGER NOT NULL DEFAULT 1,
  blocked INTEGER NOT NULL DEFAULT 0,
  block_reason TEXT,
  blocked_at TEXT,
  room_type TEXT,
  features TEXT NOT NULL DEFAULT '[]'
);

-- 住宿担保（不锁房号的到店承诺）
-- status: HELD(有效担保) / CHECKED_IN(已办理入住) / CANCELLED(已取消) / EXPIRED(到期未入住自然失效)
-- 区间为半开 [arrival_time, departure_time)；HELD 担保参与全局容量兑现判定
CREATE TABLE IF NOT EXISTS guarantees (
  guarantee_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL,
  status TEXT NOT NULL,
  room_type TEXT,
  features TEXT NOT NULL DEFAULT '[]',
  arrival_time TEXT NOT NULL,
  departure_time TEXT NOT NULL,
  checked_in_room_id TEXT,
  checked_in_at TEXT,
  cancelled_at TEXT,
  expired_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- 住客组（入住单）：主客与同行人作为一组，绝不拆开
-- status: DUE_IN(未来到达) / IN_HOUSE(在店) / DEPARTED(已离店)
CREATE TABLE IF NOT EXISTS groups (
  group_id TEXT PRIMARY KEY,
  primary_guest TEXT NOT NULL,
  companions TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL,
  current_room_id TEXT,     -- 在店时的当前实际房间（账面）
  last_room_id TEXT,        -- 离店时最后所住房间
  assigned_room_id TEXT,    -- DUE_IN 的确定到达房间
  arrival_time TEXT,        -- DUE_IN 的确定到达时间
  planned_departure TEXT NOT NULL,
  departed_at TEXT,
  created_at TEXT NOT NULL
);

-- 房务事件（清洁回执 / 封锁 / 解除 / 离店转未清洁）
CREATE TABLE IF NOT EXISTS housekeeping_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  at TEXT NOT NULL,
  note TEXT
);

-- 换房批次
-- status: PLANNED / IN_PROGRESS / COMPLETED / FAILED / CANCELLED
CREATE TABLE IF NOT EXISTS batches (
  batch_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  note TEXT,
  failure_reason TEXT,
  plan_version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- 每组住客的最终目标房
CREATE TABLE IF NOT EXISTS batch_assignments (
  batch_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  final_target_room_id TEXT NOT NULL,
  PRIMARY KEY (batch_id, group_id)
);

-- 指定的周转房
CREATE TABLE IF NOT EXISTS batch_buffers (
  batch_id TEXT NOT NULL,
  room_id TEXT NOT NULL,
  PRIMARY KEY (batch_id, room_id)
);

-- 编排步骤：version 区分重新编排前后的版本；已确认步骤永不删除
-- status: PENDING / INITIATED / CONFIRMED / SUPERSEDED / CANCELLED
CREATE TABLE IF NOT EXISTS steps (
  step_id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  group_id TEXT NOT NULL,
  from_room_id TEXT NOT NULL,
  to_room_id TEXT NOT NULL,
  status TEXT NOT NULL,
  initiated_at TEXT,
  confirmed_at TEXT,
  last_failure TEXT
);

-- 全局审计事件（含确认竞争、失败原因等，可查询）
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  type TEXT NOT NULL,
  batch_id TEXT,
  group_id TEXT,
  room_id TEXT,
  detail TEXT
);
"""


class Database:
    def __init__(self, path: str, sim_start: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.lock = threading.RLock()
        with self.conn:
            self.conn.executescript(SCHEMA)
            self._migrate()
            if self.conn.execute("SELECT 1 FROM clock WHERE id=1").fetchone() is None:
                self.conn.execute("INSERT INTO clock(id, now) VALUES (1, ?)", (sim_start,))

    def _migrate(self):
        """对升级前已存在的库做幂等补列（SQLite 无 IF NOT EXISTS ADD COLUMN）。"""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(rooms)")}
        if "room_type" not in cols:
            self.conn.execute("ALTER TABLE rooms ADD COLUMN room_type TEXT")
        if "features" not in cols:
            self.conn.execute("ALTER TABLE rooms ADD COLUMN features TEXT NOT NULL DEFAULT '[]'")

    @contextmanager
    def tx(self):
        """写事务：持锁 + BEGIN IMMEDIATE，保证确认/房务等竞争操作串行。

        ApiError 属业务拒绝：提交事务内已写入的审计记录（失败落账）后原样抛出；
        其他异常一律回滚。
        """
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except ApiError:
                self.conn.commit()
                raise
            except Exception:
                self.conn.rollback()
                raise
            else:
                self.conn.commit()

    @contextmanager
    def read(self):
        with self.lock:
            yield self.conn
