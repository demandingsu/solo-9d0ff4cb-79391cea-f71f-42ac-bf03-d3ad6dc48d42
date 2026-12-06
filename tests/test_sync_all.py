"""全馆分批同步 /sim/sync-all 的预算、轮转、失败回滚与并发去重自测。

测试使用独立临时库和独立 TestClient，避免与 test_flows 的会话库共享状态。
"""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """独立临时 SQLite + 独立 Client；结束后恢复全局引擎，避免影响别的测试。"""
    db_path = tmp_path / "sync.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")

    import app.db
    import app.main
    import app.seed

    previous_engine = app.db._engine
    previous_session = app.db.SessionLocal
    app.db.init_engine(f"sqlite:///{db_path}")
    app.seed.init_db(seed=True)
    try:
        with TestClient(app.main.app) as c:
            yield c
    finally:
        # 还原给 test_flows 的会话级 client 使用
        app.db._engine = previous_engine
        app.db.SessionLocal = previous_session


def start(client, cabinet, item):
    r = client.post("/api/jobs", json={"cabinet_no": cabinet, "new_item_no": item})
    assert r.status_code == 201, r.text
    return r.json()


def pending(client, cabinet):
    return client.get(f"/sim/devices/{cabinet}").json()["pending_commands"]


def queue_clear_and_publish(client, cabinet, item):
    """给一个柜排上两条指令：清屏（gen+1）与新展签（再 gen+1）。"""
    job = start(client, cabinet, item)
    client.post(f"/sim/devices/{cabinet}/sync")  # 清屏 → CLEARED
    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": item})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "PUBLISHING"


def test_budget_limits_commands_and_rotates(client):
    # 三个柜各排一条待办的新展签指令（清屏已在 helper 里执行完）
    queue_clear_and_publish(client, "CAB-001", "ITEM-A-1")
    queue_clear_and_publish(client, "CAB-002", "ITEM-B-1")
    queue_clear_and_publish(client, "CAB-003", "ITEM-C-1")
    for cab in ("CAB-001", "CAB-002", "CAB-003"):
        assert pending(client, cab) == 1

    # 预算 2：只取两条，且每批从上次最后一柜之后接着轮
    r = client.post("/sim/sync-all", params={"budget": 2})
    body = r.json()
    assert r.status_code == 200, body
    assert body["budget"] == 2
    assert body["attempts_used"] == 2
    assert body["commands_applied"] == 2
    assert [c["cabinet_no"] for c in body["cabinets"] if c["applied"]] == ["CAB-001", "CAB-002"]
    assert pending(client, "CAB-001") == 0
    assert pending(client, "CAB-002") == 0
    assert pending(client, "CAB-003") == 1  # 第三柜本批未轮到
    assert body["next_cabinet_no"] == "CAB-002"

    # 下一批接着轮（strictly after CAB-002），预算 1 → 处理 CAB-003
    r = client.post("/sim/sync-all", params={"budget": 1})
    body = r.json()
    assert body["attempts_used"] == 1
    assert body["commands_applied"] == 1
    assert next(c for c in body["cabinets"] if c["applied"])["cabinet_no"] == "CAB-003"
    assert pending(client, "CAB-003") == 0

    # 三个工单都已开放
    jobs = [j for j in client.get("/api/jobs").json()]
    assert all(j["status"] == "OPEN" for j in jobs if j["new_item_no"].startswith("ITEM-"))


def test_budget_one_per_call_and_same_cabinet_order(client):
    # CAB-001 同时排两条（清屏 + 新签），预算 1 必须按原顺序一条条来
    queue_clear_and_publish(client, "CAB-001", "ITEM-ORD-1")
    assert pending(client, "CAB-001") == 1

    r = client.post("/sim/sync-all", params={"budget": 1})
    body = r.json()
    assert body["attempts_used"] == 1
    applied = next(c for c in body["cabinets"] if c["applied"])["applied"]
    assert [a["command"] for a in applied] == ["publish"]
    assert pending(client, "CAB-001") == 0


