import os
import sys

import pytest
from fastapi.testclient import TestClient

# 测试使用独立临时 SQLite，避免污染演示库
TEST_DB = os.path.join(os.path.dirname(__file__), ".test_museum.db")
os.environ["DB_PATH"] = TEST_DB
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB}"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.db import init_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import init_db  # noqa: E402


@pytest.fixture(scope="session")
def client():
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    init_engine(f"sqlite:///{TEST_DB}")
    init_db(seed=True)
    with TestClient(app) as c:
        yield c
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
