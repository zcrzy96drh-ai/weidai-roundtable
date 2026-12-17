"""
页面路由
"""
import logging
import os
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from config.constants import VERSION

router = APIRouter()

_logger = logging.getLogger(__name__)

PROJECT_DIR = Path(__file__).parent.parent

# ═══ 页面 ═══

def _read_page(name: str) -> str:
    try:
        return (PROJECT_DIR / "web" / name).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise HTTPException(404, "页面不存在")


# 全量功能清单（开源母平台无打包/分发能力，前端据此显隐功能入口）
_ALL_FEATURES = [
    "model_mgmt", "token_stats", "alerts_history", "anomaly_logs",
    "client_display", "backend_monitor", "diag_export", "persona_template",
    "admin_standalone", "admin_integrated", "free_chat", "dispatch",
    "moderator_select", "model_select", "alldone_notify",
    "quote_followup", "file_upload", "todo_extract", "session_manage",
    "session_fork", "session_search", "kb_export", "knowledge",
    "session_export", "skill_authoring", "session_skills",
]


@router.get("/api/features")
def api_features():
    """全量功能清单，前端据此显隐功能入口。"""
    return {"features": sorted(_ALL_FEATURES)}


@router.get("/api/license-info")
def api_license_info():
    """平台信息（关于页数据源，无鉴权）。授权体系已移除，仅返回通用字段。"""
    return {"version": VERSION, "build_id": None}


# ─── 首启设置管理后台密码───

def _env_path() -> Path:
    """副本 .env 路径（测试可 monkeypatch 指向临时文件，勿误改真实 .env）"""
    return PROJECT_DIR / ".env"


def _rewrite_env_admin_token(text: str, token: str) -> str:
    """把 ADMIN_TOKEN 一行改为新值（其余行原样保留；不存在则追加）。
    值用双引号 + JSON 转义（与 .env 写入同口径），防特殊字符破坏 dotenv。"""
    import json as _json
    import re as _re
    new_line = f"ADMIN_TOKEN={_json.dumps(token, ensure_ascii=False)}"
    pat = _re.compile(r"^ADMIN_TOKEN=.*$", _re.M)
    if pat.search(text):
        # 2026-10-06 审查修复：re.sub 的**替换串**会解释 \1/\g<...> 等组引用——
        # 密码含反斜杠或 \g 序列时被改坏（甚至抛错）。lambda 替换按字面量写入。
        return pat.sub(lambda _m: new_line, text, count=1)
    return text.rstrip("\n") + "\n" + new_line + "\n"


@router.post("/api/admin-token/verify")
def api_verify_admin_token(request: Request):
    """监控页门禁用的密码校验：只返回状态，不返回任何监控数据。

    路径位于 /api/admin-token 豁免前缀下，不受功能裁剪影响。与 require_admin
    的区别是：这里**只认 X-Admin-Token 常量时间比对**，不把可信回环当成管理员，
    否则本机不输密码也会被判定为已登录。
    """
    import auth as _auth
    if not _auth.ADMIN_TOKEN:
        return {"enabled": False, "valid": False}
    # 2026-11-29（RT-2 修复）：本端点直接返回 valid 布尔，是个现成的令牌爆破预言机——
    # 此前无任何限流，而 require_admin 的 20 次/分失败限流并不覆盖这里。
    # 现与非空的错误尝试共用同一限流桶：_throttle_admin_fail 在超限时抛 429，
    # 超限期间的**正确令牌**也一并被挡（限流端点本就该这样，避免边试边探）。
    _tok = (request.headers.get("x-admin-token") or "").strip()
    if _tok and not _auth.admin_token_valid(request):
        _auth._throttle_admin_fail(request)
    return {"enabled": True, "valid": _auth.admin_token_valid(request)}


