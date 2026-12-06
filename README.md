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
| POST | `/sim/devices/{柜号}/sync` | 设备联网同步：拉取排队指令逐条执行并回报；离线则拒绝；可选 `?budget=` |
| POST | `/sim/sync-all` | 全馆分批同步，可选 `?budget=` 正整数预算（见下） |
| POST | `/sim/sync-all/reset-cursor` | 重置分批轮转游标，让下一次从第一个柜开始 |
| POST | `/sim/devices/{柜号}/inject-failures` | 故障注入：接下来 N 次指令执行失败并整体回滚（演示失败占预算/跳过/重试） |
| GET/POST | `/sim/devices/{柜号}/held`、`/deliver-receipts`、`/discard-held` | 查看/补发/丢弃截留回执（补发即制造迟到旧回报） |
| POST | `/sim/devices/{柜号}/report-current` | 设备按当前屏幕重发回报（恢复后重发场景） |

## 全馆分批同步 `/sim/sync-all?budget=N`

多个展柜同时恢复联网时，值班员可以按预算分批同步：

- `budget` 可选，缺省不限；必须为**正整数**，`0`/负数返回 422。
- 单次调用**执行尝试次数**与**取出指令数**都以预算为上限；失败的尝试同样占 1 次预算。
- 只在“在线且有待办指令”的柜之间轮流处理；每轮每柜至多一条，同一柜严格按原指令顺序刷屏。
- 下一批从上一批最后处理到的那只柜之后接着轮（游标落在 `sim_sync_state`，
  `/sim/sync-all/reset-cursor` 可重置）。
- 每条指令的**写屏 + 回执入账或截留 + 指令出队**在同一事务里提交；失败时整体回滚，
  该指令保持 pending、屏面与工单回到尝试前状态。
- 某柜失败后本批跳过该柜，剩余预算继续给其他柜；失败项在顶层 `failures` 与
  对应柜的 `failed` 里返回。
- `/sim/sync-all` 与 `/sim/devices/{柜号}/sync` 互斥（同一进程内串行），
  出队再带 `status=pending` 原子条件，保证同一条指令只执行一次。
- 响应含 `attempts_used`、`commands_applied`、所有**在线**柜的 `applied/failed/attempts/pending_remaining`
  （没待办的柜返回空结果，离线柜不列出）、顶层 `failures` 与 `next_cabinet_no`。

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
8. 分批全馆同步演示：
   - 三个柜都排上待办指令（各发起换展、`sync` 清屏、`register` 让新签入队）；
   - `POST /sim/sync-all?budget=2` → 只处理两只柜，`next_cabinet_no` 指出下一批起点；
   - 再 `POST /sim/sync-all?budget=1` → 接着轮到最后一只柜；
   - 给某柜 `inject-failures` `{"count":1}`，再 `POST /sim/sync-all?budget=3`：
     该柜失败占 1 次预算、`skipped:true`，其余柜用剩余预算处理；失败柜再单柜 `sync` 即重试成功。

## 测试

```bash
pip install -r requirements.txt
pytest -q                      # 16 组单测：状态机/断线/丢回执/分批预算轮转/失败回滚/并发去重
python tests/smoke_demo.py     # 对运行中的服务做 HTTP 端到端冒烟（含分批同步）
```
