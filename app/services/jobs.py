"""换展工单状态机与电子纸回报对账。

状态流转：
  CLEARING --清屏回报为空白--> CLEARED --实物号相符并下发新签--> PUBLISHING
      --新签回报与展品号相符--> OPEN
  CLEARED --实物号不符--> REJECTED（终态，展签保持空白，展柜不开放）
  任意非终态 --馆员放弃--> ABORTED（终态）

防迟到旧回报：每个工单记录期望的设备代号 device_generation，
回报代号小于该值一律视为 STALE_REPORT，只记流水、绝不推进状态。
"""
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Cabinet, Device, DeviceCommand, Job, JobEvent, SimDevice, utcnow

TERMINAL_STATUSES = {"OPEN", "REJECTED", "ABORTED"}

# 状态对应的下一步提示
NEXT_ACTION = {
    "CLEARING": "等待电子纸清屏并回报空白；可在 /sim 让设备拉取指令并回报",
    "CLEARED": "馆员核对实物号后调用 /api/jobs/{job_id}/register 登记",
    "REJECTED": "实物号不符已退回，展签保持空白；可重新发起换展",
    "PUBLISHING": "等待电子纸显示新展签并回报；读回正确展品号后自动开放",
    "OPEN": "换展完成，展柜已开放",
    "ABORTED": "工单已放弃，展柜保持停用",
}


def _log(db: Session, job: Job, event_type: str, detail: str | None = None) -> JobEvent:
    evt = JobEvent(job_id=job.id, event_type=event_type, detail=detail)
    db.add(evt)
    return evt


def _active_job(db: Session, cabinet_no: str) -> Job | None:
    stmt = (
        select(Job)
        .where(Job.cabinet_no == cabinet_no, Job.is_terminal == False)  # noqa: E712
        .order_by(Job.created_at.desc())
    )
    return db.execute(stmt).scalars().first()


def start_job(db: Session, cabinet_no: str, new_item_no: str) -> Job:
    cabinet = db.get(Cabinet, cabinet_no)
    if cabinet is None:
        raise LookupError(f"展柜 {cabinet_no} 不存在")
    active = _active_job(db, cabinet_no)
    if active is not None:
        raise RuntimeError(f"展柜 {cabinet_no} 已有进行中的工单 {active.id}（状态 {active.status}）")

    device = db.get(Device, cabinet_no)
    if device is None:
        device = Device(cabinet_no=cabinet_no, generation=0)
        db.add(device)
        db.flush()
    new_generation = device.generation + 1
    device.generation = new_generation

    job = Job(
        id=str(uuid.uuid4()),
        cabinet_no=cabinet_no,
        new_item_no=new_item_no,
        status="CLEARING",
        is_terminal=False,
        device_generation=new_generation,
    )
    db.add(job)
    db.flush()
    _log(db, job, "JOB_CREATED", f"目标展品号 {new_item_no}，下发清屏指令 gen={new_generation}")

    db.add(
        DeviceCommand(
            cabinet_no=cabinet_no,
            generation=new_generation,
            command="clear",
            payload="",
            job_id=job.id,
        )
    )
    # 换展期间展柜停用、实物号暂撤
    cabinet.is_open = False
    cabinet.current_item_no = None
    db.commit()
    db.refresh(job)
    return job