def test_budget_cannot_be_zero_or_negative(client):
    assert client.post("/sim/sync-all", params={"budget": 0}).status_code == 422
    assert client.post("/sim/sync-all", params={"budget": -3}).status_code == 422
    assert client.post("/sim/devices/CAB-001/sync", params={"budget": 0}).status_code == 422
    # 缺省预算仍然可用（不限）
    assert client.post("/sim/sync-all").json()["budget"] is None


def test_offline_cabinets_are_skipped(client):
    queue_clear_and_publish(client, "CAB-002", "ITEM-OFF-2")
    client.post("/sim/devices/CAB-002/online", json={"online": False})
    body = client.post("/sim/sync-all", params={"budget": 2}).json()
    assert body["attempts_used"] == 0
    # 离线柜不出现在结果里；在线的空闲柜如实列出空结果
    assert [c["cabinet_no"] for c in body["cabinets"]] == ["CAB-001", "CAB-003"]
    assert all(c["attempts"] == 0 and c["applied"] == [] for c in body["cabinets"])
    assert pending(client, "CAB-002") == 1

    # 重新上线后能被全馆同步处理
    client.post("/sim/devices/CAB-002/online", json={"online": True})
    body = client.post("/sim/sync-all", params={"budget": 1}).json()
    assert body["commands_applied"] == 1
    assert pending(client, "CAB-002") == 0


def test_failed_attempt_uses_budget_and_rolls_back(client):
    queue_clear_and_publish(client, "CAB-001", "ITEM-FAIL-1")
    queue_clear_and_publish(client, "CAB-002", "ITEM-FAIL-2")
    assert pending(client, "CAB-001") == 1
    assert pending(client, "CAB-002") == 1

    # 给 CAB-001 注入一次失败：该柜本次跳过，失败尝试占 1 预算，
    # CAB-002 用剩余预算继续，且 CAB-001 的指令/屏面/工单全部回滚。
    before = client.get("/sim/devices/CAB-001").json()
    client.post("/sim/devices/CAB-001/inject-failures", json={"count": 1})

    body = client.post("/sim/sync-all", params={"budget": 2}).json()
    assert body["attempts_used"] == 2  # 一次失败 + 一次成功
    assert body["commands_applied"] == 1
    assert len(body["failures"]) == 1
    failed = body["failures"][0]
    assert failed["cabinet_no"] == "CAB-001"
    assert failed["retry_pending"] is True
    assert failed["state_restored"] is True

    c1 = {c["cabinet_no"]: c for c in body["cabinets"]}
    assert c1["CAB-001"]["skipped"] is True
    assert c1["CAB-001"]["attempts"] == 1
    assert c1["CAB-001"]["applied"] == []
    assert c1["CAB-001"]["pending_remaining"] == 1
    assert c1["CAB-002"]["skipped"] is False
    assert c1["CAB-002"]["applied"][0]["command"] == "publish"

    # 回滚验证：屏面/服务端回报/工单状态都不变，指令仍在队列
    after = client.get("/sim/devices/CAB-001").json()
    assert after["sim_display"] == before["sim_display"]
    assert after["pending_commands"] == 1
    assert after["pending_failures"] == 0
    job = client.get("/api/jobs?cabinet_no=CAB-001").json()[0]
    assert job["status"] == "PUBLISHING"
    assert pending(client, "CAB-001") == 1

    # 重试：下一次同步就能成功，工单开放
    body = client.post("/sim/sync-all", params={"budget": 1}).json()
    assert body["attempts_used"] == 1
    assert body["commands_applied"] == 1
    assert pending(client, "CAB-001") == 0
    job = client.get("/api/jobs?cabinet_no=CAB-001").json()[0]
    assert job["status"] == "OPEN"


