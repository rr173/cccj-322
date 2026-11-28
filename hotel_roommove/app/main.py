"""FastAPI 入口：酒店连住换房后端（不含售卖与支付）。

运行：
    cd hotel_roommove
    python3 -m uvicorn app.main:app --reload
环境变量：
    HOTEL_DB         SQLite 文件路径（默认 hotel.db）
    HOTEL_SIM_START  模拟时钟起点（默认 2026-11-27T09:00:00）
"""

import os
from typing import Literal, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .db import Database
from .errors import ApiError
from .services import HotelService

DEFAULT_SIM_START = "2026-11-27T09:00:00"


def reject_bool(value, name):
    """金额/额度字段必须是真正的整数：JSON true/false 不是整数分。"""
    if isinstance(value, bool):
        raise ValueError(f"{name}必须是整数，不能是布尔值")
    return value


# ---------- 请求模型 ----------

class RoomIn(BaseModel):
    room_id: str
    clean: bool = True
    room_type: Optional[str] = None
    features: list[str] = Field(default_factory=list)


class GroupIn(BaseModel):
    group_id: Optional[str] = None
    primary_guest: str
    companions: list[str] = Field(default_factory=list)
    planned_departure: str
    mode: Literal["in_house", "due_in"]
    current_room_id: Optional[str] = None      # in_house 必填
    assigned_room_id: Optional[str] = None     # due_in 必填
    arrival_time: Optional[str] = None         # due_in 必填


class GuaranteeIn(BaseModel):
    guarantee_id: Optional[str] = None
    group_id: Optional[str] = None
    primary_guest: str
    companions: list[str] = Field(default_factory=list)
    arrival_time: str
    departure_time: str
    room_type: Optional[str] = None
    features: list[str] = Field(default_factory=list)


class GuaranteeRescheduleIn(BaseModel):
    arrival_time: str
    departure_time: str


class GuaranteeCancelIn(BaseModel):
    reason: Optional[str] = None


class GuaranteeCheckInIn(BaseModel):
    room_id: Optional[str] = None              # 可指定符合条件的房间；省略则系统选房


class AssignmentIn(BaseModel):
    group_id: str
    target_room_id: str


class BatchIn(BaseModel):
    assignments: list[AssignmentIn]
    buffer_room_ids: list[str] = Field(default_factory=list)
    note: Optional[str] = None


class ReplanIn(BaseModel):
    # 提供则整体替换周转房集合；省略则沿用原周转房
    buffer_room_ids: Optional[list[str]] = None


class RoomOpIn(BaseModel):
    room_id: str


class BlockIn(BaseModel):
    room_id: str
    reason: Optional[str] = None


class AdvanceIn(BaseModel):
    to: Optional[str] = None        # ISO 本地时间，推进到该时刻
    minutes: Optional[int] = None   # 或前进若干分钟


class RoomPriceItemIn(BaseModel):
    room_id: str
    price_cents: int               # 非负整数分；零价是有效价格，不是缺价


class RoomPricesIn(BaseModel):
    business_date: str             # YYYY-MM-DD
    prices: list[RoomPriceItemIn]


class BillSettleIn(BaseModel):
    business_date: str             # 要结账的营业日 YYYY-MM-DD


class CorrectChargeIn(BaseModel):
    business_date: str             # 原账所在营业日 YYYY-MM-DD
    room_id: str                   # 原账房号
    expected_version: int          # 账单显示的当前价格版本
    new_price_cents: int           # 新价格（非负整数分）
    operation_id: str              # 操作编号（幂等）
    reason: Optional[str] = None


# ----- 公司/住客结算 -----

class CompanyIn(BaseModel):
    company_id: str
    name: Optional[str] = None
    credit_limit_cents: int        # 挂账额度（非负整数分）

    @field_validator("credit_limit_cents", mode="before")
    @classmethod
    def _not_bool(cls, v):
        return reject_bool(v, "挂账额度")


class CreditLimitIn(BaseModel):
    credit_limit_cents: int        # 新额度（不能为负，且不能低于已占用额）

    @field_validator("credit_limit_cents", mode="before")
    @classmethod
    def _not_bool(cls, v):
        return reject_bool(v, "挂账额度")


class DraftLineIn(BaseModel):
    line_id: str                   # 已日结房费明细 id
    company_cap_cents: int         # 该笔约定的公司承担上限（非负整数分）

    @field_validator("company_cap_cents", mode="before")
    @classmethod
    def _not_bool(cls, v):
        return reject_bool(v, "公司承担上限")


