"""展柜换件 API 入口。"""
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import config
from .routers import jobs as jobs_router
from .routers import simulator as sim_router
from .seed import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 确保 SQLite 目录存在
    if config.DATABASE_URL.startswith("sqlite:///"):
        db_file = config.DATABASE_URL.replace("sqlite:///", "", 1)
        parent = os.path.dirname(db_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
    init_db(seed=True)
    yield


app = FastAPI(
    title="展柜换件 API（电子纸展签 + 断线/丢回执模拟器）",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "## 换展流程\n"
        "1. `POST /api/jobs` 发起换展 → 自动给电子纸下发**清屏**指令（gen+1）；\n"
        "2. 模拟器 `POST /sim/devices/{柜号}/sync` 拉取指令并回报，服务端**读回空白**后才进入 CLEARED；\n"
        "3. `POST /api/jobs/{id}/register` 登记上柜实物号：错号→REJECTED（展签留空、展柜不开放），对号→下发**新展签**；\n"
        "4. 再 sync，读回的展品号与登记号一致才自动 OPEN 开放。\n\n"
        "## 异常能力\n"
        "- 断线：`/sim/.../online {online:false}`，指令在服务端排队，`GET /api/jobs/{id}` 可查卡点；\n"
        "- 丢回执：`drop-receipts:true`，屏幕照更新但回报被截留，`held` 可查、`deliver-receipts` 可补发；\n"
        "- 迟到旧回报：补发的旧代号回报只会产生 STALE_REPORT 流水，绝不推进当前工单。\n\n"
        "## 全馆分批同步\n"
        "- `POST /sim/sync-all?budget=N`：可选正整数预算，执行尝试次数与取出指令数都以它为上限；\n"
        "- 在线且有待办的柜轮流处理，同柜按指令原顺序，下一批从上一批最后一柜之后接着轮；\n"
        "- 每条指令的写屏、回执入账/截留、出队同事务生效；失败也占预算，指令留待重试，\n"
        "  屏面与工单回滚到尝试前，本批跳过该柜并用剩余预算继续处理其他柜。"
    ),
)

app.include_router(jobs_router.router)
app.include_router(sim_router.router)


@app.get("/", tags=["meta"], summary="服务自检")
def root():
    return {"service": "cabinet-swap-api", "docs": "/docs", "status": "ok"}
