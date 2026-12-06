"""馆员换展流程 API。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import Cabinet, Job
from ..schemas import CabinetOut, JobOut, RegisterRequest, StartRequest
from ..services import jobs as job_service
from ..services import simulator

router = APIRouter(prefix="/api", tags=["换展流程"])


@router.post("/jobs", response_model=JobOut, status_code=201, summary="发起换展：先清屏，读回空白后才准换件")
def start_job(body: StartRequest, db: Session = Depends(get_session)):
    try:
        job = job_service.start_job(db, body.cabinet_no, body.new_item_no)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return job_service.serialize_job(db, job)


@router.get("/jobs/{job_id}", response_model=JobOut, summary="查询工单当前步骤、卡点原因与完整流水")
def get_job(job_id: str, db: Session = Depends(get_session)):
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    # 查询即尝试对账：设备若已回报过（含模拟器补送），这里会推进到应到的步骤
    return job_service.serialize_job(db, job)


@router.post("/jobs/{job_id}/register", response_model=JobOut,
             summary="登记上柜实物号：错号退回且展签留空，对号才发新展签")
def register_item(job_id: str, body: RegisterRequest, db: Session = Depends(get_session)):
    if body.job_id != job_id:
        raise HTTPException(status_code=400, detail="路径与请求体中的 job_id 不一致")
    try:
        job = job_service.register_item(db, job_id, body.physical_item_no)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return job_service.serialize_job(db, job)


@router.post("/jobs/{job_id}/abort", response_model=JobOut, summary="放弃工单（展柜保持停用）")
def abort_job(job_id: str, db: Session = Depends(get_session)):
    try:
        job = job_service.abort_job(db, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return job_service.serialize_job(db, job)


@router.get("/cabinets", response_model=list[CabinetOut], summary="展柜与开放状态")
def list_cabinets(db: Session = Depends(get_session)):
    return list(db.execute(select(Cabinet).order_by(Cabinet.cabinet_no)).scalars())


@router.get("/jobs", response_model=list[JobOut], summary="全部工单（可按柜号过滤）")
def list_jobs(cabinet_no: str | None = None, db: Session = Depends(get_session)):
    stmt = select(Job).order_by(Job.created_at.desc())
    if cabinet_no:
        stmt = stmt.where(Job.cabinet_no == cabinet_no)
    out = []
    for job in db.execute(stmt).scalars():
        # 顺带确保模拟器设备行存在
        simulator.ensure_sim_device(db, job.cabinet_no)
        out.append(job_service.serialize_job(db, job))
    db.commit()
    return out
