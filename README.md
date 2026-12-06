# 展柜换件 API（FastAPI + SQLite + 电子纸模拟器）

博物馆展柜换展场景：换展必须先清掉电子纸上的旧展签，馆员才能挪件；
实物号相符才发新展签，读回正确的展品号才准开放。内置可**断线、丢回执**的
电子纸标签模拟器，支持恢复后续办，并保证**迟到的旧回报不能推进当前换展**。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 直接演示
```

SQLite 数据持久化在 compose 卷 `museum-data`（容器内 `/data/museum.db`）。
首次启动自动建表并写入 3 个演示展柜 `CAB-001/002/003`。

本地无 Docker 时：

```bash
python -m venv --without-pip .venv   # 或普通 venv
pip install -r requirements.txt
DB_PATH=data/museum.db uvicorn app.main:app --reload
```

## 工单状态机

```
CLEARING ──清屏指令回报为空白──▶ CLEARED ──实物号相符，下发新展签(gen+1)──▶ PUBLISHING
   │                              │
   │                              └──实物号不符──▶ REJECTED（终态：展签留空、展柜不开放）
   └──任意非终态可 abort──▶ ABORTED（终态）
PUBLISHING ──读回展品号与登记号一致──▶ OPEN（终态：展柜开放、实物号登记上柜）
```

- 每次下发指令 `generation + 1`，工单记录当前期望代号；
- 回报代号小于期望代号 → 记 `STALE_REPORT` 流水，**绝不推进状态**；
- 回报代号一致但显示内容不符（该空白时非空白 / 该显示新号时不对）→ 记 `CONFLICT`，停在原步骤。

## API

### 馆员流程 `/api`
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/jobs` | 发起换展（柜号+新展品号），自动下发清屏指令 |
| GET | `/api/jobs/{id}` | 查当前状态、卡点原因（离线/等回报/内容冲突）、完整事件流水 |
| GET | `/api/jobs` | 全部工单，可 `?cabinet_no=` 过滤 |
| POST | `/api/jobs/{id}/register` | 登记上柜实物号；错号退回（REJECTED，展签留空），对号发新签 |
| POST | `/api/jobs/{id}/abort` | 放弃工单 |
| GET | `/api/cabinets` | 展柜开放状态与当前实物号 |

### 电子纸模拟器 `/sim`
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sim/devices/{柜号}/online` | `{"online": false}` 断线 / `true` 恢复 |
| POST | `/sim/devices/{柜号}/drop-receipts` | 开关丢回执（指令照执行、屏幕照更新，回报截留） |
| POST | `/sim/devices/{柜号}/sync` | 设备联网同步：拉取排队指令逐条执行并回报；离线则拒绝 |
| POST | `/sim/sync-all` | 一键同步所有在线设备 |
| GET/POST | `/sim/devices/{柜号}/held`、`/deliver-receipts`、`/discard-held` | 查看/补发/丢弃截留回执（补发即制造迟到旧回报） |
| POST | `/sim/devices/{柜号}/report-current` | 设备按当前屏幕重发回报（恢复后重发场景） |

## /docs 演示脚本（建议顺序）

1. `POST /api/jobs`：`{"cabinet_no":"CAB-001","new_item_no":"ITEM-NEW-100"}` → CLEARING
2. `POST /sim/devices/CAB-001/online` `{"online":false}` 断线
3. `POST /sim/devices/CAB-001/sync` → 被拒；`GET /api/jobs/{id}` 看到 `stuck_reason` 说明卡在离线
4. `online` 恢复 `true`，再 `sync` → 读回空白，CLEARED
5. `POST /api/jobs/{id}/register` 正确实物号 → PUBLISHING；`sync` → 读回正确，OPEN
6. 错号演示：对 CAB-002 走 1、3 步后 register 一个错误实物号 → REJECTED，展签留空、展柜不开放
7. 迟到回报演示：先 `drop-receipts:true` 再对 CAB-003 发起换展并 sync（回报截留），
   `deliver-receipts` 补发推进到 CLEARED；register 后调 `report-current`
   （旧代号重发）→ 返回 `stale:true`、状态不变、流水出现 STALE_REPORT；最后 sync 才 OPEN

## 测试

```bash
pip install -r requirements.txt
pytest -q                      # 5 组关键功能单测（TestClient + 临时 SQLite）
python tests/smoke_demo.py     # 对运行中的服务做 HTTP 端到端冒烟
```
