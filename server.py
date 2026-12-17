#!/usr/bin/env python3
"""
weidai-roundtable — 支持任意 OpenAI 兼容协议模型的多智能体群聊协作
  python3 server.py → http://127.0.0.1:8899

审计修复#23：本文件已拆分为组装层——
  state.py            全局状态 + SSE 基础设施
  auth.py             鉴权依赖（require_admin / require_valid_sid / require_known_session）
  engine/prompts.py   提示词常量
  engine/identities.py 模型身份 + token 估算
  engine/strategy.py   策略默认值
  engine/grouprun.py   群聊引擎（run_groupchat / 回放 / 提示词覆盖）
  routers/            admin / chat / files / pages
"""
import asyncio  # P0：lifespan 优雅关闭使用 asyncio.wait_for/to_thread（此前漏导入，Ctrl+C 时 NameError）
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

# ═══ §七：logging 基础设施（此前全项目零 logging、204 处 print）═══
# 统一收口：print 输出的 stdout 由 uvicorn 重定向时也进此文件；轮转 5MB×3。
# 现有 print 调用点**渐进迁移**为 logger（不强制一次性替换）。
import logging
from logging.handlers import RotatingFileHandler

_logs_dir = Path(__file__).parent / "logs"
_logger = logging.getLogger("server")
try:
    _logs_dir.mkdir(exist_ok=True)
except OSError:
    # 并发/受限沙箱下目录可能已存在（exist_ok 未生效时的防御，不阻断启动）
    _logger.warning("日志目录创建失败（可能已存在或权限不足）: %s", _logs_dir)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(str(_logs_dir / "app.log"), maxBytes=5 * 1024 * 1024,
                            backupCount=3, encoding="utf-8"),
    ])

PROJECT_DIR = Path(__file__).parent
sys.path.insert(0, str(PROJECT_DIR))

# ═══ 环境变量加载 ═══
from dotenv import load_dotenv
load_dotenv(PROJECT_DIR / ".env")

# 2026-10-03：回环地址不走代理（httpx 会经 urllib.getproxies() 读 macOS **系统级代理**；
# 客户机若系统代理过期/失效，本机回环服务（如本地模型 localhost:11434）会被代理黑洞）。
# 显式设置过 NO_PROXY 的环境以环境为准（setdefault）。
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

# ═══ 组合与 re-export（tests 与既有调用方兼容）═══
from auth import (ADMIN_TOKEN, ADMIN_AUTH_ENABLED, SID_RE,
                  require_admin, require_valid_sid, require_known_session)
from config.settings import get_llm_config, get_model_identity, load_model_configs
from engine.grouprun import (run_groupchat, _db_replay_messages, _db_msg_count, _fmt_ts,
                             get_moderator_prompt_override, MODERATOR_PROMPT_KEY)
from engine.identities import get_identities, estimate_tokens
from engine.prompts import (AGENT_PROMPT, MODERATOR_PROMPT, DISPATCH_MODERATOR_PROMPT,
                            DISPATCH_AGENT_PROMPT)
from engine.strategy import DEFAULT_STRATEGY, get_global_strategy
from config.constants import VERSION
from monitor.db import init_db, query, async_write, restore_stale_sessions, start_cleanup_scheduler
from monitor import db as _monitor_db
from monitor.metrics import MetricsExporter
from state import (active_sessions, session_messages, session_status, session_cancel,
                   session_interj, session_pause, session_strategy, session_mod_pass,
                   session_wrapup_sent, session_alldone_sent, session_interj_pending,
                   session_ops, session_mod_name, session_mention_queue, session_pending_files,
                   session_directives, session_generation, task_boards, state_lock,
                   _locked_incr, push_sse, sse_buffers, sse_subscribers, sse_seq, UPLOAD_DIR,
                   session_threads, set_main_loop)
from task_manager import TaskBoard
from chat_engine import FAIL_PREFIX  # 兼容旧引用

init_db()

# ═══ 启动恢复（能力4）：上次进程遗留的 active 会话标记为 ended ═══
restore_stale_sessions()

# ═══ 已删除会话 30 天物理清理调度器 ═══
start_cleanup_scheduler()

# ═══ 审计修复#26：autogen 版本探测（0.4+ 打印兼容性警告）═══
from autogen_adapter import detect_version
detect_version()


@asynccontextmanager
async def lifespan(app):
    """P0-7：优雅关闭 — 取消所有会话 → 等待群聊线程退出 → 排空 DB 写队列"""
    # 2026-10-13（P1-16）：登记事件循环，供同步 def 处理器/后台线程经
    # state.push_sse_threadsafe 安全扇出（asyncio.Queue 不能跨线程操作）。
    set_main_loop(asyncio.get_running_loop())
    yield
    _logger.info("正在关闭：取消全部会话并排空数据库写队列…")
    for sid in list(session_status.keys()):
        session_cancel[sid] = True
        if session_pause.get(sid) is not None:
            session_pause[sid].clear()  # 解除暂停，让选人循环尽快走到取消检查
    # 审计复核#27：逐会话 join（每线程最多等 5s）替代固定 sleep(2)——
    # 在途消息尽量落库，避免 daemon 线程被直接强杀
    for sid, t in list(session_threads.items()):
        try:
            await asyncio.wait_for(asyncio.to_thread(t.join, 5), timeout=6)
        except Exception:
            pass
    # 第十一轮修复（P2-1）：把仍 active 的会话收尾为 ended（此前 SIGTERM 后 DB 残留
    # active，列表显示"进行中"，直到下次 kill -9 才被启动恢复修好）
    try:
        for _sid in list(active_sessions.keys()):
            _monitor_db.sync_write(
                "UPDATE sessions SET status='ended', ended_at=? WHERE id=? AND status='active'",
                (time.time(), _sid))
    except Exception as e:
        _logger.warning("关闭收尾会话失败（忽略）: %s", str(e)[:80])
    _monitor_db.shutdown(timeout=10)