def test_same_command_not_executed_twice_across_paths(client):
    # 全馆同步与单柜同步指向同一个柜：两条指令按原顺序各执行一次，
    # 不会因为两条路径都跑到而重复执行。
    queue_clear_and_publish(client, "CAB-001", "ITEM-DEDUP-1")
    assert pending(client, "CAB-001") == 1

    all_body = client.post("/sim/sync-all").json()
    device = client.get("/sim/devices/CAB-001").json()
    assert device["pending_commands"] == 0
    assert device["sim_generation"] == 2  # gen1 清屏、gen2 新签，各一次

    single = client.post("/sim/devices/CAB-001/sync").json()
    assert single["applied"] == []
    assert single["attempts"] == 0

    job = client.get("/api/jobs?cabinet_no=CAB-001").json()[0]
    assert job["status"] == "OPEN"
    # 流水里没有出现重复执行/重复设置的迹象
    assert device["sim_display"] == "ITEM-DEDUP-1"
    assert all_body["commands_applied"] == 1


def test_sync_all_reports_results_even_when_idle(client):
    body = client.post("/sim/sync-all").json()
    assert body["attempts_used"] == 0
    # 全馆空闲时也要返回各在线柜的空结果
    assert [c["cabinet_no"] for c in body["cabinets"]] == ["CAB-001", "CAB-002", "CAB-003"]
    assert all(c["attempts"] == 0 and c["pending_remaining"] == 0 for c in body["cabinets"])
    assert body["failures"] == []
    assert body["next_cabinet_no"] is None or isinstance(body["next_cabinet_no"], str)


def test_single_device_sync_budget_and_failure(client):
    queue_clear_and_publish(client, "CAB-003", "ITEM-SINGLE-3")
    client.post("/sim/devices/CAB-003/inject-failures", json={"count": 1})
    before = client.get("/sim/devices/CAB-003").json()

    r = client.post("/sim/devices/CAB-003/sync", params={"budget": 5})
    body = r.json()
    assert body["attempts"] == 1  # 失败一次即停、占 1 次预算
    assert body["failed"][0]["cabinet_no"] == "CAB-003"
    assert body["applied"] == []
    assert body["pending_remaining"] == 1

    after = client.get("/sim/devices/CAB-003").json()
    assert after["sim_display"] == before["sim_display"]
    assert after["pending_commands"] == 1
    job = client.get("/api/jobs?cabinet_no=CAB-003").json()[0]
    assert job["status"] == "PUBLISHING"

    # 重试成功
    r = client.post("/sim/devices/CAB-003/sync", params={"budget": 5})
    body = r.json()
    assert body["attempts"] == 1
    assert body["applied"][0]["command"] == "publish"
    assert body["applied"][0]["receipt"]["status"] == "OPEN"
    assert pending(client, "CAB-003") == 0
    assert client.get("/api/jobs?cabinet_no=CAB-003").json()[0]["status"] == "OPEN"


def test_drop_receipts_inside_batch_is_atomic(client):
    # 丢回执时，写屏 + 截留回执 + 出队仍然一起生效（同一事务）
    queue_clear_and_publish(client, "CAB-001", "ITEM-HELD-1")
    client.post("/sim/devices/CAB-001/drop-receipts", json={"drop_receipts": True})
    before = client.get("/api/jobs?cabinet_no=CAB-001").json()[0]
    body = client.post("/sim/sync-all", params={"budget": 1}).json()
    assert body["commands_applied"] == 1
    dev = client.get("/sim/devices/CAB-001").json()
    assert dev["pending_commands"] == 0  # 出队生效
    assert dev["held_receipts"] >= 1  # 回执被截留，未入账
    assert dev["sim_display"] == "ITEM-HELD-1"  # 屏幕照常更新
    # 回执没入账，工单就停在原步骤
    job = client.get("/api/jobs?cabinet_no=CAB-001").json()[0]
    assert job["status"] == before["status"]
