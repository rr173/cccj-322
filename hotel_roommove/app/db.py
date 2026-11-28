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

-- ===== 夜间房费日结 =====
-- 启用信息：启用时刻之前不补造账单，只结“截止时刻晚于启用时刻”的营业日
CREATE TABLE IF NOT EXISTS billing_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 实际占房时段：每次实际住处变化（入住/到达/换房确认/离店）记录一段。
-- 快照规则见 app/billing.py：营业日 D 取 D+1 零点前一刻的实际占房。
CREATE TABLE IF NOT EXISTS occupancy_periods (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id TEXT NOT NULL,
  room_id TEXT NOT NULL,
  start_at TEXT NOT NULL,
  end_at TEXT,                 -- NULL 表示仍实际占用
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_occ_group ON occupancy_periods(group_id, start_at);
CREATE INDEX IF NOT EXISTS idx_occ_room ON occupancy_periods(room_id, start_at);

-- 营业日 + 房间的房价（当前版本）。金额为非负整数分。
CREATE TABLE IF NOT EXISTS room_prices (
  business_date TEXT NOT NULL,
  room_id TEXT NOT NULL,
  price_cents INTEGER NOT NULL,
  version INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (business_date, room_id)
);

-- 房价版本历史（人工登记与更正都留版本，便于追溯“账单显示的当前价格版本”）
CREATE TABLE IF NOT EXISTS room_price_versions (
  business_date TEXT NOT NULL,
  room_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  price_cents INTEGER NOT NULL,
  source TEXT NOT NULL,        -- MANUAL / CORRECTION
  operation_id TEXT,
  reason TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (business_date, room_id, version)
);

-- 日结账单：一个营业日只允许一张（business_date UNIQUE 是并发/重启的最终防线）
CREATE TABLE IF NOT EXISTS bills (
  bill_id TEXT PRIMARY KEY,
  business_date TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  cutoff_at TEXT NOT NULL,
  currency TEXT NOT NULL DEFAULT 'CNY',
  created_at TEXT NOT NULL
);

-- 原始房费明细：保留原营业日、入住单、实际房号、记账金额与记账时价格版本
CREATE TABLE IF NOT EXISTS bill_lines (
  line_id TEXT PRIMARY KEY,
  bill_id TEXT NOT NULL,
  business_date TEXT NOT NULL,
  group_id TEXT NOT NULL,
  room_id TEXT NOT NULL,
  price_cents INTEGER NOT NULL,
  price_version INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_bill_lines_bill_group ON bill_lines(bill_id, group_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_bill_lines_bill_room ON bill_lines(bill_id, room_id);

-- 价格更正：只追加“新旧差额”，绝不覆盖原账或既有更正；operation_id 幂等
CREATE TABLE IF NOT EXISTS bill_corrections (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  correction_id TEXT NOT NULL UNIQUE,
  operation_id TEXT NOT NULL UNIQUE,
  bill_id TEXT NOT NULL,
  business_date TEXT NOT NULL,
  room_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  old_price_cents INTEGER NOT NULL,
  new_price_cents INTEGER NOT NULL,
  delta_cents INTEGER NOT NULL,
  old_version INTEGER NOT NULL,
  new_version INTEGER NOT NULL,
  reason TEXT,
  request_fingerprint TEXT NOT NULL,
  net_after_cents INTEGER NOT NULL,
  bill_net_after_cents INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corrections_bill ON bill_corrections(bill_id, room_id);
CREATE INDEX IF NOT EXISTS idx_corrections_group ON bill_corrections(group_id);

-- ===== 公司/住客结算（只引用已日结房费，不改写日结与更正）=====
-- 公司挂账额度：全酒店共用，每家公司一行；额度不能为负
CREATE TABLE IF NOT EXISTS companies (
  company_id TEXT PRIMARY KEY,
  name TEXT,
  credit_limit_cents INTEGER NOT NULL CHECK (credit_limit_cents >= 0),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- 结算草稿：status DRAFT(有效) / ISSUED(已签发) / CANCELLED(已撤销)
CREATE TABLE IF NOT EXISTS settlement_drafts (
  draft_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL,
  company_id TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  issued_at TEXT,
  issued_voucher_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_drafts_company ON settlement_drafts(company_id, status);
CREATE INDEX IF NOT EXISTS idx_drafts_group ON settlement_drafts(group_id, status);

-- 草稿逐笔房费约定：每笔约定公司承担上限（非负），并快照准备时的净额与价格版本；
-- reserved_cents 为该笔在草稿期间冻结的公司额度 = min(快照净额, 上限)，撤销即归还。
CREATE TABLE IF NOT EXISTS settlement_draft_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  draft_id TEXT NOT NULL,
  line_id TEXT NOT NULL,
  company_cap_cents INTEGER NOT NULL CHECK (company_cap_cents >= 0),
  snapshot_net_cents INTEGER NOT NULL CHECK (snapshot_net_cents >= 0),
  snapshot_price_version INTEGER NOT NULL,
  reserved_cents INTEGER NOT NULL CHECK (reserved_cents >= 0),
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_draft_line ON settlement_draft_lines(draft_id, line_id);

-- 有效草稿房费互斥锁：一笔房费至多被一个有效（DRAFT）草稿占用；
-- 签发/撤销时删除对应锁，已签发房费靠凭证侧部分唯一索引兜底。
CREATE TABLE IF NOT EXISTS settlement_active_locks (
  line_id TEXT PRIMARY KEY,
  draft_id TEXT NOT NULL
);

-- 结算凭证：一份草稿成功签发对应一份凭证（draft_id 部分唯一，重复签发返回原凭证）；
-- kind ORIGINAL(原结算) / TOPUP(补差)；补差不关联草稿、带 operation_id 并指向原凭证。
CREATE TABLE IF NOT EXISTS settlement_vouchers (
  voucher_id TEXT PRIMARY KEY,
  draft_id TEXT,
  group_id TEXT NOT NULL,
  company_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  operation_id TEXT,
  original_voucher_id TEXT,
  currency TEXT NOT NULL DEFAULT 'CNY',
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_voucher_draft
  ON settlement_vouchers(draft_id) WHERE draft_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_vouchers_company ON settlement_vouchers(company_id);
CREATE INDEX IF NOT EXISTS idx_vouchers_group ON settlement_vouchers(group_id);
CREATE INDEX IF NOT EXISTS idx_vouchers_original ON settlement_vouchers(original_voucher_id);

-- 凭证明细：按方（COMPANY/GUEST）逐笔对回原始房费 line_id。
-- 原结算金额非负；补差金额为差额，可正可负。
CREATE TABLE IF NOT EXISTS settlement_voucher_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  voucher_id TEXT NOT NULL,
  line_id TEXT NOT NULL,
  party TEXT NOT NULL,
  kind TEXT NOT NULL,
  business_date TEXT NOT NULL,
  room_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  net_cents INTEGER NOT NULL,
  company_cap_cents INTEGER NOT NULL,
  price_version INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vl_voucher ON settlement_voucher_lines(voucher_id);
CREATE INDEX IF NOT EXISTS idx_vl_line_party ON settlement_voucher_lines(line_id, party);
-- 同一笔房费对同一方只能有一笔原结算明细（重复签发的最终防线）
CREATE UNIQUE INDEX IF NOT EXISTS ux_vl_original_line_party
  ON settlement_voucher_lines(line_id, party) WHERE kind='ORIGINAL';

-- 补差请求幂等：操作编号全局唯一；同编号+同原结算重试永远返回原结果，
-- 已完成编号不能用于另一结算。no_delta=1 表示两方各笔均无差额（不出凭证）。
CREATE TABLE IF NOT EXISTS settlement_topup_requests (
  operation_id TEXT PRIMARY KEY,
  original_voucher_id TEXT NOT NULL,
  request_fingerprint TEXT NOT NULL,
  result_voucher_id TEXT,
  no_delta INTEGER NOT NULL,
  created_at TEXT NOT NULL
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
            self._init_billing()

    def _init_billing(self):
        """房费日结启用：记录启用时刻；旧库升级时按当前实际占房接续。

        只在首次启用时执行：
        ① enabled_at = 启用当时的模拟时钟；更早营业日（截止时刻不晚于它）不予结账，
           不补造启用前的记录；
        ② 为当前在店组从启用时刻起开放占房时段，结账从此刻接续。
        """
        from .billing import repair_open_occupancy

        row = self.conn.execute(
            "SELECT value FROM billing_meta WHERE key='enabled_at'"
        ).fetchone()
        if row is not None:
            return
        now = self.conn.execute("SELECT now FROM clock WHERE id=1").fetchone()["now"]
        self.conn.execute(
            "INSERT INTO billing_meta(key, value) VALUES ('enabled_at', ?)", (now,)
        )
        repair_open_occupancy(self.conn, now)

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
