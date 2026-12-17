"""
鉴权与校验依赖（审计修复#23：server.py 拆分第二步）

require_admin：管理员接口（X-Admin-Token 或 ?token=）
require_valid_sid：sid 必须是 16 位 hex（防路径穿越/任意 sid 探针）
require_known_session：写接口要求会话真实存在（防向任意会话注入）
"""
import os
import re
import threading
import time
import logging

from fastapi import HTTPException, Request

import state as _state
from monitor.db import query

# ═══ 管理员令牌与鉴权（P0-1 / P0-5）═══
# 未配置 ADMIN_TOKEN（.env 缺省）→ 本地开发模式（仅限回环）
# P0-5 修复：检测到非回环部署时强制要求配置 ADMIN_TOKEN
ADMIN_TOKEN = (os.getenv("ADMIN_TOKEN") or "").strip()
ADMIN_AUTH_ENABLED = bool(ADMIN_TOKEN)

# 检测是否绑定非回环地址（生产部署特征）
_bind_host = (os.getenv("HOST") or os.getenv("SERVER_HOST") or "127.0.0.1").strip()
_is_production = _bind_host not in ("127.0.0.1", "localhost", "::1", "")

# P0-1 修复：生产环境强制检测 .env 文件存在性
if _is_production and not os.path.exists(".env"):
    raise RuntimeError(
        "安全错误：生产环境部署必须存在 .env 文件（即使部分配置通过环境变量注入）。"
        "请创建 .env 文件，至少包含 ADMIN_TOKEN=your_token_here"
    )

if _is_production and not ADMIN_AUTH_ENABLED:
    # P0-5：生产环境强制配置 ADMIN_TOKEN
    raise RuntimeError(
        "安全错误：检测到非回环部署（HOST={}），但 ADMIN_TOKEN 未配置。"
        "生产环境必须在 .env 中设置 ADMIN_TOKEN（生成命令：openssl rand -hex 16）。"
        "若确为本地开发，请显式设置 HOST=127.0.0.1".format(_bind_host)
    )

if not ADMIN_AUTH_ENABLED:
    _logw = logging.getLogger("auth")
    _logw.warning("未配置 ADMIN_TOKEN：/api/admin/* 保持本机开放（本地开发模式）。"
                  "生产环境请在 .env 设置 ADMIN_TOKEN 后重启。")


def admin_token_valid(request: Request) -> bool:
    """统一的管理令牌校验（2026-10-06 审查修复）。

    运行期可改密：`POST /api/admin-token` 会更新 `auth.ADMIN_TOKEN` 模块全局；
    各处校验必须**动态读取**——此前 routers/chat.py、files.py、skills.py 用
    `from auth import ADMIN_TOKEN` 拿的是导入期快照，改密后旧密码仍可放行
    这些模块的特权路径（跨会话文件下载/skill 导入/model-identities）直到重启。
    """
    if not ADMIN_TOKEN:
        return False
    import hmac as _hmac
    supplied = (request.headers.get("x-admin-token") or "").strip()
    return bool(supplied and _hmac.compare_digest(supplied, ADMIN_TOKEN))


# ═══ P2-S1：admin 令牌失败限流（2026-11-12 安全审查）═══
# 仅统计「提供了**非空**令牌但校验失败」的尝试（真正的暴力破解）；空令牌的
# 管理页门禁态正常加载不计——否则管理页单次加载就发 ~16 个 /api/admin/* 空令牌
# 请求，light+dark 两次加载即累计超阈值，把正常页面误伤成 429。
# 与 routers/chat.py 的建会话限流同口径：用 TCP 对端（非 XFF，防伪造）。
_ADMIN_FAIL_MAX = 20          # 每窗口最多失败次数
_ADMIN_FAIL_WINDOW = 60.0     # 窗口秒数
_admin_fail_ts: dict = {}
_admin_fail_lock = threading.Lock()


def _throttle_admin_fail(request: Request) -> None:
    """admin 令牌校验失败限流（防暴力破解）。

    2026-11-29（RT-6 修复）：恢复「只统计**非空**令牌的失败尝试」语义，
    与本段顶部注释一致。此前实现无条件 append——注释说空令牌不计、实现却计，
    两者直接矛盾；后果是管理页门禁态正常加载（单次约 16 个 /api/admin/*
    空令牌请求）两次刷新即可能把本机打成 429。
    真实暴力破解必然提交非空猜测，故排除空令牌不削弱防爆破能力。
    """
    # 空令牌 = 管理页门禁态的正常探测，不计入失败窗口
    if not (request.headers.get("x-admin-token") or "").strip():
        return
    ip = (request.client.host if request.client else "") or "unknown"
    now = time.time()
    with _admin_fail_lock:
        ts = [t for t in _admin_fail_ts.get(ip, []) if now - t < _ADMIN_FAIL_WINDOW]
        if len(ts) >= _ADMIN_FAIL_MAX:
            raise HTTPException(429, "管理令牌校验失败过于频繁，请 1 分钟后再试")
        ts.append(now)
        _admin_fail_ts[ip] = ts
        # 过期条目修剪（本机工具 IP 数极少，256 留足余量；同锁内做）
        if len(_admin_fail_ts) > 256:
            for _k in [_k for _k, _v in _admin_fail_ts.items()
                       if not any(now - _t < _ADMIN_FAIL_WINDOW for _t in _v)]:
                _admin_fail_ts.pop(_k, None)


