"""电子纸标签模拟器。

能力：
- 设备离线/上线：离线时拒绝拉取指令（模拟断线，指令在服务端排队）；
- 丢回执：指令照常执行、屏幕照常更新，但回报被截留进 held 队列；
- 补发回执：把截留的旧回报送出，验证服务端的“迟到旧回报不推进”规则；
- 同步：在线设备拉取排队指令，逐条执行并回报；
- 全馆同步：可选预算，在线且有待办的展柜轮流处理，同柜按指令原顺序刷屏；
  失败的那次尝试也占预算，该指令保留待重试，屏面/工单回滚到尝试前状态，
  本次同步跳过该柜，用剩余预算继续处理其他柜。

一致性要点：
- 一次尝试 = 写屏 + 回执入账/截留 + 指令出队，在同一个数据库事务里提交；
  任何一步出错都整体回滚；
- 出队用带 ``status == pending`` 条件的原子 UPDATE，单柜同步与全馆同步并发时，
  同一条指令只会被执行一次（另外还有进程内按柜互斥锁）；
- 轮转游标落在 ``sim_sync_state``，下一批从上一批最后处理到的柜之后接着轮。
"""
import threading

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..models import (
    Device,
    DeviceCommand,
    SimDevice,
    SimFault,
    SimHeldReceipt,
    SimSyncState,
    utcnow,
)
from . import jobs

# 进程内互斥：Dockerfile 为单 worker，这两把锁足以让同进程内的
# /sim/devices/{柜}/sync 与 /sim/sync-all 串行执行，避免同一条指令被取两次。
_lock_guard = threading.Lock()
_cabinet_locks: dict[str, threading.RLock] = {}
_scheduler_lock = threading.RLock()


def _cabinet_lock(cabinet_no: str) -> threading.RLock:
    with _lock_guard:
        lock = _cabinet_locks.get(cabinet_no)
        if lock is None:
            lock = threading.RLock()
            _cabinet_locks[cabinet_no] = lock
        return lock


def ensure_sim_device(db: Session, cabinet_no: str) -> SimDevice:
    sim = db.get(SimDevice, cabinet_no)
    if sim is None:
        sim = SimDevice(cabinet_no=cabinet_no, online=True, drop_receipts=False,
                        sim_generation=0, sim_display=None)
        db.add(sim)
        db.flush()
    return sim


def _hold_or_report(db: Session, sim: SimDevice, generation: int, display: str | None) -> dict:
    if sim.drop_receipts:
        db.add(SimHeldReceipt(cabinet_no=sim.cabinet_no, generation=generation,
                              displayed_item=display))
        return {"receipt": "held", "generation": generation}
    # 不提交：由本次“尝试”连同写屏、出队一起提交，失败时一并回滚
    return jobs.ingest_report(db, sim.cabinet_no, generation, display, commit=False)


def _next_pending(db: Session, cabinet_no: str) -> DeviceCommand | None:
    stmt = (
        select(DeviceCommand)
        .where(DeviceCommand.cabinet_no == cabinet_no, DeviceCommand.status == "pending")
        .order_by(DeviceCommand.id)
    )
    return db.execute(stmt).scalars().first()


def _pending_count(db: Session, cabinet_no: str) -> int:
    return int(
        db.execute(
            select(func.count(DeviceCommand.id)).where(
                DeviceCommand.cabinet_no == cabinet_no,
                DeviceCommand.status == "pending",
            )
        ).scalar_one()
    )