def register_item(db: Session, job_id: str, physical_item_no: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise LookupError("工单不存在")
    if job.is_terminal:
        raise RuntimeError(f"工单已结束（{job.status}），不能登记实物号")
    if job.status != "CLEARED":
        raise RuntimeError(f"当前状态 {job.status} 不允许登记实物号（须先读到清屏后的空白）")

    if physical_item_no != job.new_item_no:
        job.status = "REJECTED"
        job.is_terminal = True
        _log(
            db,
            job,
            "ITEM_REJECTED",
            f"实物号 {physical_item_no} 与登记展品号 {job.new_item_no} 不符，退回；展签保持空白、展柜不开放",
        )
        db.commit()
        db.refresh(job)
        return job

    device = db.get(Device, job.cabinet_no)
    new_generation = (device.generation or 0) + 1
    device.generation = new_generation
    job.device_generation = new_generation
    job.status = "PUBLISHING"
    _log(db, job, "ITEM_REGISTERED", f"实物号 {physical_item_no} 相符，下发新展签 gen={new_generation}")
    db.add(
        DeviceCommand(
            cabinet_no=job.cabinet_no,
            generation=new_generation,
            command="publish",
            payload=job.new_item_no,
            job_id=job.id,
        )
    )
    db.commit()
    db.refresh(job)
    return job


def abort_job(db: Session, job_id: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise LookupError("工单不存在")
    if job.is_terminal:
        raise RuntimeError(f"工单已结束（{job.status}）")
    job.status = "ABORTED"
    job.is_terminal = True
    _log(db, job, "JOB_ABORTED", "馆员放弃本工单，展柜保持停用")
    db.commit()
    db.refresh(job)
    return job


def ingest_report(
    db: Session,
    cabinet_no: str,
    generation: int,
    displayed_item: str | None,
    *,
    commit: bool = True,
) -> dict:
    """接收电子纸回报（设备主动上报或模拟器补送），按代号对账。

    ``commit=False`` 供模拟器在“写屏 + 回执 + 出队”同一事务里调用，由调用方
    统一提交或回滚；其余调用保持原有“立即提交”的行为。
    """
    device = db.get(Device, cabinet_no)
    if device is None:
        device = Device(cabinet_no=cabinet_no, generation=0)
        db.add(device)
        db.flush()
    device.last_report_generation = generation
    device.displayed_item = displayed_item
    device.updated_at = utcnow()

    job = _active_job(db, cabinet_no)
    result = {"advanced": False, "stale": False, "status": job.status if job else None}

    if job is None:
        if commit:
            db.commit()
        result["detail"] = "当前无进行中工单，仅更新设备最后回报"
        return result

    if generation < job.device_generation:
        # 迟到的旧回报：只记流水，不推进任何状态
        _log(
            db,
            job,
            "STALE_REPORT",
            f"收到旧代号 gen={generation} 回报（当前期望 gen={job.device_generation}），忽略不推进",
        )
        result["stale"] = True
        if commit:
            db.commit()
        return result

    if generation > job.device_generation:
        _log(db, job, "UNKNOWN_REPORT", f"收到未知代号 gen={generation}，忽略")
        if commit:
            db.commit()
        return result

    # 代号与当前工单一致，按所处步骤核对读回内容
    if job.status == "CLEARING":
        if displayed_item == "" or displayed_item is None:
            job.status = "CLEARED"
            _log(db, job, "CLEAR_CONFIRMED", f"读回空白（gen={generation}），允许挪件/登记实物号")
            result["advanced"] = True
        else:
            _log(db, job, "CONFLICT", f"清屏步骤读回非空白：{displayed_item!r}，不允许换件")
    elif job.status == "PUBLISHING":
        if displayed_item == job.new_item_no:
            job.status = "OPEN"
            job.is_terminal = True
            cabinet = db.get(Cabinet, job.cabinet_no)
            cabinet.is_open = True
            cabinet.current_item_no = job.new_item_no
            _log(db, job, "OPEN_CONFIRMED", f"读回展品号 {displayed_item} 正确，展柜开放")
            result["advanced"] = True
        else:
            _log(db, job, "CONFLICT", f"新展签读回 {displayed_item!r}，应为 {job.new_item_no!r}，暂不开放")

    if commit:
        db.commit()
        db.refresh(job)
    result["status"] = job.status
    return result


def stuck_reason(db: Session, job: Job) -> str | None:
    if job.is_terminal:
        return None
    sim = db.get(SimDevice, job.cabinet_no)
    device = db.get(Device, job.cabinet_no)
    online = sim.online if sim else None
    last_gen = device.last_report_generation if device else None

    if online is False:
        return f"电子纸离线：{NEXT_ACTION[job.status]}（恢复在线后可继续）"
    if last_gen is None or last_gen < job.device_generation:
        return f"尚未收到 gen={job.device_generation} 的回报（最近回报 gen={last_gen}）"
    if last_gen > job.device_generation:
        return "回报代号异常，请查看工单流水"
    # 代号已到但内容不符（CONFLICT 已写流水）
    return f"回报内容与当前步骤不符，请查看工单流水；{NEXT_ACTION[job.status]}"


def serialize_job(db: Session, job: Job) -> dict:
    device = db.get(Device, job.cabinet_no)
    sim = db.get(SimDevice, job.cabinet_no)
    return {
        "job_id": job.id,
        "cabinet_no": job.cabinet_no,
        "new_item_no": job.new_item_no,
        "status": job.status,
        "is_terminal": job.is_terminal,
        "device_generation": job.device_generation,
        "next_action": NEXT_ACTION[job.status],
        "stuck_reason": stuck_reason(db, job),
        "last_display": device.displayed_item if device else None,
        "last_report_generation": device.last_report_generation if device else None,
        "device_online": sim.online if sim else None,
        "events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "detail": e.detail,
                "at": e.at,
            }
            for e in sorted(job.events, key=lambda x: x.id)
        ],
        "updated_at": job.updated_at,
    }