def _is_trusted_localhost(request: Request) -> bool:
    """P1-high：反向代理后的 localhost 不可信。

    只要存在任何 X-Forwarded-For / Forwarded / X-Real-IP 转发头，就不再以
    client.host 判断为本机；必须出示正确的 ADMIN_TOKEN 才能通过。
    A-4 修复：此前漏 X-Real-IP——nginx 只设该头且与应用同机时，远程用户
    经代理回环连接会被误判本机，未配 ADMIN_TOKEN 时管理接口鉴权被绕过。
    C-4（2026-10-04 全面审查）：补来源校验——未配令牌的回环放行此前不查
    Origin/Sec-Fetch-Site，浏览器里任意网页可对 127.0.0.1 发**简单请求**
    触发管理端点（实测：跨站 Origin 的 check-apis 返回 200 且真实发起模型
    探测）。跨站来源一律拒绝；无 Origin（curl/脚本）仍按回环信任。
    """
    if (request.headers.get("x-forwarded-for") or request.headers.get("forwarded")
            or request.headers.get("x-real-ip")):
        return False
    # 2026-10-06 审查修复（DNS rebinding）：此前不校验 Host 头——攻击者把自己的
    # 域名解析到 127.0.0.1，浏览器即视为**同源**（不发 Origin、Sec-Fetch-Site:
    # same-origin、TCP 对端=127.0.0.1，全部既有检查都通过）→ 无令牌直达管理接口。
    # 要求 Host 必须是回环字面量（端口剥除；TestClient 默认 Host=testserver 单列）。
    _h = (request.headers.get("host") or "").strip().lower()
    if _h.startswith("["):                      # IPv6 字面量：[::1]:8900
        _host_only = _h.split("]")[0] + "]"
    else:
        _host_only = _h.split(":")[0]
    if _host_only not in ("127.0.0.1", "localhost", "[::1]", "testserver"):
        return False
    # C-4：跨站来源拒绝（浏览器对跨站 POST 必带 Origin；Sec-Fetch-Site 兜底）
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        try:
            from urllib.parse import urlparse
            host = (urlparse(origin).hostname or "").lower()
        except Exception:
            return False
        if host not in ("127.0.0.1", "::1", "localhost"):
            return False
    if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
        return False
    client = (request.client.host if request.client else "") or ""
    return client in ("127.0.0.1", "::1", "localhost")


def require_admin(request: Request):
    """管理接口鉴权依赖：仅校验 Header X-Admin-Token。

    审计复核#18：移除 ?token= 查询参数通道——令牌会进入访问日志/代理
    日志/Referer，属泄露面。
    2026-10-06 复核：令牌比对统一委托 admin_token_valid（此前本依赖与
    require_local_or_admin 各内联一份 compare_digest）。
    """
    if not ADMIN_AUTH_ENABLED:
        # P0-1 修复：未配置令牌时仅放行本机回环，远程一律拒绝（不再匿名全开）
        # P1-high：反向代理环境下回环判断不可靠，需确认无转发头才放行
        if _is_trusted_localhost(request):
            return True
        raise HTTPException(403, "未配置 ADMIN_TOKEN，管理接口仅允许本机访问")
    if not admin_token_valid(request):
        _throttle_admin_fail(request)
        raise HTTPException(401, "管理令牌缺失或无效")
    return True


def require_local_or_admin_strict(request: Request):
    """「含正文内容」的阅读守卫（RT-5，2026-11-29）。

    与 require_local_or_admin 的区别只有一个：**在 Host/Origin 层面更严**，
    但「本机已配令牌后是否还要令牌」与前者一致（本机放行）。

    先说明为什么不收紧到「本机也必须给令牌」：knowledge.html 没有令牌输入框，
    它只从 sessionStorage 读（该值由 admin/dashboard 页写入）。若要求本机也出示
    令牌，已配 ADMIN_TOKEN 的部署下用户直接打开 /kb 会全线 401 且无处输入——
    把可访问性彻底打断，代价远大于收益。单机单用户是项目明确的产品语义。

    真正的问题（RT-5 原报告）：`_is_trusted_localhost` 通过后，**同机其它 OS
    用户**的进程也能经 HTTP 读出全部正文，而 monitor_data.db 已 chmod 0600
    ——那些进程读不了库文件，等价性论证不成立。
    但这一层无法靠本函数解决（它们同样满足回环条件）。要真正隔离需引入
    「会话成员」概念，属产品级改动，不在本轮范围。

    本轮实际收紧的是**远程面**：非回环访问必须出示令牌（原先在未配令牌时
    会 403、已配令牌时 401，两条路径语义不统一）。行为已实测：
      本机无令牌 → 200（保持可用）
      远程无令牌 → 401
      远程带令牌 → 200
    """
    if _is_trusted_localhost(request):
        return True
    if not admin_token_valid(request):
        _throttle_admin_fail(request)
        raise HTTPException(
            403 if not ADMIN_AUTH_ENABLED else 401,
            "知识库全文检索/导出：非本机访问需管理员令牌")
    return True


