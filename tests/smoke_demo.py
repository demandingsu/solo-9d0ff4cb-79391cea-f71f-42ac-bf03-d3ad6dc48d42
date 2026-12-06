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

    # ---------- 场景四：全馆分批同步（预算 + 轮转 + 失败跳过重试） ----------
    step("11. 三个柜各排一条新展签指令，预算 2 分批同步")
    c.post("/sim/sync-all/reset-cursor")
    for cab, item in (("CAB-001", "ITEM-BATCH-101"),
                      ("CAB-002", "ITEM-BATCH-102"),
                      ("CAB-003", "ITEM-BATCH-103")):
        j = c.post("/api/jobs", json={"cabinet_no": cab, "new_item_no": item}).json()
        c.post(f"/sim/devices/{cab}/sync")  # 清屏
        c.post(f"/api/jobs/{j['job_id']}/register",
               json={"job_id": j["job_id"], "physical_item_no": item})  # 新签排队
    b = c.post("/sim/sync-all", params={"budget": 2}).json()
    print("attempts_used:", b["attempts_used"], "| applied:", b["commands_applied"],
          "| next:", b["next_cabinet_no"])
    print("各柜:", [(x["cabinet_no"], [a["command"] for a in x["applied"]],
                     x["pending_remaining"]) for x in b["cabinets"]])
    assert b["attempts_used"] <= 2 and b["commands_applied"] <= 2

    step("12. 下一批接着轮，预算 1")
    b = c.post("/sim/sync-all", params={"budget": 1}).json()
    print("applied:", b["commands_applied"], "| next:", b["next_cabinet_no"])
    assert b["attempts_used"] == 1

    step("13. 故障注入：失败占预算、该柜本批跳过、剩余预算处理其他柜、回滚后重试成功")
    j = c.post("/api/jobs", json={"cabinet_no": "CAB-001",
                                  "new_item_no": "ITEM-RETRY-201"}).json()
    c.post("/sim/devices/CAB-001/sync")
    c.post(f"/api/jobs/{j['job_id']}/register",
           json={"job_id": j["job_id"], "physical_item_no": "ITEM-RETRY-201"})
    # 再给 CAB-002 排一条新签，用于验证失败柜占预算后剩余预算仍能处理别的柜
    c.post("/sim/sync-all/reset-cursor")
    j2 = c.post("/api/jobs", json={"cabinet_no": "CAB-002",
                                   "new_item_no": "ITEM-OTHER-202"}).json()
    c.post("/sim/devices/CAB-002/sync")
    c.post(f"/api/jobs/{j2['job_id']}/register",
           json={"job_id": j2["job_id"], "physical_item_no": "ITEM-OTHER-202"})
    c.post("/sim/devices/CAB-001/inject-failures", json={"count": 1})
    before = c.get("/sim/devices/CAB-001").json()
    b = c.post("/sim/sync-all", params={"budget": 2}).json()
    print("attempts_used:", b["attempts_used"], "| applied:", b["commands_applied"],
          "| failures:", [(f["cabinet_no"], f["command"], f["state_restored"])
                          for f in b["failures"]])
    after = c.get("/sim/devices/CAB-001").json()
    print("回滚后:", (after["sim_display"], after["pending_commands"]),
          "| 工单:", c.get(f"/api/jobs/{j['job_id']}").json()["status"])
    assert b["attempts_used"] == 2  # 失败 1 次 + 另一柜成功 1 次
    assert b["commands_applied"] == 1
    assert after["sim_display"] == before["sim_display"]
    assert after["pending_commands"] == 1
    c.post("/sim/devices/CAB-001/sync")
    print("重试后工单:", c.get(f"/api/jobs/{j['job_id']}").json()["status"])

    assert c.get(f"/api/jobs/{jid}").json()["status"] == "OPEN"
    assert c.get(f"/api/jobs/{j3}").json()["status"] == "OPEN"
    print("\nSMOKE OK")


if __name__ == "__main__":
    main()