class SettlementDraftIn(BaseModel):
    group_id: str
    company_id: str
    lines: list[DraftLineIn]       # 一笔或多笔尚未签发的日结房费


class TopupIn(BaseModel):
    operation_id: str              # 补差操作编号（全局幂等）


# ---------- 应用工厂 ----------

def create_app(db_path: str = "hotel.db", sim_start: str = DEFAULT_SIM_START) -> FastAPI:
    db = Database(db_path, sim_start)
    svc = HotelService(db)
    app = FastAPI(title="酒店连住换房后端", version="1.0.0")
    app.state.db = db
    app.state.svc = svc

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.get("/")
    def root():
        return {
            "service": "酒店连住换房后端（不含售卖与支付）",
            "simulated_now": svc.get_time()["now"],
            "docs": "/docs",
        }

    # ----- 模拟时间 -----
    @app.get("/time")
    def get_time():
        return svc.get_time()

    @app.post("/time/advance")
    def advance_time(p: AdvanceIn):
        return svc.advance_time(to=p.to, minutes=p.minutes)

    # ----- 房间 -----
    @app.post("/rooms", status_code=201)
    def create_room(p: RoomIn):
        return svc.create_room(p.room_id, p.clean, p.room_type, p.features)

    @app.get("/rooms")
    def list_rooms():
        return svc.list_rooms()

    @app.get("/rooms/{room_id}")
    def get_room(room_id: str):
        return svc.get_room_view(room_id)

    # ----- 住客组（入住单） -----
    @app.post("/groups", status_code=201)
    def create_group(p: GroupIn):
        return svc.create_group(p)

    @app.get("/groups")
    def list_groups():
        return svc.list_groups()

    @app.get("/groups/{group_id}")
    def get_group(group_id: str):
        return svc.get_group_view(group_id)

    @app.get("/guest-view/{group_id}")
    def guest_view(group_id: str):
        return svc.guest_view(group_id)

    # ----- 住宿担保 -----
    @app.post("/guarantees", status_code=201)
    def create_guarantee(p: GuaranteeIn):
        return svc.create_guarantee(p)

    @app.get("/guarantees")
    def list_guarantees(status: Optional[str] = None):
        return svc.list_guarantees(status)

    @app.get("/guarantees/{guarantee_id}")
    def get_guarantee(guarantee_id: str):
        return svc.get_guarantee_view(guarantee_id)

    @app.post("/guarantees/{guarantee_id}/reschedule")
    def reschedule_guarantee(guarantee_id: str, p: GuaranteeRescheduleIn):
        return svc.reschedule_guarantee(guarantee_id, p.arrival_time, p.departure_time)

    @app.post("/guarantees/{guarantee_id}/cancel")
    def cancel_guarantee(guarantee_id: str, p: GuaranteeCancelIn):
        return svc.cancel_guarantee(guarantee_id, p.reason)

    @app.post("/guarantees/{guarantee_id}/check-in")
    def check_in_guarantee(guarantee_id: str, p: GuaranteeCheckInIn):
        return svc.check_in_guarantee(guarantee_id, p.room_id)

    # ----- 房务 -----
    @app.post("/housekeeping/clean")
    def hk_clean(p: RoomOpIn):
        return svc.hk_clean(p.room_id)

    @app.post("/housekeeping/block")
    def hk_block(p: BlockIn):
        return svc.hk_block(p.room_id, p.reason)

    @app.post("/housekeeping/unblock")
    def hk_unblock(p: RoomOpIn):
        return svc.hk_unblock(p.room_id)

    @app.get("/housekeeping/events")
    def hk_events(room_id: Optional[str] = None):
        return svc.hk_events(room_id)

    # ----- 换房批次 -----
    @app.post("/batches", status_code=201)
    def create_batch(p: BatchIn):
        return svc.create_batch(p)

    @app.get("/batches")
    def list_batches():
        return svc.list_batches()

    @app.get("/batches/{batch_id}")
    def get_batch(batch_id: str):
        return svc.get_batch_status(batch_id)

    @app.post("/batches/{batch_id}/steps/{step_id}/initiate")
    def initiate_step(batch_id: str, step_id: str):
        return svc.initiate_step(batch_id, step_id)

    @app.post("/batches/{batch_id}/steps/{step_id}/confirm")
    def confirm_step(batch_id: str, step_id: str):
        return svc.confirm_step(batch_id, step_id)

    @app.post("/batches/{batch_id}/replan")
    def replan_batch(batch_id: str, p: ReplanIn):
        return svc.replan_batch(batch_id, p.buffer_room_ids)

    @app.post("/batches/{batch_id}/cancel")
    def cancel_batch(batch_id: str):
        return svc.cancel_batch(batch_id)

    # ----- 夜间房费日结 -----
    @app.get("/billing")
    def billing_status():
        return svc.billing_status()

    @app.post("/billing/prices")
    def set_prices(p: RoomPricesIn):
        return svc.set_room_prices(p.business_date, [i.model_dump() for i in p.prices])

    @app.get("/billing/prices")
    def list_prices(business_date: Optional[str] = None, room_id: Optional[str] = None):
        return svc.list_room_prices(business_date, room_id)

    @app.post("/billing/settle")
    def settle_day(p: BillSettleIn):
        return svc.settle_day(p.business_date)

    @app.get("/billing/bills")
    def list_bills():
        return svc.list_bills()

    @app.get("/billing/bills/{business_date}")
    def get_bill(business_date: str):
        return svc.get_bill(business_date)

    @app.get("/billing/groups/{group_id}")
    def group_bill(group_id: str):
        return svc.group_bill(group_id)

    @app.post("/billing/corrections")
    def correct_charge(p: CorrectChargeIn):
        return svc.correct_charge(
            p.business_date, p.room_id, p.expected_version, p.new_price_cents,
            p.operation_id, p.reason,
        )

    @app.get("/billing/corrections")
    def list_corrections(business_date: Optional[str] = None,
                         group_id: Optional[str] = None,
                         room_id: Optional[str] = None):
        return svc.list_corrections(business_date, group_id, room_id)

    # ----- 公司/住客结算 -----
    @app.post("/settlement/companies", status_code=201)
    def register_company(p: CompanyIn):
        return svc.register_company(p.company_id, p.credit_limit_cents, p.name)

    @app.get("/settlement/companies")
    def list_companies():
        return svc.list_companies()

    @app.get("/settlement/companies/{company_id}")
    def get_company(company_id: str):
        return svc.get_company(company_id)

    @app.post("/settlement/companies/{company_id}/credit-limit")
    def update_credit_limit(company_id: str, p: CreditLimitIn):
        return svc.update_credit_limit(company_id, p.credit_limit_cents)

    @app.post("/settlement/drafts", status_code=201)
    def prepare_draft(p: SettlementDraftIn):
        return svc.prepare_settlement_draft(
            p.group_id, p.company_id, [i.model_dump() for i in p.lines]
        )

    @app.get("/settlement/drafts")
    def list_drafts(group_id: Optional[str] = None, company_id: Optional[str] = None,
                    status: Optional[str] = None):
        return svc.list_drafts(group_id, company_id, status)

    @app.get("/settlement/drafts/{draft_id}")
    def get_draft(draft_id: str):
        return svc.get_draft(draft_id)

    @app.post("/settlement/drafts/{draft_id}/cancel")
    def cancel_draft(draft_id: str):
        return svc.cancel_settlement_draft(draft_id)

    @app.post("/settlement/drafts/{draft_id}/issue")
    def issue_draft(draft_id: str):
        return svc.issue_settlement_draft(draft_id)

    @app.post("/settlement/vouchers/{voucher_id}/topup")
    def issue_topup(voucher_id: str, p: TopupIn):
        return svc.issue_topup(voucher_id, p.operation_id)

    @app.get("/settlement/vouchers")
    def list_vouchers(group_id: Optional[str] = None, company_id: Optional[str] = None,
                      kind: Optional[str] = None):
        return svc.list_vouchers(group_id, company_id, kind)

    @app.get("/settlement/vouchers/{voucher_id}")
    def get_voucher(voucher_id: str):
        return svc.get_voucher(voucher_id)

    @app.get("/settlement/groups/{group_id}")
    def group_settlement(group_id: str):
        return svc.group_settlement(group_id)

    # ----- 事件审计 -----
    @app.get("/events")
    def list_events(batch_id: Optional[str] = None, group_id: Optional[str] = None,
                    room_id: Optional[str] = None, type: Optional[str] = None):
        return svc.list_events(batch_id, group_id, room_id, type)

    return app


app = create_app(
    db_path=os.environ.get("HOTEL_DB", "hotel.db"),
    sim_start=os.environ.get("HOTEL_SIM_START", DEFAULT_SIM_START),
)