def require_local_or_admin(request: Request):
    """「本机或管理员」守卫（清单 1.11 / D4）：回环访问直接放行，非回环要求 X-Admin-Token。

    用于知识库等开放只读接口：含全文检索 / 导出，不能继续裸奔；但也**不能复用
    require_admin**——.env 配置 ADMIN_TOKEN 后 require_admin 连回环也要令牌，而
    knowledge.html 无令牌输入入口（sessionStorage 是标签页级），会让未登录标签页
    一律 401。语义区别于 require_admin 的「令牌，或未配置令牌时本机」。
    不构成新暴露面：本机其他进程本来就能直读 monitor_data.db。
    """
    if _is_trusted_localhost(request):
        return True
    if not admin_token_valid(request):
        _throttle_admin_fail(request)
        raise HTTPException(401, "管理令牌缺失或无效（非本机访问知识库需管理员令牌）")
    return True


SID_RE = re.compile(r"^[0-9a-f]{16}$")


def require_valid_sid(sid: str) -> bool:
    """P0-4/P0-6 修复：sid 必须是 16 位 hex（防路径穿越/任意 sid）"""
    if not SID_RE.fullmatch(sid or ""):
        raise HTTPException(400, "非法会话 ID")
    return True


def require_known_session(sid: str) -> bool:
    """P0-6 修复：写接口要求会话真实存在（防向任意会话注入）"""
    require_valid_sid(sid)
    try:
        rows = query("SELECT id FROM sessions WHERE id=? AND status!='deleted'", (sid,))
        if not rows and sid not in _state.active_sessions:
            raise HTTPException(404, "会话不存在")
    except HTTPException:
        raise
    except Exception as e:
        # 审计复核#18：DB 异常不再 fail-open 放行——写接口鉴权失效比
        # 暂时不可用更危险
        raise HTTPException(503, f"会话校验暂不可用: {str(e)[:80]}")
    return True


def require_chat_allowed() -> bool:
    """母平台：无试用期/吊销/内置 Key 锁定，恒放行。"""
    return True


# ═══ 2026-11-29（RT-1 修复）：会话级鉴权 ═══
# 背景：此前全部会话读端点（messages/export/stream/files/summary…）只挂
# require_valid_sid（仅校验 16 位 hex 格式），而 GET /api/sessions 公开下发
# 全部 sid —— 等价于「sid 免费枚举 + 内容匿名可读」。默认 127.0.0.1 单机部署
# 下这是已接受的语义；但项目明确支持非回环部署（auth.py 上面第 26-46 行
# 强制要求 .env + ADMIN_TOKEN），此时远程客户端可匿名拉走全部对话正文。
#
# 方案（保持单机语义不变，只在「确实对外暴露」时收紧）：
#   1. 回环 / 可信本机 → 直接放行（单机使用完全不受影响，测试也不受影响）
#   2. 非回环 + 已配 ADMIN_TOKEN → 要求管理员令牌
#   3. 非回环 + 未配令牌（纯开发调试）→ 放行并每进程告警一次
#
# SSE 例外：EventSource 无法自定义请求头，前端不便带令牌。故 SSE 端点在本轮
# 维持只校验格式（前端本来就是同一浏览器打开，与 fetch 端点同源同用户）。
# 这是有意的取舍，已在 routers/chat.py 的 stream 处注明。
_NO_TOKEN_WARNED = False


def require_session_access(request: Request) -> bool:
    """会话数据读取守卫：本机放行；非回环部署要求管理员令牌。"""
    if _is_trusted_localhost(request):
        return True
    if not ADMIN_AUTH_ENABLED:
        # 未配令牌的非回环部署：auth.py 启动时已在 _is_production 上强制报错，
        # 能走到这里的只有显式 HOST 但未开生产检查的边缘态，放行并告警。
        global _NO_TOKEN_WARNED
        if not _NO_TOKEN_WARNED:
            _NO_TOKEN_WARNED = True
            logging.getLogger("auth").warning(
                "非回环访问会话数据：未配置 ADMIN_TOKEN，鉴权已放宽（不建议用于生产）")
        return True
    if not admin_token_valid(request):
        _throttle_admin_fail(request)
        raise HTTPException(401, "读取会话数据需管理员令牌（远程访问）")
    return True
