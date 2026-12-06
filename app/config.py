"""运行配置。所有路径均可通过环境变量覆盖，测试时指向临时库。"""
import os

DB_PATH = os.getenv("DB_PATH", os.path.join(os.getcwd(), "data", "museum.db"))
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DB_PATH}")

# 初始演示数据
SEED_CABINETS = [
    ("CAB-001", "ITEM-OLD-001"),
    ("CAB-002", "ITEM-OLD-002"),
    ("CAB-003", "ITEM-OLD-003"),
]
