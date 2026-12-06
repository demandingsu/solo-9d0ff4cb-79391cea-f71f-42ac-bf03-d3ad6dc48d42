"""建表与演示种子数据。"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .db import Base, get_engine
from .models import Cabinet, Device, SimDevice
from .services import simulator


def init_db(seed: bool = True) -> None:
    engine = get_engine()
    Base.metadata.create_all(engine)
    if seed:
        from .db import SessionLocal

        db: Session = SessionLocal()
        try:
            existing = db.execute(select(Cabinet)).first()
            if existing is None:
                for cabinet_no, item_no in config.SEED_CABINETS:
                    db.add(Cabinet(cabinet_no=cabinet_no, current_item_no=item_no, is_open=True))
                    db.add(Device(cabinet_no=cabinet_no, generation=0, displayed_item=item_no))
                    sim = simulator.ensure_sim_device(db, cabinet_no)
                    sim.sim_display = item_no
                db.commit()
        finally:
            db.close()