def _claim(db: Session, command_id: int) -> bool:
    """原子出队：只有仍为 pending 的那一条才会被本次尝试取走。"""
    result = db.execute(
        update(DeviceCommand)
        .where(DeviceCommand.id == command_id, DeviceCommand.status == "pending")
        .values(status="delivered", delivered_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


class SimulatedExecutionError(RuntimeError):
    """故障注入触发的“设备执行失败”，在事务提交前抛出以验证整体回滚。"""


def _fault_armed(db: Session, cabinet_no: str) -> bool:
    fault = db.get(SimFault, cabinet_no)
    return fault is not None and fault.pending_failures > 0


def _consume_fault(db: Session, cabinet_no: str) -> None:
    """故障注入：尝试失败并回滚后再消耗次数，确保计数本身不被本次回滚抹掉。"""
    fault = db.get(SimFault, cabinet_no)
    if fault is not None and fault.pending_failures > 0:
        fault.pending_failures -= 1
        db.commit()


def _failure(cabinet_no: str, data: dict, error: str) -> dict:
    return {
        "cabinet_no": cabinet_no,
        "command_id": data["command_id"],
        "generation": data["generation"],
        "command": data["command"],
        "error": error,
        "retry_pending": True,
        "state_restored": True,
    }


def _attempt_one(db: Session, cabinet_no: str) -> tuple[dict | None, dict | None, bool]:
    """在当前柜上尝试执行一条指令。

    返回 ``(applied, failure, attempted)``：
    - ``attempted`` 表示确实发起了一次执行尝试（成功或失败都算，占预算）；
      排队已空、柜已离线或指令被并发路径取走时为 False（不占预算）。
    """
    sim = db.get(SimDevice, cabinet_no)
    if sim is None or not sim.online:
        return None, None, False

    cmd = _next_pending(db, cabinet_no)
    if cmd is None:
        return None, None, False

    # 先把回滚后可安全引用的字段取出来，避免 ORM 对象过期后再读
    data = {
        "command_id": cmd.id,
        "generation": cmd.generation,
        "command": cmd.command,
    }
    display = "" if cmd.command == "clear" else (cmd.payload or "")

    if not _claim(db, data["command_id"]):
        # 并发路径（例如单柜同步）已经取走这条指令，本次不重复执行、不占预算
        db.rollback()
        return None, None, False

    armed = _fault_armed(db, cabinet_no)
    try:
        if armed:
            # 故障注入：模拟设备执行到一半失败。先不做任何业务写入，
            # 回滚后屏面/工单/指令都停在尝试前状态，指令仍为 pending。
            raise SimulatedExecutionError("注入的模拟执行失败")
        sim = db.get(SimDevice, cabinet_no)
        sim.sim_generation = data["generation"]
        sim.sim_display = display
        receipt = _hold_or_report(db, sim, data["generation"], display)
        # 写屏 + 回执入账/截留 + 指令出队一起生效
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 任何执行错误都整体回滚
        db.rollback()
        if armed:
            # 回滚完成后再消耗故障计数，确保计数本身不被本次回滚抹掉
            _consume_fault(db, cabinet_no)
        return None, _failure(cabinet_no, data, f"{type(exc).__name__}: {exc}"), True

    return {
        "command_id": data["command_id"],
        "generation": data["generation"],
        "command": data["command"],
        "display": display,
        "receipt": receipt,
    }, None, True


def sync(db: Session, cabinet_no: str, budget: int | None = None) -> dict:
    """单柜“联网同步”：拉取排队指令、逐条执行并回报。

    单柜同步也支持预算（默认不限）；同一柜内严格按指令原顺序执行。
    某条指令执行失败时保留待重试，屏面/工单回滚，并停止本次单柜同步。

    与全馆同步共用 ``_scheduler_lock``：两者在同一进程内完全串行，
    外加出队时的原子条件更新，保证同一条指令只被执行一次。
    """
    if budget is not None and budget < 1:
        raise ValueError("budget 必须是正整数")

    with _scheduler_lock, _cabinet_lock(cabinet_no):
        sim = ensure_sim_device(db, cabinet_no)
        if not sim.online:
            return {"cabinet_no": cabinet_no, "online": False, "applied": [],
                    "failed": [], "attempts": 0,
                    "pending_remaining": _pending_count(db, cabinet_no),
                    "note": "设备离线，未拉取指令"}

        applied: list[dict] = []
        failed: list[dict] = []
        attempts = 0
        remaining = budget

        while remaining is None or remaining > 0:
            ok, failure, attempted = _attempt_one(db, cabinet_no)
            if not attempted:
                break
            attempts += 1
            if remaining is not None:
                remaining -= 1
            if ok is not None:
                applied.append(ok)
                continue
            if failure is not None:
                failed.append(failure)
            # 单柜同步遇到失败：保留指令，停止本轮，等待下次重试
            break

        return {
            "cabinet_no": cabinet_no,
            "online": True,
            "applied": applied,
            "failed": failed,
            "attempts": attempts,
            "pending_remaining": _pending_count(db, cabinet_no),
        }


def _get_sync_state(db: Session) -> SimSyncState:
    state = db.get(SimSyncState, 1)
    if state is None:
        state = SimSyncState(id=1, last_cabinet_no=None)
        db.add(state)
        db.flush()
    return state


def _rotation_start(candidates: list[str], cursor: str | None) -> int:
    """轮转起点：严格排在上一批最后处理到的柜之后，末尾则回到开头。"""
    if cursor is None:
        return 0
    for i, cabinet_no in enumerate(candidates):
        if cabinet_no > cursor:
            return i
    return 0


def _set_cursor(db: Session, cabinet_no: str) -> None:
    state = _get_sync_state(db)
    state.last_cabinet_no = cabinet_no
    db.commit()


def apply_all_online(db: Session, budget: int | None = None) -> dict:
    """全馆同步：在线且有待办指令的柜轮流处理，每轮每柜至多尝试一条。

    - ``budget`` 为 None 表示不限；否则单次调用的“执行尝试次数”和由此取出的
      指令数都不超过它（失败尝试同样计数）；
    - 某柜一条指令失败后，本批跳过该柜，剩余预算继续给其他柜；
    - 下一批从上一批最后处理到的那只柜之后接着轮。
    """
    if budget is not None and budget < 1:
        raise ValueError("budget 必须是正整数")

    with _scheduler_lock:
        sims = list(
            db.execute(
                select(SimDevice).where(SimDevice.online == True).order_by(SimDevice.cabinet_no)  # noqa: E712
            ).scalars()
        )
        online_cabinets = [s.cabinet_no for s in sims]
        candidates = [cab for cab in online_cabinets if _pending_count(db, cab) > 0]
        # 返回“各柜”的结果：所有在线柜都列出来，没待办的各自为空结果
        results: dict[str, dict] = {
            cab: {
                "cabinet_no": cab,
                "online": True,
                "attempts": 0,
                "applied": [],
                "failed": [],
                "pending_remaining": _pending_count(db, cab),
                "skipped": False,
            }
            for cab in online_cabinets
        }
        failures: list[dict] = []
        commands_applied = 0
        attempts_used = 0

        state = _get_sync_state(db)
        cursor = state.last_cabinet_no
        active = list(candidates)
        idx = _rotation_start(candidates, cursor)
        remaining = budget
        last_processed: str | None = None

        while active and (remaining is None or remaining > 0):
            if idx >= len(active):
                idx = 0
            cabinet_no = active[idx]

            with _cabinet_lock(cabinet_no):
                # 在柜锁内重查：单柜同步/其他批次可能已把队列取空或把柜断线
                online = db.get(SimDevice, cabinet_no)
                if online is None or not online.online:
                    active.pop(idx)
                    continue
                if _pending_count(db, cabinet_no) == 0:
                    active.pop(idx)
                    continue
                ok, failure, attempted = _attempt_one(db, cabinet_no)

            if not attempted:
                # 队列已空 / 离线 / 指令已被并发路径取走：本柜退出本批轮转，不占预算
                active.pop(idx)
                continue

            attempts_used += 1
            remaining = None if remaining is None else remaining - 1
            last_processed = cabinet_no
            entry = results[cabinet_no]
            entry["attempts"] += 1

            if ok is not None:
                entry["applied"].append(ok)
                commands_applied += 1
                # 成功处理过的柜移到队尾，下一轮从后面的柜接着处理；
                # 这样“下一批接着轮”不依赖柜号字典序，也不受本批顺序影响。
                if active[idx] == cabinet_no:
                    active.pop(idx)
                active.append(cabinet_no)
                if idx >= len(active):
                    idx = 0
                continue

            # 失败：本批跳过该柜，指令保留待重试，剩余预算转给其他柜
            if failure is not None:
                entry["failed"].append(failure)
                failures.append(failure)
            entry["skipped"] = True
            active.pop(idx)
            if idx >= len(active):
                idx = 0

        # 下一批起点：本批最后处理到的那只柜（成功或失败一律算，严格在其后接着轮）
        if last_processed is not None:
            _set_cursor(db, last_processed)

        # 收尾统计各柜仍排队的指令数
        for cab, entry in results.items():
            entry["pending_remaining"] = _pending_count(db, cab)

        state = db.get(SimSyncState, 1)
        return {
            "budget": budget,
            "attempts_used": attempts_used,
            "commands_applied": commands_applied,
            "cabinets": [results[cab] for cab in sorted(results)],
            "failures": failures,
            "next_cabinet_no": state.last_cabinet_no if state else None,
        }


def inject_faults(db: Session, cabinet_no: str, count: int) -> SimFault:
    """预置接下来 count 次指令执行失败（用于 /docs 演示失败回滚与预算占用）。"""
    fault = db.get(SimFault, cabinet_no)
    if fault is None:
        fault = SimFault(cabinet_no=cabinet_no, pending_failures=0)
        db.add(fault)
    fault.pending_failures += count
    db.commit()
    db.refresh(fault)
    return fault


def report_current(db: Session, cabinet_no: str) -> dict:
    """设备按当前屏幕状态重新回报一次（断线恢复后的重发场景）。"""
    sim = ensure_sim_device(db, cabinet_no)
    if not sim.online:
        return {"cabinet_no": cabinet_no, "online": False, "note": "设备离线，无法回报"}
    return jobs.ingest_report(db, cabinet_no, sim.sim_generation, sim.sim_display)


def deliver_held(db: Session, cabinet_no: str) -> list[dict]:
    """补发全部截留回执（按截留先后），用于制造迟到的旧回报。"""
    ensure_sim_device(db, cabinet_no)
    stmt = (
        select(SimHeldReceipt)
        .where(SimHeldReceipt.cabinet_no == cabinet_no)
        .order_by(SimHeldReceipt.id)
    )
    held = list(db.execute(stmt).scalars())
    results = []
    for h in held:
        results.append(jobs.ingest_report(db, cabinet_no, h.generation, h.displayed_item))
        db.delete(h)
    db.commit()
    return results


def discard_held(db: Session, cabinet_no: str) -> int:
    stmt = select(SimHeldReceipt).where(SimHeldReceipt.cabinet_no == cabinet_no)
    held = list(db.execute(stmt).scalars())
    for h in held:
        db.delete(h)
    db.commit()
    return len(held)


def device_view(db: Session, cabinet_no: str) -> dict:
    sim = ensure_sim_device(db, cabinet_no)
    device = db.get(Device, cabinet_no)
    pending = db.execute(
        select(DeviceCommand).where(
            DeviceCommand.cabinet_no == cabinet_no, DeviceCommand.status == "pending"
        )
    ).scalars().all()
    held = db.execute(
        select(SimHeldReceipt).where(SimHeldReceipt.cabinet_no == cabinet_no)
    ).scalars().all()
    fault = db.get(SimFault, cabinet_no)
    return {
        "cabinet_no": cabinet_no,
        "online": sim.online,
        "drop_receipts": sim.drop_receipts,
        "sim_generation": sim.sim_generation,
        "sim_display": sim.sim_display,
        "server_generation": device.generation if device else 0,
        "server_display": device.displayed_item if device else None,
        "pending_commands": len(pending),
        "held_receipts": len(held),
        "pending_failures": fault.pending_failures if fault else 0,
    }
