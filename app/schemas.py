"""Pydantic 请求/响应模型。"""
from datetime import datetime

from pydantic import BaseModel, Field


class StartRequest(BaseModel):
    cabinet_no: str = Field(..., examples=["CAB-001"])
    new_item_no: str = Field(..., examples=["ITEM-NEW-009"])


class RegisterRequest(BaseModel):
    job_id: str = Field(..., examples=["..."])
    physical_item_no: str = Field(..., examples=["ITEM-NEW-009"])


class JobEventOut(BaseModel):
    id: int
    event_type: str
    detail: str | None = None
    at: datetime

    model_config = {"from_attributes": True}


class JobOut(BaseModel):
    job_id: str
    cabinet_no: str
    new_item_no: str
    status: str
    is_terminal: bool
    device_generation: int
    # 馆员视角的下一步动作
    next_action: str
    # 卡点说明（含设备是否在线、回报是否迟到等）
    stuck_reason: str | None = None
    last_display: str | None = None
    last_report_generation: int | None = None
    device_online: bool | None = None
    events: list[JobEventOut] = []
    updated_at: datetime


class CabinetOut(BaseModel):
    cabinet_no: str
    current_item_no: str | None
    is_open: bool


class DeviceOut(BaseModel):
    cabinet_no: str
    online: bool
    drop_receipts: bool
    sim_generation: int
    sim_display: str | None
    server_generation: int
    server_display: str | None
    pending_commands: int
    held_receipts: int


class HeldReceiptOut(BaseModel):
    id: int
    cabinet_no: str
    generation: int
    displayed_item: str | None
    created_at: datetime

    model_config = {"from_attributes": True}
