"""关键功能自测：状态机、错号退回、断线恢复、丢回执与迟到旧回报。"""


def start(client, cabinet="CAB-001", item="ITEM-NEW-009"):
    r = client.post("/api/jobs", json={"cabinet_no": cabinet, "new_item_no": item})
    assert r.status_code == 201, r.text
    return r.json()


def test_happy_path_full_flow(client):
    job = start(client, cabinet="CAB-002", item="ITEM-NEW-010")
    assert job["status"] == "CLEARING"
    assert job["stuck_reason"] is not None  # 尚未收到清屏回报，不能换件

    # 未读到空白前登记实物号应被拒绝（409）
    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": "ITEM-NEW-010"})
    assert r.status_code == 409

    # 设备同步：执行清屏并回报空白
    r = client.post(f"/sim/devices/{job['cabinet_no']}/sync")
    assert r.status_code == 200
    assert r.json()["applied"][0]["command"] == "clear"

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARED"
    assert g["last_display"] == ""

    # 实物号相符 → 下发新展签
    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": "ITEM-NEW-010"})
    assert r.status_code == 200
    assert r.json()["status"] == "PUBLISHING"

    # 设备显示新展签并回报 → 自动开放
    r = client.post(f"/sim/devices/{job['cabinet_no']}/sync")
    assert r.json()["applied"][0]["command"] == "publish"

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "OPEN"
    assert g["is_terminal"] is True

    cabs = {c["cabinet_no"]: c for c in client.get("/api/cabinets").json()}
    assert cabs["CAB-002"]["is_open"] is True
    assert cabs["CAB-002"]["current_item_no"] == "ITEM-NEW-010"


def test_wrong_item_rejected_and_label_stays_blank(client):
    job = start(client, cabinet="CAB-003", item="ITEM-NEW-011")
    client.post(f"/sim/devices/CAB-003/sync")

    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": "ITEM-WRONG-999"})
    body = r.json()
    assert body["status"] == "REJECTED"
    assert body["is_terminal"] is True
    # 展签仍留空、展柜不开放
    assert body["last_display"] == ""
    cabs = {c["cabinet_no"]: c for c in client.get("/api/cabinets").json()}
    assert cabs["CAB-003"]["is_open"] is False
    assert cabs["CAB-003"]["current_item_no"] is None
    assert any(e["event_type"] == "ITEM_REJECTED" for e in body["events"])

    # 退回后可以重新发起换展
    job2 = start(client, cabinet="CAB-003", item="ITEM-NEW-011")
    assert job2["status"] == "CLEARING"


def test_offline_then_recovery_resumes(client):
    job = start(client, cabinet="CAB-001", item="ITEM-NEW-001")
    # 断线：设备同步被拒绝，指令排队
    assert client.post("/sim/devices/CAB-001/online", json={"online": False}).status_code == 200
    r = client.post("/sim/devices/CAB-001/sync")
    assert r.json()["online"] is False
    assert r.json()["applied"] == []

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARING"
    assert "离线" in g["stuck_reason"]
    assert g["device_online"] is False

    # 恢复在线 → 同步成功，工单继续推进
    client.post("/sim/devices/CAB-001/online", json={"online": True})
    client.post("/sim/devices/CAB-001/sync")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARED"
    assert g["stuck_reason"] is None or "离线" not in (g["stuck_reason"] or "")

    # 完成后续流程
    client.post(f"/api/jobs/{job['job_id']}/register",
                json={"job_id": job["job_id"], "physical_item_no": "ITEM-NEW-001"})
    client.post("/sim/devices/CAB-001/sync")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "OPEN"


def test_dropped_receipts_then_late_old_report_does_not_advance(client):
    # 新柜号：用此前流程未占用的柜，直接新建一个柜用于本测试
    # （种子只有 3 个柜，本测试复用 CAB-001，但上一测试已结束工单）
    # 开丢回执 → 发起换展 → 同步：屏幕已清但回报被截留
    client.post("/sim/devices/CAB-001/drop-receipts", json={"drop_receipts": True})
    job = start(client, cabinet="CAB-001", item="ITEM-LATE-001")
    client.post("/sim/devices/CAB-001/sync")

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    # 回执丢了：服务端仍停在 CLEARING，但设备屏幕已经是空白
    assert g["status"] == "CLEARING"
    dev = client.get("/sim/devices/CAB-001").json()
    assert dev["sim_display"] == ""
    assert dev["held_receipts"] == 1

    # 补发截留的（此时仍是当前代号）→ 正常推进到 CLEARED
    client.post("/sim/devices/CAB-001/deliver-receipts")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARED"
    client.post("/sim/devices/CAB-001/drop-receipts", json={"drop_receipts": False})

    # 登记实物号 → gen+1 下发新展签（旧清屏回报代号现在已过期）
    client.post(f"/api/jobs/{job['job_id']}/register",
                json={"job_id": job["job_id"], "physical_item_no": "ITEM-LATE-001"})
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    pub_gen = g["device_generation"]
    assert g["status"] == "PUBLISHING"

    # 设备尚未同步新指令，按旧屏幕（空白，旧代号）重发 → 迟到旧回报
    r = client.post("/sim/devices/CAB-001/report-current")
    assert r.json()["stale"] is True
    assert r.json()["advanced"] is False
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "PUBLISHING"
    assert any(e["event_type"] == "STALE_REPORT" for e in g["events"])

    # 真正同步新展签并回报 → 才开放
    client.post("/sim/devices/CAB-001/sync")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "OPEN"
    assert g["device_generation"] == pub_gen


def test_concurrent_job_rejected_and_unknown_cabinet(client):
    job = start(client, cabinet="CAB-002", item="ITEM-NEW-020")
    r = client.post("/api/jobs", json={"cabinet_no": "CAB-002", "new_item_no": "ITEM-X"})
    assert r.status_code == 409
    r = client.post("/api/jobs", json={"cabinet_no": "NOPE", "new_item_no": "ITEM-X"})
    assert r.status_code == 404
    client.post(f"/api/jobs/{job['job_id']}/abort")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "ABORTED"
    assert g["is_terminal"] is True
