"""电子纸标签模拟器 API：断线、丢回执、迟到补发、全馆分批同步。"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import Cabinet, SimDevice, SimHeldReceipt, SimSyncState
from ..schemas import (
    DeviceOut,
    FaultRequest,
    HeldReceiptOut,
    SyncAllOut,
    SyncResultOut,
)
from ..services import simulator

router = APIRouter(prefix="/sim", tags=["电子纸模拟器"])


class OnlineBody(BaseModel):
    online: bool


class DropBody(BaseModel):
    drop_receipts: bool


def _must_exist(db: Session, cabinet_no: str) -> None:
    if db.get(Cabinet, cabinet_no) is None:
        raise HTTPException(status_code=404, detail=f"展柜 {cabinet_no} 不存在")


@router.get("/devices", response_model=list[DeviceOut], summary="全部模拟设备状态")
def list_devices(db: Session = Depends(get_session)):
    for cabinet_no in db.execute(select(Cabinet.cabinet_no)).scalars():
        simulator.ensure_sim_device(db, cabinet_no)
    db.commit()
    sims = list(db.execute(select(SimDevice).order_by(SimDevice.cabinet_no)).scalars())
    return [simulator.device_view(db, s.cabinet_no) for s in sims]


@router.get("/devices/{cabinet_no}", response_model=DeviceOut, summary="单个设备状态（含排队指令/截留回执数）")
def get_device(cabinet_no: str, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    simulator.ensure_sim_device(db, cabinet_no)
    db.commit()
    return simulator.device_view(db, cabinet_no)


@router.post("/devices/{cabinet_no}/online", response_model=DeviceOut, summary="设置设备在线/离线（断线模拟）")
def set_online(cabinet_no: str, body: OnlineBody, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    sim = simulator.ensure_sim_device(db, cabinet_no)
    sim.online = body.online
    db.commit()
    return simulator.device_view(db, cabinet_no)


@router.post("/devices/{cabinet_no}/drop-receipts", response_model=DeviceOut,
             summary="开关丢回执（指令照执行、屏幕照更新，回报被截留）")
def set_drop(cabinet_no: str, body: DropBody, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    sim = simulator.ensure_sim_device(db, cabinet_no)
    sim.drop_receipts = body.drop_receipts
    db.commit()
    return simulator.device_view(db, cabinet_no)


@router.post("/devices/{cabinet_no}/sync", response_model=SyncResultOut,
             summary="设备联网同步：拉取排队指令、逐条执行并回报（离线则拒绝；可选预算）")
def sync_device(
    cabinet_no: str,
    budget: int | None = Query(None, ge=1, description="本次最多执行/取出多少条指令；缺省不限"),
    db: Session = Depends(get_session),
):
    _must_exist(db, cabinet_no)
    return simulator.sync(db, cabinet_no, budget=budget)


@router.post("/devices/{cabinet_no}/report-current",
             summary="设备按当前屏幕状态重新回报（模拟恢复后的重发）")
def report_current(cabinet_no: str, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    return simulator.report_current(db, cabinet_no)


@router.post("/sync-all", response_model=SyncAllOut,
             summary="全馆分批同步：在线且有待办的柜轮流处理，可选正整数预算")
def sync_all(
    budget: int | None = Query(None, ge=1, description="本次最多执行/取出多少条指令（失败尝试也计数）；缺省不限"),
    db: Session = Depends(get_session),
):
    return simulator.apply_all_online(db, budget=budget)


@router.post("/sync-all/reset-cursor", summary="重置全馆同步的轮转游标（下一次从头开始轮）")
def reset_cursor(db: Session = Depends(get_session)):
    state = db.get(SimSyncState, 1)
    if state is not None:
        state.last_cabinet_no = None
        db.commit()
    return {"next_cabinet_no": None}


@router.get("/devices/{cabinet_no}/held", response_model=list[HeldReceiptOut],
           summary="查看被截留的回执")
def list_held(cabinet_no: str, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    return list(
        db.execute(
            select(SimHeldReceipt)
            .where(SimHeldReceipt.cabinet_no == cabinet_no)
            .order_by(SimHeldReceipt.id)
        ).scalars()
    )


@router.post("/devices/{cabinet_no}/deliver-receipts",
             summary="补发截留回执（制造迟到的旧回报，验证旧回报不能推进当前换展）")
def deliver_held(cabinet_no: str, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    results = simulator.deliver_held(db, cabinet_no)
    return {"cabinet_no": cabinet_no, "delivered": results}


@router.post("/devices/{cabinet_no}/discard-held", summary="丢弃截留回执")
def discard_held(cabinet_no: str, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    n = simulator.discard_held(db, cabinet_no)
    return {"cabinet_no": cabinet_no, "discarded": n}


@router.post("/devices/{cabinet_no}/inject-failures", response_model=DeviceOut,
             summary="故障注入：接下来 N 次指令执行失败并整体回滚，指令留待重试")
def inject_failures(cabinet_no: str, body: FaultRequest, db: Session = Depends(get_session)):
    _must_exist(db, cabinet_no)
    simulator.ensure_sim_device(db, cabinet_no)
    simulator.inject_faults(db, cabinet_no, body.count)
    return simulator.device_view(db, cabinet_no)
