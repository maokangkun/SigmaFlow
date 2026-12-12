from pathlib import Path
from fastapi import Depends, FastAPI, Request, WebSocketException
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import HTTPConnection
from starlette.responses import FileResponse
from starlette.status import HTTP_404_NOT_FOUND

from .api import PipelineAPI
from .task import TaskAPI
from .workspace import WorkspaceAPI
from .admin import AdminAPI
from .science import ScienceAPI
from .mods import MODS, mods_api


class SPAStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        is_entry = not path or path.endswith("index.html") or path.endswith("/")
        try:
            res = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != HTTP_404_NOT_FOUND:
                raise
            if scope.get("method") not in {"GET", "HEAD"}:
                raise
            if self.directory is None:
                raise
            index_path = Path(self.directory) / "index.html"
            if not index_path.exists():
                raise
            res = FileResponse(index_path)
        # SPA 入口不可缓存: 浏览器每次都重新协商, 保证拿到最新前端代码
        if is_entry and getattr(res, "status_code", 0) == 200:
            res.headers["Cache-Control"] = "no-cache"
        return res


class _GuardedWorkspaceStatic(StaticFiles):
    """多用户模式下 /workspace 静态资源要求 science 会话(与 API 同边界)。"""

    async def get_response(self, path, scope):
        from .science_common import _multi_user

        if _multi_user():
            # 复用 _cookie_user(scope): 遍历全部 Cookie 头(兼容 HTTP/2 多头拆分),
            # 与 _auth_http 保持完全一致的会话解析口径。
            from .science_auth import _cookie_user

            if not _cookie_user(scope):
                from starlette.exceptions import HTTPException as _HE
                from starlette.status import HTTP_401_UNAUTHORIZED

                raise _HE(status_code=HTTP_401_UNAUTHORIZED, detail="未登录")
        return await super().get_response(path, scope)


# 全站安全响应头(渗透测试 L3)。前端是同源单页 + 内联样式/脚本, 所以 CSP 采用
# "只限制危险的来源" 而不是白名单式 script-src: 真正的 XSS 面(用户内容渲染)已经
# 在各处转义, 这里补的是框架嵌套、MIME 嗅探、Referer 泄露、权限这三个方面。
_SECURITY_HEADERS = {
    # 禁止被别的站点嵌进 iframe 做点击劫持(展示台 /wv/* 自带 sandbox CSP, 不受影响)
    "X-Frame-Options": "SAMEORIGIN",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}


