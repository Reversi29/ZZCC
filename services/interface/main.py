"""
NebulaGraph Interface — FastAPI service (refactored).

Entry point. Application wiring lives here; business logic in routers/services.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import logging as _logging

import json
import os
import structlog
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette import status

from config import get_settings
from dependencies import get_client
from middleware.rate_limit import setup_middleware
from modules.nebula_client import NebulaClient, set_client

_log = structlog.get_logger()

# uvicorn 启动时会把 root logger 设为 WARNING，导致 brain 的 INFO 日志被丢弃。
# 需在 lifespan 里（uvicorn 启动后）重新设置。


async def _init_plugin_system(app: FastAPI) -> None:
    """初始化插件系统：建表 + 加载已注册插件 + 扫描新插件。

    表结构使用 PostgreSQL 方言（asyncpg）。表不存在时静默返回，不阻塞主流程。
    """
    try:
        from plugins import registry as _registry, event_bus as _event_bus
        from plugins.loader import scan_and_load_plugins
        from services.db import managed_session
        from sqlalchemy import text

        # 1. 建表（idempotent）
        async with managed_session() as db:
            await db.execute(text("""
                CREATE TABLE IF NOT EXISTS plugin_registry (
                    id VARCHAR(64) PRIMARY KEY,
                    name VARCHAR(128) NOT NULL,
                    version VARCHAR(32) NOT NULL,
                    author VARCHAR(64) DEFAULT '',
                    description TEXT,
                    manifest JSONB,
                    status VARCHAR(16) DEFAULT 'installed',
                    config JSONB,
                    installed_at TIMESTAMP DEFAULT NOW(),
                    updated_at TIMESTAMP DEFAULT NOW()
                )
            """))
            await db.execute(text("""
                CREATE TABLE IF NOT EXISTS plugin_event_log (
                    id BIGSERIAL PRIMARY KEY,
                    plugin_id VARCHAR(64) NOT NULL,
                    event_name VARCHAR(128) NOT NULL,
                    payload JSONB,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            await db.execute(text("CREATE INDEX IF NOT EXISTS idx_plugin_evt_pid ON plugin_event_log (plugin_id)"))
            await db.execute(text("CREATE INDEX IF NOT EXISTS idx_plugin_evt_name ON plugin_event_log (event_name)"))
            await db.commit()

        # Plugin marketplace metadata is intentionally filesystem-backed in Phase 3.
        try:
            from routers.plugin_marketplace import _market_dir
            market_dir = _market_dir()
            _log.info("plugin_market_ready", path=str(market_dir))
        except Exception as market_exc:
            _log.warning("plugin_market_init_failed", error=str(market_exc))

        # 2. 从 DB 恢复注册信息到内存
        db_rows = await _registry.load_from_db()
        for row in db_rows:
            try:
                manifest = json.loads(row.get("manifest") or "{}") if isinstance(row.get("manifest"), str) else row.get("manifest") or {}
                config = json.loads(row.get("config") or "{}") if isinstance(row.get("config"), str) else row.get("config") or {}
                from plugins.registry import PluginMetadata, PluginStatus
                meta = PluginMetadata(
                    id=row["id"], name=row["name"], version=row["version"],
                    author=row.get("author", "") or "",
                    description=row.get("description", "") or "",
                    manifest=manifest, status=PluginStatus(row.get("status", "installed")),
                    config=config,
                )
                _registry.register(meta)
            except Exception as exc:
                _log.warning("plugin_row_parse_failed", plugin_id=row.get("id"), error=str(exc))

        # 3. 扫描目录并加载插件（新插件从 DB 恢复 config）
        loaded = await scan_and_load_plugins(app, _registry, _event_bus)
        _log.info("plugins_loaded", count=len(loaded))
    except Exception as exc:
        _log.error("plugin_system_init_failed", error=str(exc))


# ============================================================
# SSE 关机协调钩子
# ============================================================
def _install_sse_shutdown_hook():
    """在 uvicorn 的 SIGTERM/SIGINT 处理器之上再挂一层：先置位 SSE 退出事件。

    uvicorn 的优雅关闭会无限期等待存量连接结束；SSE 长连接会让它一直等到
    docker stop_grace_period 超时被 SIGKILL（exit 137），lifespan 里的
    关机落盘钩子根本执行不到。这里把「收到信号」第一时间转成「SSE 生成器
    退出」，让 shutdown 能在秒级走到 lifespan.shutdown → 落盘 + stop 快照。

    返回还原函数（best-effort；uvicorn 自己也会在 serve 结束时还原）。
    """
    import asyncio as _aio
    import signal as _signal
    import threading as _th

    if _th.current_thread() is not _th.main_thread():
        return lambda: None
    try:
        loop = _aio.get_running_loop()
    except RuntimeError:
        return lambda: None
    try:
        from routers import brain as _brain_router
        ev = _brain_router.get_sse_shutdown_event()
    except Exception as exc:
        _log.error("sse_shutdown_hook_failed", error=str(exc))
        return lambda: None

    installed: dict = {}
    for sig in (_signal.SIGTERM, _signal.SIGINT):
        try:
            old = _signal.getsignal(sig)
        except Exception:
            continue
        # 只链式包装可调用的处理器（uvicorn 的 Server.handle_exit）；
        # SIG_DFL / SIG_IGN 不碰，避免覆盖成自杀或吞掉信号。
        if not callable(old):
            continue

        def _handler(signum, frame, _old=old):
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass
            try:
                _old(signum, frame)
            except Exception:
                pass

        try:
            _signal.signal(sig, _handler)
            installed[sig] = old
        except Exception:
            pass

    if not installed:
        return lambda: None
    _log.info("sse_shutdown_hook_installed", signals=[int(s) for s in installed])

    def _restore() -> None:
        for sig, old in installed.items():
            try:
                _signal.signal(sig, old)
            except Exception:
                pass

    return _restore


# ============================================================
# Lifespan
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()

    # uvicorn 在启动后将 root logger 重置为 WARNING，这里需重新拉低 brain 相关 logger 到 INFO，
    # 否则 pre_web_search / web_search_provider 等关键日志全部看不到。
    _brain_handler = _logging.StreamHandler()
    _brain_handler.setFormatter(_logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    # routers.chat 加进来（2026-12-29）：chat.py 的 logger 是 logging.getLogger(__name__)
    # = "routers.chat"，不在名单里就走 root WARNING，`chat llm_teach`（教师蒸馏是否
    # 真的触发）这类 INFO 全被吞掉——排查时会误以为教师没跑。该模块只有这 1 条 INFO。
    for _name in ("brain", "brain.reasoning", "brain.web_search", "brain.semantic", "brain.coordinator",
                  "routers.chat", "brain.tools.runtime"):
        _lg = _logging.getLogger(_name)
        _lg.setLevel(_logging.INFO)
        _lg.propagate = False
        if not any(isinstance(h, _logging.StreamHandler) for h in _lg.handlers):
            _lg.addHandler(_brain_handler)

    # 关机时先让 SSE 长连接退出（否则 uvicorn 等连接等到被 SIGKILL）
    _restore_sse_hook = _install_sse_shutdown_hook()

    _log.info("nebula_connect", host=settings.nebula.host, port=settings.nebula.port)

    client = NebulaClient(
        host=settings.nebula.host,
        port=settings.nebula.port,
        user=settings.nebula.user,
        password=settings.nebula.password,
    )

    if not client.init_pool():
        _log.error("nebula_pool_init_failed")
        raise RuntimeError(
            f"NebulaGraph connection failed: {settings.nebula.host}:{settings.nebula.port}"
        )

    set_client(client)          # publish singleton to all routers
    _log.info("nebula_pool_ready")

    # Ensure chat user/room/message tables exist (idempotent)
    try:
        from services.user_db import init_schema as chat_init_schema
        await chat_init_schema()
    except Exception as exc:
        _log.error("chat_schema_init_failed", error=str(exc))

    # Plugin system init (best-effort; failure is non-fatal)
    try:
        await _init_plugin_system(app)
    except Exception as exc:
        _log.error("plugin_system_init_failed", error=str(exc))

    # Feed (广场) tables + media dir (best-effort; failure is non-fatal)
    try:
        from services import feed as feed_svc
        await feed_svc.ensure_tables()
        feed_svc.media_store().root.mkdir(parents=True, exist_ok=True)
        _log.info("feed_schema_ready")
    except Exception as exc:
        _log.error("feed_schema_init_failed", error=str(exc))

    # Brain AI system init (best-effort; failure is non-fatal)
    try:
        from services.db import managed_session
        from services.brain import init_brain_tables, init_builtin_rules
        async with managed_session() as db:
            await init_brain_tables(db)
            await db.commit()
        rule_count = init_builtin_rules()
        from services.brain import brain_core
        await brain_core.start()
        _log.info("brain_system_ready", rules=rule_count, brain_core_running=brain_core.running)
    except Exception as exc:
        _log.error("brain_system_init_failed", error=str(exc))

    # 事件循环滞后看门狗（2026-12-29）：抓「await 变慢其实是同步阻塞」的现场
    try:
        from services import loop_watchdog
        loop_watchdog.start()
    except Exception as exc:
        _log.error("loop_watchdog_start_failed", error=str(exc))

    # 语义域预热（2026-12-29）：懒加载会在首次 reason() 里读 570KB JSON + 恢复
    # 位编码组（可能触发整网 save），同步跑在事件循环里会拖慢首轮聊天。这里
    # 在后台线程提前做掉，首个请求直接命中已缓存实例。
    try:
        import asyncio as _aio
        from services.brain import snn_region as _snn_mod
        _warm = await _aio.to_thread(_snn_mod.warm_semantic_domain)
        _log.info("semantic_domain_warmup_ready", **_warm)
    except Exception as exc:
        _log.error("semantic_domain_warmup_failed", error=str(exc))

    # 拓扑图快照（2026-12-30）：看板拓扑图不再直接读实时 SNN，改读 4 小时
    # 刷新一次的 gzip 备份（44.6k 节点 / 205k 边实时遍历 + 序列化 ~2s，且需
    # 与学习/发育线程抢图锁）。启动即写一份（缺失/过期时），之后每
    # BRAIN_GRAPH_SNAPSHOT_INTERVAL_S 秒（默认 14400 = 4h）重写。
    _graph_snapshot_task = None
    try:
        import asyncio as _aio_g
        from services.brain.snn_region import snn_region as _snn_singleton_g

        async def _graph_snapshot_loop():
            _iv = 14400.0
            try:
                _iv = float(os.environ.get("BRAIN_GRAPH_SNAPSHOT_INTERVAL_S", "14400"))
            except Exception:
                _iv = 14400.0
            _iv = max(60.0, _iv)
            while True:
                try:
                    _meta = await _aio_g.to_thread(
                        _snn_singleton_g.write_graph_snapshot)
                    _log.info("snn_graph_snapshot", ok=_meta.get("ok"),
                              nodes=_meta.get("nodes"), edges=_meta.get("edges"),
                              bytes=_meta.get("bytes"), error=_meta.get("error"))
                except Exception as _exc:
                    _log.error("snn_graph_snapshot_failed", error=str(_exc))
                await _aio_g.sleep(_iv)

        _graph_snapshot_task = _aio_g.create_task(_graph_snapshot_loop())
    except Exception as exc:
        _log.error("snn_graph_snapshot_start_failed", error=str(exc))

    yield
    # 停止拓扑快照后台任务（避免关机时还在写盘）
    if _graph_snapshot_task is not None:
        try:
            _graph_snapshot_task.cancel()
        except Exception:
            pass
    try:
        from services.brain import brain_core
        await brain_core.stop()
        _log.info("brain_core_stopped")
    except Exception as exc:
        _log.error("brain_core_stop_failed", error=str(exc))

    # 2026-12-28（阶段 2）：关闭前落盘 + 留一份快照（启动/关闭/发版前各一份，
    # 保留最近 3 份）。回档：python -m services.brain.netstore rollback <bin>
    # 保底：即便信号钩子没装上（例如超时取消路径才走到这里），也再置位一次
    # SSE 退出事件，确保不会还有流在挂着。
    try:
        from routers.brain import request_sse_shutdown
        request_sse_shutdown()
    except Exception:
        pass
    try:
        _restore_sse_hook()
    except Exception:
        pass
    try:
        import time as _t
        from services.brain.snn_region import snn_region as _snn_singleton
        _t0 = _t.time()
        _ok_save = _snn_singleton.save(force_json=True)
        _t1 = _t.time()
        _snap = _snn_singleton.snapshot_bin(tag="stop")
        _t2 = _t.time()
        _log.info("snn_shutdown_saved", ok=bool(_ok_save), snapshot=str(_snap),
                  save_ms=int((_t1 - _t0) * 1000), snap_ms=int((_t2 - _t1) * 1000))
    except Exception as exc:
        _log.error("snn_shutdown_save_failed", error=str(exc))

    client.close()
    _log.info("nebula_pool_closed")


# ============================================================
# App factory
# ============================================================
def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        description=settings.app_description,
        version=settings.api.api_version,
        lifespan=lifespan,
    )

    # Global exception handler — fixes Starlette 1.x + BaseHTTPMiddleware
    # where HTTPExceptions raised inside middleware layers sometimes
    # propagate as 500 instead of being caught.
    @app.exception_handler(HTTPException)
    async def http_exception_handler(request, exc: HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(Exception)
    async def generic_exception_handler(request, exc: Exception):
        """Convert known exceptions to appropriate HTTP responses; log unknown ones."""
        # Unwrap cause chain
        inner = getattr(exc, '__cause__', None) or exc
        # ValueError → 400
        if isinstance(inner, ValueError):
            return JSONResponse(status_code=400, content={"detail": str(inner)})
        # HTTPException from cause chain → propagate
        if isinstance(inner, HTTPException):
            return JSONResponse(status_code=inner.status_code, content={"detail": inner.detail})
        # Unwrap ExceptionGroup (Starlette 1.x BaseHTTPMiddleware wrapping)
        if hasattr(inner, 'exceptions'):
            for sub in getattr(inner, 'exceptions', []):
                if isinstance(sub, HTTPException):
                    return JSONResponse(status_code=sub.status_code, content={"detail": sub.detail})
                if isinstance(sub, ValueError):
                    return JSONResponse(status_code=400, content={"detail": str(sub)})
        # Unknown exception — log full traceback, return generic 500
        _log.exception("unhandled_exception", exc=str(exc), path=str(request.url.path) if hasattr(request, "url") else None)
        return JSONResponse(status_code=500, content={"detail": "internal server error"})

    setup_middleware(app)

    # Import routers (they import from dependencies — no circular dependency)
    from routers import spaces, tags, edge_types, edges, vertices, query, deploy, import_csv, documents, chat, chat_user, auth, plugins as plugins_router, plugin_marketplace as plugin_marketplace_router, brain as brain_router, feed as feed_router, admin_users as admin_users_router

    v1 = "/api/v1"
    app.include_router(spaces.router, prefix=v1)
    app.include_router(tags.router, prefix=v1)
    app.include_router(edge_types.router, prefix=v1)
    app.include_router(edges.router, prefix=v1)
    app.include_router(vertices.router, prefix=v1)
    app.include_router(query.router, prefix=v1)
    app.include_router(deploy.router, prefix=v1)
    app.include_router(import_csv.router, prefix=v1)
    app.include_router(documents.router, prefix=v1)
    app.include_router(documents.convert_router, prefix=v1)
    app.include_router(chat.router, prefix=v1)
    app.include_router(chat_user.router, prefix=v1)
    app.include_router(auth.router, prefix=v1)
    app.include_router(plugins_router.router, prefix=v1)
    app.include_router(plugin_marketplace_router.router, prefix=v1)
    app.include_router(brain_router.router, prefix=v1)
    app.include_router(feed_router.router, prefix=v1)
    # 管理后台用户管理接口。走 X-Admin-Key 密钥鉴权(而非用户 Bearer),
    # 因为 /admin 静态页拿不到也不该拿用户 token。
    # 同样必须先于 SPA fallback 注册。
    app.include_router(admin_users_router.router, prefix=v1)

    # --- Health check (must register before SPA fallback) ---
    @app.get("/health")
    async def health():
        from dependencies import get_client

        nebula = "unknown"
        try:
            with get_client().session() as sess:
                get_client()._run(sess, "SHOW HOSTS;")
            nebula = "connected"
        except Exception as exc:
            nebula = f"error: {exc}"
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "degraded", "nebula": nebula},
            )

        # DB and Redis are optional — health_check() returns dict with status
        try:
            from services.db import health_check as pg_health
            pg = await pg_health()
        except Exception as exc:
            _log.error("health_db_crash", error=str(exc))
            pg = {"status": "degraded", "detail": str(exc)}

        try:
            from services.cache import health_check as redis_health
            redis = await redis_health()
        except Exception as exc:
            _log.error("health_redis_crash", error=str(exc))
            redis = {"status": "degraded", "detail": str(exc)}

        return {
            "status": "ok",
            "nebula": nebula,
            "postgres": pg,
            "redis": redis,
        }

    # --- Flutter Web 静态文件 ---
    _static_dir = os.environ.get("ZZCC_WEB_DIR", "/app/static")
    _index_html = os.path.join(_static_dir, "index.html")

    if os.path.isfile(_index_html):
        app.mount("/static", StaticFiles(directory=_static_dir), name="static")

        # --- 管理平台静态文件 ---
        # /admin 必须在 SPA fallback 之前挂载，否则被 /{full_path:path} 拦截
        _admin_dir = os.environ.get("ZZCC_ADMIN_DIR", "/app/admin")
        if os.path.isdir(_admin_dir):
            # 挂载管理平台静态目录到 /admin/
            app.mount("/admin", StaticFiles(directory=_admin_dir, html=True), name="admin")
            _log.info(f"管理平台已挂载: {_admin_dir} -> /admin")

            # FastAPI mount("/admin") 只匹配 /admin/*，不匹配 /admin（无尾斜杠）——
            # 否则 /admin 落入 SPA fallback 返回 Flutter index.html（用户反馈
            # 2026-12-03：管理平台交互界面消失）。加精确路由重定向到 /admin/。
            from starlette.responses import RedirectResponse

            @app.get("/admin", include_in_schema=False)
            async def admin_root_redirect():
                return RedirectResponse(url="/admin/", status_code=307)
            _log.info("管理平台 /admin 无斜杠重定向已注册 -> /admin/")

        # 静态资源用 no-cache：浏览器每次重新验证（If-Modified-Since/ETag），
        # 构建产物更新后自动拉新，避免启发式缓存导致用户看到旧 JS。
        _no_cache = {"Cache-Control": "no-cache"}

        @app.get("/")
        async def root():
            return FileResponse(_index_html, headers=_no_cache)

        # SPA fallback：非 API 路由回退到 index.html
        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            if full_path.startswith(("api/", "docs", "openapi.json", "health")):
                raise HTTPException(status_code=404)
            candidate = os.path.join(_static_dir, full_path)
            if os.path.isfile(candidate):
                return FileResponse(candidate, headers=_no_cache)
            return FileResponse(_index_html, headers=_no_cache)
    else:
        @app.get("/")
        async def root():
            return {
                "service": settings.app_name,
                "version": settings.api.api_version,
                "docs": "/docs",
            }

    return app


app = create_app()

# Re-export for backwards compatibility (tests, etc.)
from dependencies import get_client, get_session, verify_api_key  # noqa: F401
from routers.import_csv import _coerce  # noqa: F401
