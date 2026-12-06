"""ORM 模型：展柜、换展工单、设备、指令、事件、模拟器状态。"""
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Cabinet(Base):
    __tablename__ = "cabinets"

    cabinet_no: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 当前上柜实物号；换展中（展柜未开放）时为 None
    current_item_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_open: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    jobs: Mapped[list["Job"]] = relationship(back_populates="cabinet")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    cabinet_no: Mapped[str] = mapped_column(ForeignKey("cabinets.cabinet_no"), index=True)
    new_item_no: Mapped[str] = mapped_column(String(128), nullable=False)
    # CLEARING / CLEARED / REJECTED / PUBLISHING / OPEN / ABORTED
    status: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    is_terminal: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 本工单预期设备达到的指令代号
    device_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    cabinet: Mapped["Cabinet"] = relationship(back_populates="jobs")
    events: Mapped[list["JobEvent"]] = relationship(
        back_populates="job", order_by="JobEvent.id", cascade="all, delete-orphan"
    )


class JobEvent(Base):
    """工单流水：断线、卡步、迟到回报等都可在这里查到。"""

    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    job: Mapped["Job"] = relationship(back_populates="events")


class Device(Base):
    """服务端视角的电子纸标签（每个展柜一枚）。"""

    __tablename__ = "devices"

    cabinet_no: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 服务端已下发的最新指令代号
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 最近一次有效回报读到的显示内容；"" 表示空白
    displayed_item: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 最近一次回报携带的代号
    last_report_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class DeviceCommand(Base):
    """下发给电子纸的指令队列。"""

    __tablename__ = "device_commands"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cabinet_no: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    # clear / publish
    command: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # pending / delivered
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SimDevice(Base):
    """模拟器私有状态：真实电子纸“当前显示”、在线状态、丢回执开关。"""

    __tablename__ = "sim_devices"

    cabinet_no: Mapped[str] = mapped_column(String(64), primary_key=True)
    online: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    drop_receipts: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sim_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sim_display: Mapped[str | None] = mapped_column(String(128), nullable=True)


class SimHeldReceipt(Base):
    """被“丢掉”的回执先存这里，可稍后补发，用来制造迟到的旧回报。"""

    __tablename__ = "sim_held_receipts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cabinet_no: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    displayed_item: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SimSyncState(Base):
    """全馆同步的轮转游标：记下上一批最后处理到哪个柜，下一批从它之后接着轮。

    单独建表而不是给 sim_devices 加列，这样已存在的演示库无需迁移。
    """

    __tablename__ = "sim_sync_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    last_cabinet_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SimFault(Base):
    """故障注入：接下来的 N 次指令执行会故意失败并整体回滚，用于验证重试/跳过。"""

    __tablename__ = "sim_faults"

    cabinet_no: Mapped[str] = mapped_column(String(64), primary_key=True)
    pending_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