class PipelineServer:
    def __init__(self, pipeline_manager=None):
        # 生产环境不暴露交互式文档: /openapi.json 等于把 131 条路由与全部数据模型
        # 的结构直接交出去(渗透测试 M1)。路由本身不依赖 OpenAPI schema。
        self.app = FastAPI(
            title="Sigmaflow Server",
            openapi_url=None,
            docs_url=None,
            redoc_url=None,
        )

        @self.app.on_event("startup")
        async def _tune_runtime() -> None:
            """进程级运行时调优(默认线程池上限)。

            放在 startup 而不是 build_server: set_default_executor 是事件循环的
            方法, 而 build_server 在建循环之前就被 uvicorn 调用了。
            """
            from .science_runtime import tune_default_executor

            await tune_default_executor()

        @self.app.middleware("http")
        async def security_headers(request, call_next):
            """全站安全响应头。静态资源与接口一并覆盖。"""
            response = await call_next(request)
            try:
                for k, v in _SECURITY_HEADERS.items():
                    response.headers.setdefault(k, v)
                # 展示台/网页代理(/wv/*)转发的是第三方页面: 它要靠远端脚本与样式
                # 才能渲染(验证码、登录页), 套本站 CSP 会把页面打空。这类路径只加
                # 上面的框架/MIME 头, 不注入 CSP; /wv/file 另有自己的 sandbox CSP。
                if "/wv/" in request.url.path or "/wv/" in str(
                    request.scope.get("path") or ""
                ):
                    return response
                # CSP: 允许同源脚本/样式/图片与内联(应用大量使用 style 属性与
                # 模板内联脚本), 但禁止把本站当脚本源、禁止 object/embed,
                # connect-src 放开到 https/http(模型网关与 webview 代理需要)
                response.headers.setdefault(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self' 'unsafe-inline' "
                    "'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data: blob: https: http:; "
                    "font-src 'self' data:; connect-src 'self' https: http: ws: wss:; "
                    "media-src 'self' data: blob: https: http:; "
                    "frame-src 'self' https: http:; object-src 'none'; "
                    "base-uri 'self'; form-action 'self'",
                )
            except Exception:  # noqa: BLE001 —— 响应头失败不该影响业务
                pass
            return response

        @self.app.middleware("http")
        async def access_stats(request, call_next):
            """访问统计: 按 IP/UA/状态码按天聚合(见 science_metrics)。

            只统计页面与接口, 跳过静态资源与健康检查的噪音; 记录本身绝不抛错。
            """
            response = await call_next(request)
            try:
                path = request.url.path
                if path.startswith(("/science/a/", "/workspace/assets/")):
                    return response
                from .science_metrics import ACCESS, client_ip

                # 只认显式设置过的请求用户: 未登录的页面请求不应被记到服务运行账号名下
                user = ""
                try:
                    from .science import _CURRENT_USER

                    user = _CURRENT_USER.get(None) or ""
                except Exception:
                    user = ""
                ACCESS.record(
                    client_ip(request),
                    path,
                    response.status_code,
                    user=user,
                    ua=request.headers.get("user-agent") or "",
                )
            except Exception:
                pass
            return response

        @self.app.middleware("http")
        async def spa_no_cache(request, call_next):
            response = await call_next(request)
            # 设置页等 SPA 入口禁止缓存, 保证浏览器总能拿到最新前端代码
            if (
                request.url.path.endswith("index.html")
                or request.url.path.rstrip("/") == "/science"
            ):
                response.headers["Cache-Control"] = "no-cache"
            # 科学工作台的构建产物带内容哈希(/science/a/<name>.<hash>.js|css),
            # 文件名一改即失效, 因此可以放心长缓存: 弱网下重载只重新协商入口页。
            if request.url.path.startswith("/science/a/"):
                response.headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable"
                )
            # 素材(细胞 GLB/预览图、患者贴图与音效、3D 解码器)体积大(单文件可达 10MB+),
            # 文件名不带哈希, 用 ETag 协商 + 先缓存后后台校验: 刷新即命中缓存,
            # 素材更新后最多一小时被后台重新验证替换。
            if request.url.path.startswith(
                ("/science/patient/", "/science/cell/", "/science/vendor/")
            ):
                response.headers["Cache-Control"] = (
                    "public, max-age=31536000, immutable"
                )
            return response

        # mod 装配先于一切 API 构造: env mod 的注册表条目要在 ScienceAPI
        # 注册环境路由之前就位(设计 §4.2); CLI 进程另有 agent 侧引导。
        from .science_auth import _user_data_dir as _sf_user_data_dir

        MODS.bootstrap(
            # 多用户隔离(P-用户层): 用户级 mod 状态/自装目录挂到各自数据目录
            user_data_resolver=(lambda u: Path(_sf_user_data_dir(u)))
        )
        # loop 钩子门控: 属主 mod 对请求用户停用时, 其钩子对该用户不生效
        from ..agent.loop import set_user_gate as _sf_set_user_gate

        _sf_set_user_gate(lambda owner, user: MODS.effective_enabled(owner, user))
        # core 行为门控: 压缩/记忆/技能按 core-* mod 对该用户的启停短路
        from ..agent.loop import set_feature_gate as _sf_set_feature_gate

        _sf_set_feature_gate(
            lambda feat, user: MODS.effective_enabled(f"core-{feat}", user)
        )

        # UI mod 静态资源: /science/m/<mod-id>/... 按注册表现查目录伺服。
        # 与 /science/a/ 同策略: 内容可长缓存, entry 由注册表端点带 epoch 版本号。
        from fastapi import HTTPException
        from fastapi.responses import FileResponse

        from .science import _auth_http, _check_origin, _current_user

        async def mod_ui_asset(mod_id: str, file_path: str):
            rec = MODS.host.registry.get(mod_id)
            if (
                rec is None
                or rec.state != "enabled"
                or rec.path is None
                or not rec.manifest.capabilities.ui
            ):
                # core 虚拟记录(path=None)或未声明 ui 能力的 mod: 按不存在处理
                raise HTTPException(status_code=404, detail="unknown mod")
            # 可见边界与 /api/mods/ui/registry 一致: 注册表按用户出单(他人自装的 mod
            # 不出单), 资源端点此前只看全局 state —— 未登录者与别的用户都能凭 mod id
            # 取到用户自装 mod 的 ui/ 文件。只做 O(1) 的属主比对, 不读用户状态文件。
            if (
                rec.origin.startswith("user:")
                and rec.origin != f"user:{_current_user()}"
            ):
                raise HTTPException(status_code=404, detail="not found")
            root = (rec.path / "ui").resolve()
            target = (root / file_path).resolve()
            if not str(target).startswith(str(root) + "/") or not target.is_file():
                raise HTTPException(status_code=404, detail="not found")
            return FileResponse(target, headers={"X-Content-Type-Options": "nosniff"})

        api = PipelineAPI(pipeline_manager)
        task = TaskAPI(pipeline_manager)
        # 认证桥(S3): /workspace 的 API 与静态资源挂 science 鉴权 —
        # 单用户放行; 多用户要求会话并把用户注入 userdata 上下文。
        # 必须经构造参数注入: 路由在 WorkspaceAPI.__init__ 内注册,
        # 事后改 router.dependencies 不追溯(曾因此留下无鉴权洞)。

        async def _workspace_guard(request: Request):
            """HTTP 依赖(WS 在端点内调 science_session_guard): 校验 science
            会话并注入 workspace 用户上下文(认证桥, 设计 §6.4)。"""
            from .workspace import science_session_guard

            await science_session_guard(request)

        workspace = WorkspaceAPI(
            pipeline_manager, dependencies=[Depends(_workspace_guard)]
        )
        admin = AdminAPI(pipeline_manager)
        science = ScienceAPI()

        # 旧 pipeline/任务路由(ComfyUI 时代)自身不挂鉴权与同源校验: 多用户下
        # /api/update(可达 update_pipe -> eval)、/api/run、/task 与 /ws 曾对未登录者
        # 敞开。用 HTTPConnection 统一守卫 HTTP 与 WebSocket(单用户仅拦跨源写/WS,
        # 多用户额外要求有效 science 会话)。
        async def _legacy_guard(conn: HTTPConnection) -> None:
            from .science_auth import _cookie_user
            from .science_common import _multi_user

            scope_type = conn.scope.get("type")
            if scope_type == "websocket":
                origin = conn.headers.get("origin")
                host = conn.headers.get("host", "")
                if origin and origin not in (f"http://{host}", f"https://{host}"):
                    raise WebSocketException(
                        code=1008, reason="Cross-origin WebSocket rejected"
                    )
                if _multi_user() and not _cookie_user(conn):
                    raise WebSocketException(code=1008, reason="未登录")
                return
            # 非幂等方法先做同源校验(与 science 写接口同策)
            if conn.scope.get("method", "GET") not in ("GET", "HEAD", "OPTIONS"):
                _check_origin(conn)
            # 登录要求与用户上下文直接复用 _auth_http: 它在多用户模式下校验会话,
            # 并把 _CURRENT_USER 设成该用户(单用户模式设为服务账号)。这里不自己
            # 再写一遍 —— 否则旧路由里按用户取数会静默回落到服务账号。
            await _auth_http(conn)

        self.app.include_router(api.router, dependencies=[Depends(_legacy_guard)])
        self.app.include_router(task.router, dependencies=[Depends(_legacy_guard)])
        self.app.include_router(workspace.router)
        self.app.include_router(admin.router)
        self.app.include_router(science.router)
        self.app.include_router(science.ws_router)
        self.app.include_router(science.mcp_router)
        self.app.include_router(science.auth_router)
        # /api/admin/me 身份探测: 非管理员也要能拿到 200 + {admin:false}
        # (前端据此决定侧栏是否显示管理入口), 因此不能落在 admin_gate 之下。
        # 先挂它, 再挂受守卫的 admin_router。
        self.app.include_router(science.admin_open_router)
        self.app.include_router(science.admin_router)
        self.app.include_router(mods_api())

        web_root = Path(f"{__file__[: __file__.rindex('/')]}/website/dist/")
        work_root = Path(f"{__file__[: __file__.rindex('/')]}/comfyui/dist")
        plague_root = Path(f"{__file__[: __file__.rindex('/')]}/plague_web")
        sci_root = Path(f"{__file__[: __file__.rindex('/')]}/science/dist")

        # 虚拟疫情(瘟疫公司网页移植): 静态子应用, science #/plague 经 iframe 嵌入。
        # 存档在浏览器 localStorage, 无服务端用户数据, 不挂会话守卫(同 science dist)。
        if plague_root.exists():
            self.app.mount(
                "/plague/",
                StaticFiles(directory=str(plague_root), html=True),
                name="SigmaFlow Plague",
            )

        # Admin 面板已下线: traces 视图移植进 science(#/tracing, 经工作流页
        # Tracing 按钮进入); /admin/api 路由保留作为追踪后端(上报与查询)。

        # Mount static files in order of specificity
        # ComfyUI workspace
        if work_root.exists():
            self.app.mount(
                "/workspace/",
                _GuardedWorkspaceStatic(directory=str(work_root), html=True),
                name="SigmaFlow Workspace",
            )

        # 部署配置注入: dist 是共享产物(同一份要同时服务不同部署), 不能编进构建产物,
        # 所以在返回 index.html 时才拼上本进程的配置(标题/默认主题/隐藏页面/功能开关)。
        from .science_deployment import current as _deploy_cfg

        async def _science_index():
            import json as _json

            from fastapi import HTTPException as _HE
            from fastapi.responses import HTMLResponse

            try:
                html = (sci_root / "index.html").read_text(encoding="utf-8")
            except OSError:
                raise _HE(status_code=404, detail="science dist not built")
            cfg = _deploy_cfg().public()
            inject = (
                "<script>window.__DEPLOY="
                + _json.dumps(cfg, ensure_ascii=False)
                + ";window.__API_BASE="
                + _json.dumps(cfg.get("apiBase") or "", ensure_ascii=False)
                + ";</script>"
            )
            import re as _re

            def _esc_attr(text: str) -> str:
                """把文本放进 HTML 属性的双引号里: 只去会破坏标记的字符。"""
                return (
                    str(text)
                    .replace("&", "&amp;")
                    .replace('"', "&quot;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                )

            html = _re.sub(
                r"<title>.*?</title>",
                "<title>" + _re.sub(r"[<>]", "", cfg["title"]) + "</title>",
                html,
                count=1,
                flags=_re.S,
            )
            # <meta name="description"> 也要跟着部署配置走: dist 里是构建时写死的
            # "SigmaFlow Science — ...", 对外部署(如 PathoSeer)不该露出通用品牌名。
            # 文案取部署配置的 tagline(缺省时用 title), 与页面内展示保持一致。
            # brand.description 优先(可写更长更像摘要的 SEO 文案), 其次 tagline
            _desc = (
                str(cfg.get("description") or "").strip()
                or str(cfg.get("tagline") or "").strip()
                or str(cfg.get("title") or "")
            )
            if _desc:
                html = _re.sub(
                    r'<meta\s+name="description"\s+content=".*?"\s*/?>',
                    '<meta name="description" content="' + _esc_attr(_desc) + '">',
                    html,
                    count=1,
                    flags=_re.S | _re.I,
                )
            html = html.replace("</head>", inject + "</head>", 1)
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

        if sci_root.exists() and _deploy_cfg().serve_science_at_root():
            # 对外根路径就是 science 应用：直接渲染入口，不再跳转。
            # dist 里的资源是相对路径(a/xxx.js、vendor/...、cell/...)，
            # 根路径下会解析成 /…/a/xxx.js，所以这些子树也要在根上可用。

            import functools
            from fastapi.responses import FileResponse as _FR

            async def _root_asset(sub: str, file_path: str):
                # 根部署时的相对资源: /a/x.js -> dist/a/x.js (防目录穿越)
                base = (sci_root / sub).resolve()
                target = (base / file_path).resolve()
                if not str(target).startswith(str(base) + "/") or not target.is_file():
                    from fastapi import HTTPException as _HE2

                    raise _HE2(status_code=404, detail="not found")
                return _FR(str(target))

            for _p in ("/", "/index.html"):
                self.app.add_api_route(_p, _science_index, methods=["GET"])
            # 站点 logo: 根部署下 /logo.svg(与页面 favicon 同形的双螺旋)。
            # /science/logo.svg 不需要单独路由 —— dist 根的文件由 /science/ 的
            # StaticFiles 自动伺服; 这里只补根部署(前缀被代理剥掉)那一条。
            _logo = sci_root / "logo.svg"
            if _logo.is_file():

                async def _site_logo():
                    return _FR(str(_logo), media_type="image/svg+xml")

                self.app.add_api_route("/logo.svg", _site_logo, methods=["GET", "HEAD"])
            for _sub in ("a", "vendor", "cell", "patient"):
                if (sci_root / _sub).is_dir():
                    self.app.add_api_route(
                        "/" + _sub + "/{file_path:path}",
                        functools.partial(_root_asset, _sub),
                        methods=["GET"],
                    )
            # UI mod 资源: 前端在根部署下拼 /m/<id>/entry.js
            self.app.add_api_route(
                "/m/{mod_id}/{file_path:path}",
                mod_ui_asset,
                methods=["GET"],
                dependencies=[Depends(_auth_http)],
            )

        # UI mod 静态资源: /science/m/<mod-id>/... 按注册表现查目录伺服。
        # 顺序要紧: app.mount 展开成 {path:path} 的全捕获路由, 命中即不再往下匹配,
        # 所以必须注册在下面的 "/science/" 挂载之前(否则请求全被 StaticFiles 接管,
        # 找不到文件就 404 —— /sigmaflow/science/m/example-ui/entry.js 就是这么 404 的)。
        # GET+HEAD: 浏览器动态 import 用 GET, 预取/探测用 HEAD
        # 多用户要求会话(与 /api/mods/ui/registry 同边界; 单用户放行)
        self.app.add_api_route(
            "/science/m/{mod_id}/{file_path:path}",
            mod_ui_asset,
            methods=["GET", "HEAD"],
            dependencies=[Depends(_auth_http)],
        )

        # Science workspace: /science/ 挂 dist(与历史行为一致)
        if sci_root.exists():
            # /science/ 与 /science/index.html 必须走和根部署同一条渲染路径
            # (_science_index): 否则 StaticFiles 直接吐 dist 里那份构建产物,
            # 页面 title/description 会固定成通用品牌名(如 "SigmaFlow Science"),
            # 对外部署看不到自己的名字。必须注册在 mount 之前才会优先生效。
            for _p in ("/science/", "/science/index.html"):
                self.app.add_api_route(_p, _science_index, methods=["GET"])
            self.app.mount(
                "/science/",
                StaticFiles(directory=sci_root, html=True),
                name="SigmaFlow Science",
            )

        # Main website (catch-all)
        if web_root.exists():
            self.app.mount(
                "/", StaticFiles(directory=web_root, html=True), name="SigmaFlow Web"
            )
