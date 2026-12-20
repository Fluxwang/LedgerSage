"""应用组合根。"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from passlib.hash import bcrypt

from beanbot.api.auth import router as auth_router
from beanbot.api.chat import router as chat_router
from beanbot.api.ledger import router as ledger_router
from beanbot.api.runs import router as runs_router
from beanbot.api.saved_queries import router as saved_queries_router
from beanbot.api.sessions import router as sessions_router
from beanbot.api.vector import router as vector_router
from beanbot.config import Settings
from beanbot.exceptions import DomainError
from beanbot.gateways.ledger import LedgerFactory
from beanbot.services.agent.graph import AgentGraph
from beanbot.services.agent.model import AgentModel, OpenAIAgentModel
from beanbot.services.chat_service import ChatService
from beanbot.services.pending_service import PendingWriteService
from beanbot.services.vector_index import VectorIndexManager
from beanbot.storage.database import Database


# 写成工厂函数是为了可以在测试时塞入指向临时目录的settings和假模型agent_model 不用连真实大模型
def create_app(
    settings: Settings | None = None, agent_model: AgentModel | None = None
) -> FastAPI:
    settings = settings or Settings()  # type: ignore[call-arg]  # values come from environment
    app = FastAPI(title="LedgerSage")
    app.state.settings = settings
    app.state.db = Database(
        settings.database_path,
        conversation_title_auto_length=settings.conversation_title_auto_length,
    )  # 非账务数据, 存用户、邀请码、会话、AI 运行轨迹(runs)、pending_writes、常用查询
    app.state.ledgers = LedgerFactory(
        settings
    )  # 多用户Beancount 账本管理器, 内部做了LRU缓存
    app.state.agent_model = agent_model or OpenAIAgentModel(settings)  # 封装 ChatOpenAI
    app.state.vectors = VectorIndexManager(settings, app.state.ledgers)
    app.state.agent_graph = AgentGraph(
        settings,
        app.state.db,
        app.state.ledgers,
        app.state.agent_model,
        app.state.vectors,
    )
    app.state.chat = ChatService(
        app.state.db, app.state.agent_graph, settings.llm_model
    )

    # 待确认写入闸门. Agent 产出的记账/预算不会直接改账本，而是先生成待确定项目
    app.state.pending = PendingWriteService(
        app.state.db, app.state.ledgers, app.state.vectors
    )
    app.state.dummy_password_hash = bcrypt.using(rounds=12).hash("dummy-password")
    app.state.db.invite(settings.invite_code.get_secret_value())
    app.include_router(auth_router)  # 邀请码注册、登录(签发 JWT)、获取当前用户
    app.include_router(
        chat_router
    )  # 流式对话 /stream, 以及待确认写入的修改、确认、拒绝
    app.include_router(
        ledger_router
    )  # 账本状态、Git历史、账户列表、交易查询/原文/删除/撤销、仪表盘、损益表
    app.include_router(runs_router)  # 查询Agent 运行记录与详细
    app.include_router(
        sessions_router
    )  # 对话会话列表、重命名、软删除、查看该会话下的运行记录
    app.include_router(saved_queries_router)  # 常用查询的增删查
    app.include_router(vector_router)  # 手动触发/取消向量索引重建、查看重建状态

    # 以后不管哪里抛出 DomainError, 都由下面这个函数统一接住， 转成一个HTTP响应返回给前端
    @app.exception_handler(DomainError)
    # 只要有 DomainError(包括它的子类) 抛到接口层， 就会被拦截下来，转化成
    # HTTP 409 {"detail": "正在确认这条写入, 请稍后重试"}
    async def domain_error(request: Request, exc: DomainError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    web_dist = Path(__file__).resolve().parents[2] / "web" / "dist"
    if web_dist.is_dir():
        app.mount("/", StaticFiles(directory=web_dist, html=True), name="web")

    return app
