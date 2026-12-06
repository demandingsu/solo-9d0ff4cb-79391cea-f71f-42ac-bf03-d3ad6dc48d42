"""数据库引擎与会话工厂。"""
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from . import config


class Base(DeclarativeBase):
    pass


_engine = None
SessionLocal = None


def init_engine(database_url: str | None = None):
    """按给定 URL 初始化引擎；默认读配置。SQLite 需要关掉同线程检查。"""
    global _engine, SessionLocal
    url = database_url or config.DATABASE_URL
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    _engine = create_engine(url, connect_args=connect_args, future=True)
    SessionLocal = sessionmaker(bind=_engine, autoflush=False, future=True)
    return _engine


def get_engine():
    if _engine is None:
        init_engine()
    return _engine


def get_session():
    if SessionLocal is None:
        init_engine()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