@router.post("/api/admin-token")
def api_set_admin_token(request: Request, req: dict):
    """首启引导直接设置管理后台密码：写入 .env 并**运行期立即生效**（无需重启）。

    安全边界（威胁模型=同机恶意网页 + 同机其它 OS 用户进程）：
    - 2026-10-13**修复关键缺口**：此前本端点无任何凭据校验，任意能连到
      端口的调用方只需伪造 `X-Requested-With` 头即可改写 `ADMIN_TOKEN` 并即时生效
      ——后台被接管、合法管理员被顶掉。现在：① 必须来自可信回环（复用
      auth._is_trusted_localhost：转发头/Host/Origin/对端四重校验）；② 已配置
      令牌时**必须出示现有令牌**（改密需旧密码）。
    - JSON body：跨站 simple request（text/plain）到不了这里（422，实测口径）
    - 要求自定义头 X-Requested-With：强制 CORS 预检，跨站直接被浏览器拦
    - 拒绝跨站 Origin（浏览器跨站必带）
    - P0-6 修复：禁止 Origin: null（file:// 协议下可省略 Origin 头，增加
      Sec-Fetch-Site 兜底，确保不是跨站请求）
    """
    if (request.headers.get("x-requested-with") or "") != "XMLHttpRequest":
        raise HTTPException(403, "缺少请求来源标识")
    origin = (request.headers.get("origin") or "").strip()
    # P0-6 修复：Origin 必须存在且为回环，或请求来自同站（Sec-Fetch-Site 兜底）
    if origin:
        from urllib.parse import urlparse
        if (urlparse(origin).hostname or "").lower() not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(403, "来源不被允许")
    else:
        # Origin 缺失时，要求 Sec-Fetch-Site 为 same-origin 或空（非浏览器场景）
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site not in ("", "same-origin"):
            raise HTTPException(403, "来源不被允许（缺少 Origin 且非同站请求）")
    # 2026-10-13：回环 + 既有令牌双重校验（见 docstring）
    import auth as _auth
    if not _auth._is_trusted_localhost(request):
        raise HTTPException(403, "改密仅允许本机回环访问")
    if _auth.ADMIN_TOKEN and not _auth.admin_token_valid(request):
        raise HTTPException(
            401, "本机已设置过管理密码：请先在管理后台登录，再回来修改密码")
    token = str(req.get("token") or "").strip()
    if not (8 <= len(token) <= 64):
        raise HTTPException(400, "密码长度需在 8–64 个字符之间")
    if any(c in token for c in "\n\r"):
        raise HTTPException(400, "密码不能包含换行")
    p = _env_path()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    # 2026-10-13：原子写——此前直接 write_text，写到一半被 kill 会把 .env
    # 截断（全部厂商 API Key 一起丢失）。临时文件 + os.replace 原子替换。
    _new_text = _rewrite_env_admin_token(text, token)
    _tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    try:
        _tmp.write_text(_new_text, encoding="utf-8")
        try:
            os.chmod(_tmp, 0o600)
        except OSError:
            pass
        os.replace(_tmp, p)
    finally:
        try:
            if _tmp.exists():
                _tmp.unlink()
        except OSError:
            pass
    import auth as _auth2
    _auth2.ADMIN_TOKEN = token            # 运行期立即生效（require_admin 每请求读模块全局）
    _auth2.ADMIN_AUTH_ENABLED = True
    _logger.info("管理后台密码已通过首启引导更新（已写入 .env，运行期即时生效）")
    return {"ok": True, "note": "已生效，无需重启；请在管理后台用新密码登录"}


# 本地工具不该被浏览器缓存拖住：HTML/CSS/JS 一改，用户"普通刷新"甚至"新开标签页"
# 都可能仍拿到旧版本。批次三修 [hidden] 时用户连看两次都还是旧样式，根因就在这里
# （响应只有 ETag，没有 Cache-Control，浏览器按启发式规则自行决定要不要复用）。
# 只对文本类资源禁用缓存；图片/字体等不变资源仍走 FileResponse 默认的 ETag 校验。
_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}
_NO_CACHE_EXTS = {".html", ".css", ".js", ".mjs"}

# ═══ P2-S7：内容安全策略响应头（2026-11-12 安全审查）═══
# 零第三方脚本 + 大量内联 style/script 的架构下，script/style 暂留 'unsafe-inline'
#（完整 CSP 需 nonce 化内联，属后续分批）；本条仍收紧 object/base-uri/frame-ancestors/
# form-action，并限制 connect/img/font 为同源 + data:，阻断对象嵌入、框嵌入与出站连接。
#
# ── P2-12 长期规划（2026-11-13）──
# 目标：把 index/dashboard/admin/knowledge 四页内联 <script>/<style> 全部 nonce 化，
# 逐页给 <script nonce="...">/<style nonce="..."> 注入一次性 nonce，CSP 改为
#   script-src 'self' 'nonce-<n>'; style-src 'self' 'nonce-<n>'
# 并移除 'unsafe-inline'，彻底闭合内联脚本执行面（含 XSS 注入新脚本的兜底）。
# 当前保持现状：'unsafe-inline' 保留，待前端批次统一完成 nonce 化后一并收紧。
_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; "
        "frame-ancestors 'self'; form-action 'self'")
_PAGE_HEADERS = dict(_NO_CACHE, **{"Content-Security-Policy": _CSP})


@router.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_read_page("index.html"), headers=_PAGE_HEADERS)

@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page():
    return HTMLResponse(_read_page("dashboard.html"), headers=_PAGE_HEADERS)

@router.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_read_page("admin.html"), headers=_PAGE_HEADERS)

@router.get("/kb", response_class=HTMLResponse)
def knowledge_page():
    return HTMLResponse(_read_page("knowledge.html"), headers=_PAGE_HEADERS)

# P1-high：静态文件扩展名白名单；未知类型强制 attachment，降低恶意文件直接执行风险
# P2-6：.html 从 inline 列表移除——网页由 /、/admin 等页面路由以 HTMLResponse 提供，
# /web/*.html 走 FileResponse 应强制 attachment 下载，避免以 text/html 直接渲染绕过 CSP。
_SAFE_STATIC_EXTS = {
    ".css", ".js", ".mjs", ".json", ".map",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".md", ".txt",
}


@router.get("/web/{path:path}")
def static_files(path: str):
    # P1-high：解析后再用 os.path.realpath 确认，防止符号链接绕出 web_root
    f = (PROJECT_DIR / "web" / path).resolve()
    web_root = os.path.realpath(str((PROJECT_DIR / "web").resolve()))
    real = os.path.realpath(str(f))
    if not real.startswith(web_root + os.sep) or not os.path.isfile(real):
        raise HTTPException(404)
    ext = Path(real).suffix.lower()
    content_disp = "inline" if ext in _SAFE_STATIC_EXTS else "attachment"
    headers = _NO_CACHE if ext in _NO_CACHE_EXTS else None
    return FileResponse(real, content_disposition_type=content_disp, headers=headers)
