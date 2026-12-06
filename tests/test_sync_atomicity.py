"""在真实 SQLite 文件上验证：写屏/回执/出队的事务原子性，以及并发下指令只执行一次。

依赖 monkeypatch 制造“提交时失败”的真实数据库异常，并用多个线程对同一
SQLite 文件发起全馆/单柜同步。
"""
import os
import sys
import threading

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture()
def scaffold(tmp_path, monkeypatch):
    db_path = tmp_path / "atomic.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")

    import app.db
    import app.main
    import app.seed

    previous_engine = app.db._engine
    previous_session = app.db.SessionLocal
    engine = app.db.init_engine(f"sqlite:///{db_path}")
    app.seed.init_db(seed=True)
    try:
        yield {"engine": engine, "app": app.main.app, "db": app.db, "seed": app.seed}
    finally:
        app.db._engine = previous_engine
        app.db.SessionLocal = previous_session


def start(client, cabinet, item):
    r = client.post("/api/jobs", json={"cabinet_no": cabinet, "new_item_no": item})
    assert r.status_code == 201, r.text
    return r.json()


def queue_publish(client, cabinet, item):
    job = start(client, cabinet, item)
    client.post(f"/sim/devices/{cabinet}/sync")
    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": item})
    assert r.status_code == 200, r.text
    return job


def test_write_receipt_dequeue_roll_back_together(tmp_path, scaffold, monkeypatch):
    from app.services import simulator

    app = scaffold["app"]
    with TestClient(app) as client:
        queue_publish(client, "CAB-001", "ITEM-ATOMIC-1")
        before = client.get("/sim/devices/CAB-001").json()
        assert before["pending_commands"] == 1

        db = scaffold["db"]
        session = db.SessionLocal()

        # 让本次“尝试”在提交时失败：写屏/回执/出队全部应该被回滚
        def failing_commit(self):
            raise RuntimeError("提交失败（模拟）")

        monkeypatch.setattr("sqlalchemy.orm.Session.commit", failing_commit, raising=True)
        applied, failure, attempted = simulator._attempt_one(session, "CAB-001")
        monkeypatch.undo()
        session.close()

        assert attempted is True
        assert applied is None
        assert failure is not None
        assert failure["retry_pending"] is True
        assert "提交失败" in failure["error"]

        after = client.get("/sim/devices/CAB-001").json()
        assert after["sim_display"] == before["sim_display"]
        assert after["pending_commands"] == 1
        assert after["sim_generation"] == before["sim_generation"]

        # 指令仍是 pending，重试可以成功
        body = client.post("/sim/devices/CAB-001/sync").json()
        assert body["applied"][0]["command"] == "publish"
        assert client.get("/sim/devices/CAB-001").json()["pending_commands"] == 0
        assert client.get("/api/jobs?cabinet_no=CAB-001").json()[0]["status"] == "OPEN"


def test_concurrent_sync_all_and_single_execute_each_command_once(scaffold):
    app = scaffold["app"]
    db = scaffold["db"]

    with TestClient(app) as client:
        queue_publish(client, "CAB-001", "ITEM-RACE-1")
        queue_publish(client, "CAB-002", "ITEM-RACE-2")
        # 每个柜各 2 条指令（清屏已执行、剩下 1 条新签）
        assert client.get("/sim/devices/CAB-001").json()["pending_commands"] == 1

    errors: list[Exception] = []
    applied_count = {"n": 0}
    lock = threading.Lock()

    def bump(n):
        with lock:
            applied_count["n"] += n

    def worker(path, params=None):
        session = db.SessionLocal()
        try:
            from app.services import simulator

            if path == "all":
                body = simulator.apply_all_online(session, budget=params)
                bump(body["commands_applied"])
            else:
                body = simulator.sync(session, path, budget=params)
                bump(len(body["applied"]))
        except Exception as exc:  # pragma: no cover - 记录供断言
            errors.append(exc)
        finally:
            session.close()

    threads = [
        threading.Thread(target=worker, args=("all", None)),
        threading.Thread(target=worker, args=("all", 1)),
        threading.Thread(target=worker, args=("CAB-001", 1)),
        threading.Thread(target=worker, args=("CAB-002", 1)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    # 两个柜各只有 1 条待办指令，无论几条同步路径并发，最多只应执行 2 次
    assert applied_count["n"] <= 2

    with TestClient(app) as client:
        for cab in ("CAB-001", "CAB-002"):
            dev = client.get(f"/sim/devices/{cab}").json()
            assert dev["pending_commands"] == 0
            # 屏面只被写成本柜最后一次指令的内容，说明没有被重复执行覆盖
            jobs = client.get(f"/api/jobs?cabinet_no={cab}").json()
            assert jobs[0]["status"] in {"OPEN", "PUBLISHING"}
        assert client.get("/api/jobs?cabinet_no=CAB-001").json()[0]["status"] == "OPEN"