# 请求模型（拆至 models.py，本文件 re-export 兼容）
from models import (ChatRequest, SessionCreate, InterjectRequest, TaskPatch, MessagePatch)


app = FastAPI(title="weidai-roundtable", version=VERSION, lifespan=lifespan)

# 2026-10-06 待办闭环：上传体量前置拒绝——原 20MB/1MB 上限只在处理器里检查，
# 而 multipart 由 Starlette 在进入处理器**之前**整包 spool（含落盘），超大请求
# 会先吃满磁盘/带宽再被 413。此中间件只看 Content-Length 头（零成本），超限直接
# 拒绝；无 Content-Length（chunked）仍由处理器内的限额读取兜底。
_UPLOAD_GUARD = (
    ("/files", 20 * 1024 * 1024 + 1024 * 1024),        # 会话文件：20MB + 1MB multipart 余量
    ("/api/skills/import", 1024 * 1024 + 256 * 1024),  # Skill 导入：1MB + 256KB 余量
)


@app.middleware("http")
async def upload_size_guard(request: Request, call_next):
    if request.method == "POST":
        _path = request.url.path
        for _suffix, _cap in _UPLOAD_GUARD:
            if _path.endswith(_suffix):
                _cl = (request.headers.get("content-length") or "").strip()
                if _cl.isdigit() and int(_cl) > _cap:
                    return JSONResponse(
                        {"detail": "请求体超过允许大小，已在读取前拒绝"}, status_code=413)
                break
    return await call_next(request)


# ═══ 2026-10-13（P0-4）：Host 防线（防 DNS rebinding）═══
# 攻击模型：恶意网页把自有域名解析到 127.0.0.1，浏览器即视为**同源**（不发 Origin、
# TCP 对端=127.0.0.1），于是对本服务拥有完整读写权——会话列表可枚举 → 删除会话
# （数据丢失）/ 触发群聊（烧 API 额度）/ 读取全部对话。
# 此前该防线只接在 auth._is_trusted_localhost 的 3 个调用点（admin/knowledge/snapshot），
# 大量会话写接口完全没有——故在此做**全局**兜底。判定规则：
#   1) Host 是回环字面量           → 放行（正常本机访问）
#   2) 对端 IP 不是回环            → 放行（真实远程客户端；rebinding 必然来自回环对端）
#   3) 其余（回环对端 + 陌生 Host）→ 400 —— 即 rebinding
# 同机反代部署（对端回环、Host 为公网域名）需显式设置 ALLOW_NONLOOPBACK_HOST=1，
# 此时安全边界应交给代理层鉴权；默认关闭 = fail-closed。
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1", "testserver"}
_LOOPBACK_PEERS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _host_only(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if h.startswith("["):                 # IPv6 字面量：[::1]:8900
        return h.split("]")[0] + "]"
    return h.split(":")[0]


@app.middleware("http")
async def host_guard(request: Request, call_next):
    host = _host_only(request.headers.get("host") or "")
    if host in _LOOPBACK_HOSTS:
        return await call_next(request)
    peer = (request.client.host if request.client else "") or ""
    if peer and peer not in _LOOPBACK_PEERS:
        return await call_next(request)
    if (os.getenv("ALLOW_NONLOOPBACK_HOST") or "").strip() == "1":
        return await call_next(request)
    _logger.warning("拒绝陌生 Host（疑似 DNS rebinding）: host=%r peer=%r", host, peer)
    return JSONResponse({"detail": "Host 不被允许"}, status_code=400)


# ═══ 挂载路由（审计修复#23：routers/ 拆分）═══
from routers import admin as admin_routes
from routers import chat as chat_routes
from routers import files as file_routes
from routers import knowledge as knowledge_routes
from routers import pages as page_routes
from routers import skills as skills_routes   # 批次六：Skill 管理

app.include_router(admin_routes.router)
app.include_router(chat_routes.router)
app.include_router(file_routes.router)
app.include_router(knowledge_routes.router)
app.include_router(skills_routes.router)
app.include_router(page_routes.router)

# re-export 供测试与外部调用（如 srv._after_task_op / srv._probe_backend）
from routers.admin import _probe_backend
from routers.chat import _after_task_op, _get_board


def main():
    import argparse, webbrowser
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not args.no_browser:
        t = threading.Timer(1.5, lambda: webbrowser.open(f"http://{args.host}:{args.port}"))
        t.daemon = True
        t.start()

    # 审计#44：banner 改为无边框简化输出——原固定宽度方框在端口/主机长度变化时
    # 中文全角与 ASCII 宽度不一致导致右边框错位，首次启动观感差
    # 2026-10-06：管理/监控行按功能清单显隐——裁剪副本不再打印已裁掉的入口
    # （此前恒打印，未勾选的副本点进去是 404）。母平台/清单未知 → 全显示。
    _admin_line = f"⚙️  管理: http://{args.host}:{args.port}/admin\n"
    _mon_line = f"📊  监控: http://{args.host}:{args.port}/dashboard\n"
    print(f"""
🤖  weidai-roundtable  v{VERSION}
    支持任意 OpenAI 兼容协议模型的多智能体群聊协作
🏠  群聊: http://{args.host}:{args.port}
{_admin_line}{_mon_line}""")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")

if __name__ == "__main__":
    main()
