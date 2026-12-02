"""合同风险条款审查台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.deploy import bootstrap
from app.routers import ROUTERS
from app.store import store

app = FastAPI(title="合同风险条款审查台", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 部署时把存量数据库里的建议来源、审批关系和签章回执核清一次。
# 迁移只认旧编号和记录主键，可重复执行，不会把新扫描补写成旧证据。
BOOTSTRAP = bootstrap(store)


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {
        "ok": True,
        "app": settings.app_name,
        "modules": len(store.module_names()),
        "submission_source_protocol": BOOTSTRAP["protocol"],
    }


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


@app.get("/api/bootstrap")
def bootstrap_receipt() -> dict[str, object]:
    """部署迁移回执：列出本次核清的清单、审批冲突和签章回执数量。"""
    return BOOTSTRAP


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
for module in ROUTERS:
    app.include_router(module.router)
