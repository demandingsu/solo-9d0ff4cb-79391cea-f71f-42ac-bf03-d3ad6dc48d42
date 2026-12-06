"""端到端冒烟演示：对运行中的真实 HTTP 服务打一遍完整换展流程。

用法：python tests/smoke_demo.py [base_url]
场景：CAB-001 正常换展（含中途断线恢复）；CAB-002 错号退回；CAB-003 丢回执+迟到旧回报。
"""
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"


def step(title):
    print(f"\n=== {title} ===")


def main():
    c = httpx.Client(base_url=BASE, timeout=10)

    step("0. 初始展柜")
    for cab in c.get("/api/cabinets").json():
        print(cab)

    # ---------- 场景一：正常换展 + 断线恢复 ----------
    step("1. CAB-001 发起换展 → CLEARING")
    job = c.post("/api/jobs", json={"cabinet_no": "CAB-001",
                                    "new_item_no": "ITEM-NEW-100"}).json()
    jid = job["job_id"]
    print(job["status"], job["next_action"])

    step("2. 设备断线，同步被拒；查询卡点")
    print(c.post("/sim/devices/CAB-001/online", json={"online": False}).json()["online"])
    print(c.post("/sim/devices/CAB-001/sync").json())
    print("stuck:", c.get(f"/api/jobs/{jid}").json()["stuck_reason"])

    step("3. 恢复在线并同步，读回空白 → CLEARED")
    c.post("/sim/devices/CAB-001/online", json={"online": True})
    print(c.post("/sim/devices/CAB-001/sync").json())
    print(c.get(f"/api/jobs/{jid}").json()["status"])

    step("4. 登记实物号（对号）→ PUBLISHING")
    r = c.post(f"/api/jobs/{jid}/register",
               json={"job_id": jid, "physical_item_no": "ITEM-NEW-100"})
    print(r.json()["status"])

    step("5. 同步新展签，读回正确 → OPEN")
    print(c.post("/sim/devices/CAB-001/sync").json()["applied"])
    final = c.get(f"/api/jobs/{jid}").json()
    print(final["status"], "| terminal =", final["is_terminal"])

    # ---------- 场景二：错号退回 ----------
    step("6. CAB-002 错号退回")
    j2 = c.post("/api/jobs", json={"cabinet_no": "CAB-002",
                                   "new_item_no": "ITEM-NEW-200"}).json()["job_id"]
    c.post("/sim/devices/CAB-002/sync")
    r = c.post(f"/api/jobs/{j2}/register",
               json={"job_id": j2, "physical_item_no": "ITEM-WRONG-X"})
    print(r.json()["status"], "| last_display =", repr(r.json()["last_display"]))
    print("cabinet:", [x for x in c.get("/api/cabinets").json() if x["cabinet_no"] == "CAB-002"][0])

    # ---------- 场景三：丢回执 + 迟到旧回报 ----------
    step("7. CAB-003 丢回执，清屏回报被截留")
    c.post("/sim/devices/CAB-003/drop-receipts", json={"drop_receipts": True})
    j3 = c.post("/api/jobs", json={"cabinet_no": "CAB-003",
                                   "new_item_no": "ITEM-NEW-300"}).json()["job_id"]
    c.post("/sim/devices/CAB-003/sync")
    g = c.get(f"/api/jobs/{j3}").json()
    print("服务端状态:", g["status"], "| 设备屏幕:",
          c.get("/sim/devices/CAB-003").json()["sim_display"],
          "| held:", c.get("/sim/devices/CAB-003").json()["held_receipts"])

    step("8. 补发截留回执 → CLEARED；登记后旧代号重发（迟到回报）")
    print(c.post("/sim/devices/CAB-003/deliver-receipts").json()["delivered"])
    c.post("/sim/devices/CAB-003/drop-receipts", json={"drop_receipts": False})
    print(c.get(f"/api/jobs/{j3}").json()["status"])
    c.post(f"/api/jobs/{j3}/register",
           json={"job_id": j3, "physical_item_no": "ITEM-NEW-300"})
    stale = c.post("/sim/devices/CAB-003/report-current").json()
    print("迟到旧回报结果:", stale)
    g = c.get(f"/api/jobs/{j3}").json()
    print("状态未被推进:", g["status"],
          "| 流水含 STALE_REPORT:",
          any(e["event_type"] == "STALE_REPORT" for e in g["events"]))

    step("9. 真正同步新展签 → OPEN")
    c.post("/sim/devices/CAB-003/sync")
    print(c.get(f"/api/jobs/{j3}").json()["status"])

    step("10. 最终展柜状态")
    for cab in c.get("/api/cabinets").json():
        print(cab)

    assert c.get(f"/api/jobs/{jid}").json()["status"] == "OPEN"
    assert c.get(f"/api/jobs/{j3}").json()["status"] == "OPEN"
    print("\nSMOKE OK")


if __name__ == "__main__":
    main()
