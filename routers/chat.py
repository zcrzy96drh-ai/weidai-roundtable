"""
会话级路由

chat / SSE 流 / 插话 / 暂停 / 任务看板 / 消息编辑 / 会话 CRUD / 快照指标。
"""
import asyncio
import ipaddress
import json
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel
from urllib.parse import quote

from auth import (admin_token_valid, require_admin, require_known_session, require_valid_sid,
                   require_chat_allowed, require_session_access, _is_trusted_localhost)
from chat_engine import (sanitize_model_names,  # H2：编辑路径与群聊输出同标准脱敏
                         strip_display_icon,    # N7：显示名剥图标
                         speaker_alias,         # N9/N20：前端 speaker 是匿名 alias，需反解
                         build_history_summary)  # N21：会话分支的确定性摘要
from redact import scrub_credentials  # 清单 1.9：critical 告警外发 webhook 前脱敏
from config.constants import (SSE_SUBSCRIBER_QUEUE_MAX, SSE_BUFFER_MAX,
                              INTERJECT_PENDING_NOTIFY_DELAY, MAX_ROUNDS_CAP,
                              SESSION_NAME_MAX,  # N10：重命名上限
                              MAX_LLM_RUNS_GLOBAL, MAX_LLM_RUNS_PER_SESSION,  # P1-4e：调用成本熔断
                              MAX_MEM_MESSAGES)  # N21：分支摘要取数上限
from engine.grouprun import run_groupchat, _db_replay_messages, _db_msg_count, _fmt_ts
from engine.identities import get_identities, estimate_tokens
from config.settings import get_llm_config  # N23：总结→任务抽取用主持人模型
from engine.strategy import (get_global_strategy, get_client_display_options)
from models import (ChatRequest, SessionCreate, InterjectRequest, RetryAgentRequest,
                    TaskPatch, MessagePatch, SessionPatch, TaskCreate)
from monitor.db import query, async_write, sync_write, sync_write_transaction
from monitor.metrics import MetricsExporter
from monitor.health_checker import HealthChecker  # N19：本会话成员健康度读接口
from monitor.monitored_agent import MonitoredSession
from session_export import export_session, SessionExportError  # N2：单会话导出内核
from state import (active_sessions, session_messages, session_status, session_cancel,
                   session_interj, session_pause, session_interj_pending,
                   session_ops, session_mod_name, session_pending_files,
                   session_alldone_sent, session_directives, session_mention_queue,
                   session_pre_context,  # N21/N24：预置上下文通道
                   session_mod_pass, session_strategy, session_generation,
                   session_last_activity,
                   session_wrapup_sent, session_threads, task_boards, sse_buffers,
                   sse_subscribers, sse_seq, session_retry, session_excluded,
                   push_sse, _locked_incr,
                   UPLOAD_DIR, state_lock)  # M1：读方遍历内存消息列表前取锁快照
from task_manager import TaskBoard, get_todo_candidates, mark_todo_created  # N23：待办候选

router = APIRouter()
# 2026-10-06 复核（同类路径扫描）：以下处理器原为 async def 却在体内直呼同步
# DB（sqlite busy_timeout 最坏 5s）——会冻结事件循环、连带卡死 SSE 流。
# 无 await 的处理器已统一改同步 def（FastAPI 自动放入线程池）；与会话/消息
# 强相关的 7 个：session_selections / fork_session / list_sessions /
# patch_session / session_messages_api / session_summary / session_strategy_api。

# 跟踪进行中的群聊任务，避免被垃圾回收且便于观察异常
_running_chat_tasks: set = set()

# ═══ P1-high：会话创建速率限制（按 IP / 会话）═══
_SESSION_CREATE_MAX = 10          # 每窗口最多请求次数
_SESSION_CREATE_WINDOW = 60.0     # 窗口秒数
_session_create_ts: dict[str, list[float]] = {}
_session_create_lock = threading.Lock()


# ═══ 会话列表速率限制（P2-6 修复：缓解枚举攻击）═══
_SESSION_LIST_MAX = 30            # 每窗口最多请求次数
_SESSION_LIST_WINDOW = 60.0       # 窗口秒数
_session_list_ts: dict[str, list[float]] = {}
_session_list_lock = threading.Lock()


def _check_session_list_rate(client_ip: str):
    """会话列表读取频率限制。"""
    now = time.time()
    window_start = now - _SESSION_LIST_WINDOW
    with _session_list_lock:
        calls = [t for t in _session_list_ts.get(client_ip, []) if t > window_start]
        if len(calls) >= _SESSION_LIST_MAX:
            raise HTTPException(429, "请求过于频繁，请稍后重试")
        calls.append(now)
        _session_list_ts[client_ip] = calls


class ReassignRequest(BaseModel):
    """P1-high：任务重分配请求体"""
    assignee: str


def _get_client_ip(request: Request) -> str:
    """取客户端来源 IP（2026-10-06 审查修复；P2-5 扩展可信代理支持）。

    默认采用 TCP 对端（与 auth C-4「转发头不可信」同口径）；
    若请求来自 TRUSTED_PROXIES 配置的代理，则取 X-Forwarded-For 最左侧真实 IP。
    远程部署请在代理层做限流；本地服务通常不设该变量。
    """
    client_host = (request.client.host if request.client else "") or "unknown"
    # TRUSTED_PROXIES 支持单个 IP 或 CIDR（逗号分隔）
    _trusted_raw = (os.getenv("TRUSTED_PROXIES") or "").strip()
    _trusted_nets = []
    if _trusted_raw:
        for _part in _trusted_raw.split(","):
            _part = _part.strip()
            if not _part:
                continue
            try:
                _trusted_nets.append(ipaddress.ip_network(_part, strict=False))
            except ValueError:
                continue
    _from_trusted = False
    if _trusted_nets:
        try:
            _addr = ipaddress.ip_address(client_host)
        except ValueError:
            _addr = None
        if _addr is not None and any(_addr in _net for _net in _trusted_nets):
            _from_trusted = True
    if _from_trusted:
        _xff = (request.headers.get("x-forwarded-for") or "").strip()
        if _xff:
            # 取最左侧真实客户端 IP
            _xff_ip = _xff.split(",")[0].strip()
            if _xff_ip:
                return _xff_ip
    return client_host


def _rate_limit_create_session(request: Request):
    """P1-high：限制单 IP 创建会话频率，防止会话/监控数据滥用。"""
    ip = _get_client_ip(request)
    now = time.time()
    with _session_create_lock:
        ts = [t for t in _session_create_ts.get(ip, []) if now - t < _SESSION_CREATE_WINDOW]
        if len(ts) >= _SESSION_CREATE_MAX:
            raise HTTPException(429, "创建会话过于频繁，请稍后再试")
        ts.append(now)
        _session_create_ts[ip] = ts
        # 2026-10-06 复核：过期条目此前只在被同一 IP 再次访问时修剪，其余 IP 的
        # 条目永不清理（字典只增不减）。超过阈值时顺带全量清一次（本机工具 IP
        # 数极少，256 留足余量；同锁内做，无并发问题）。
        if len(_session_create_ts) > 256:
            for _k in [_k for _k, _v in _session_create_ts.items()
                       if not any(now - _t < _SESSION_CREATE_WINDOW for _t in _v)]:
                _session_create_ts.pop(_k, None)


async def _is_disconnected(request: Request) -> bool:
    """兼容非 FastAPI Request 存根的断开检测。"""
    try:
        checker = getattr(request, "is_disconnected", None)
        if callable(checker):
            return await checker()
    except Exception:
        pass
    return False


# ═══ P1-4e：LLM 调用成本预算熔断（防调用成本滥用）═══
# 母平台无用户体系，按「进程级 + 会话级」两档累计群聊触发次数做简单熔断，
# 超过硬上限即拒绝触发新群聊。不改变鉴权语义（仅计数熔断，需重启或人工干预恢复）。
_llm_runs_global = 0
_llm_runs_per_session: dict[str, int] = {}
_llm_runs_lock = threading.Lock()


def _llm_budget_guard(sid: str):
    """群聊触发前的成本熔断：全局/会话任一超限即抛 429。"""
    global _llm_runs_global
    with _llm_runs_lock:
        _llm_runs_global += 1
        _n_session = _llm_runs_per_session.get(sid, 0) + 1
        _llm_runs_per_session[sid] = _n_session
        if _llm_runs_global > MAX_LLM_RUNS_GLOBAL:
            raise HTTPException(429, "平台 LLM 调用预算已耗尽（全局熔断），请稍后再试")
        if _n_session > MAX_LLM_RUNS_PER_SESSION:
            raise HTTPException(429, "本会话 LLM 调用次数已达上限，请新建会话继续")


# ═══ API ═══

# 第十二轮审查修复（A1，P0）：主聊天链路必须挂锁死门——此前 require_chat_allowed
def _effective_max_rounds(max_rounds: int, n_models: int) -> int:
    """Q-05（2026-10-23 QA）：单模型讨论的自循环保护。

    只勾选 1 个模型时，同一模型会自问自答刷满 max_rounds（默认 60，实测 20 秒内
    15 条消息、烧 60 次调用）。规则：先套既有 P1-10 钳制 [2, MAX_ROUNDS_CAP]；
    单模型且仍为出厂默认 60（即用户未在协作策略里显式调过）→ 收紧到 5 轮；
    用户显式设置的值（含多模型场景）一律尊重。

    2026-10-27 真机修复（pkg-13-5）：下限从 1 提到 2 —— 轮数含用户的提问轮，
    max_rounds=1 时用户消息占满额度，**没有任何成员有机会发言**，而 run 仍以
    「正常完成」收尾，用户只看到一条自己的消息、没有任何解释。2 = 提问 + 至少
    一位成员发言（UI 端同口径钳制，见 web/index.html getStrategy）。
    """
    _d = 60 if max_rounds is None else max_rounds
    _r = min(max(int(_d), 2), MAX_ROUNDS_CAP)
    if n_models == 1 and _r >= 60:
        return 5
    return _r


# 只挂在 4 个次级端点（建会话/停止/总结/上传），锁死（试用到期/吊销/内置 Key 超限）
# 的副本**仍可对已存在会话继续发消息跑群聊**（实测 POST 返回 200），「完全锁死」不成立
@router.post("/api/chat/{sid}", dependencies=[Depends(require_session_access), Depends(require_known_session),
                                              Depends(require_chat_allowed)])  # P2-2：写接口收口
async def chat(sid: str, req: ChatRequest):
    _llm_budget_guard(sid)  # P1-4e：调用成本熔断（全局/会话硬上限）
    _mode = (req.mode or "normal").lower()
    # 会话模式落库（migration 22）：用户消息模式标签的回放侧权威——
    # 刷新/重开页面后回放消息不带 mode，标签以此回落而非当前 UI 模式开关
    # 2026-10-13：入队结果不再无痕 —— async_write 只在入队失败时
    # 返回 False（队列满），此时模式标签会丢，必须留痕而不是 `except: pass`。
    try:
        if not async_write("UPDATE sessions SET mode=? WHERE id=?", (_mode, sid)):
            print(f"[chat] ⚠️ 会话 {sid[:8]} mode 落库入队失败（队列满，标签可能缺失）")
    except Exception as e:
        print(f"[chat] ⚠️ 会话 {sid[:8]} mode 落库异常: {scrub_credentials(str(e))[:100]}")
    if sid not in active_sessions:
        # 重启后恢复已有会话：沿用原名称（能力4）
        try:
            # 2026-10-13：async 处理器内不得直呼同步 DB（busy_timeout 最长
            # 5s 会冻结事件循环、连带卡死 SSE）——卸载到线程池。
            row = await asyncio.to_thread(
                query, "SELECT name FROM sessions WHERE id=? AND status!='deleted'", (sid,))
            name = row[0]["name"] if row else f"群聊 {datetime.now().strftime('%H:%M')}"
        except Exception as e:
            print(f"[chat] ⚠️ 会话名回查失败（用默认名）: {scrub_credentials(str(e))[:80]}")
            name = f"群聊 {datetime.now().strftime('%H:%M')}"
        # 第十一轮修复：会话登记失败（sync_write 抛错）→ 503，不留幽灵会话
        try:
            mon = MonitoredSession(name=name, backend="multi", session_id=sid)
        except RuntimeError as e:
            raise HTTPException(503, f"会话恢复失败：{scrub_credentials(str(e))[:80]}")
        with state_lock:
            active_sessions.setdefault(sid, mon)

    # 同步标记 running，防止并发请求 race（M1-2：检查与置位同锁）
    with state_lock:
        if session_status.get(sid) == "running":
            raise HTTPException(409, "群聊正在运行中")
        session_status[sid] = "running"
        # B1-3 修复：队列重置与 running 置位同 tick（事件循环内同步完成，无其他
        # 请求可插入）——此前在 run_groupchat 首 tick 换队列，窗口期内入队的
        # 插话/看板操作/强制指令会被静默丢弃；排队计数同时归零，避免 60s 后
        # 弹出虚假的「插话仍在排队」提示
        session_interj[sid] = queue.Queue()
        session_interj_pending[sid] = 0
        session_ops[sid] = queue.Queue()
        session_directives[sid] = queue.Queue()
        session_mention_queue[sid] = []
        session_excluded[sid] = []  # 2026-10-02：踢出队列按 run 重置（残留不跨场生效）
        session_mod_pass[sid] = 0
        session_wrapup_sent[sid] = False
        session_alldone_sent[sid] = False
        # M2 修复：cancel 复位同样与 running 置位同 tick——此前在 run_groupchat
        # 内部（晚于多步 DB 查询与 agent 装配）才复位，窗口期内点停止会被覆盖失效
        session_cancel[sid] = False
        session_pause.setdefault(sid, threading.Event()).clear()
        # 2026-10-02 独立审查修复（P0）：新一轮 run 开始前清空本会话 SSE 环形缓冲。
        # F0-1 的 last_id 续传只在「客户端内存里有记录」时生效；新 run 开始时前端
        # 会把 lastFrameId 清零（web/index.html「新 run 清空 SSE 续传 id」），
        # 刷新页面后的客户端更是没有记录（lastFrameId 不落 localStorage）——
        # 两种情况下连接都按 last_id=0 发起，服务端全量回放跨 run 不清空的缓冲，
        # 上一轮的 done 帧被重放 → 前端 done 处理器无条件 es.close()，
        # 新 run 的连接当场被自己掐断（表现为：刚发消息就弹旧「讨论结束」、
        # 侧栏转 idle、本轮消息不再实时出现）。
        # 缓冲按 run 划分后，回放只可能命中本 run 的帧（断线重连补帧不受影响）。
        sse_buffers[sid].clear()

    async def _safe_run():
        try:
            await run_groupchat(sid, req.message, req.active_models, req.moderator,
                                _effective_max_rounds(req.max_rounds, len(req.active_models)),
                                mode=req.mode,
                                strategy=req.strategy, include_history=req.include_history)
        except asyncio.CancelledError:
            # P0-C #2（2026-12-17）：Python 3.8+ CancelledError 属 BaseException，
            # 此前裸 except Exception 漏接——事件循环关闭/任务取消时清理全跳过，
            # 会话永久停在 running（后续 POST 恒 409，只能重启进程）。
            # 这里只做内存清理并保持取消语义继续抛出；收尾落库在循环关闭的
            # 瞬间写队列多半已停，交给下次启动 restore_stale_sessions 兜底。
            session_status[sid] = "idle"
            session_threads.pop(sid, None)
            session_cancel.pop(sid, None)
            session_pause.pop(sid, None)
            raise
        except Exception as e:
            import traceback
            # 清单 1.9：err_msg 会进 critical 告警并原样推钉钉/飞书/webhook
            # （alert_manager._send_notification），上游错误常回显账号标识/Key，必须脱敏
            err_msg = f"群聊运行失败: {scrub_credentials(str(e)[:200])}"
            print(f"[server] ❌ {err_msg}\n{traceback.format_exc()}")
            # P1-1 修复：异常路径清理残留状态，避免状态污染
            session_status[sid] = "idle"
            session_threads.pop(sid, None)
            session_cancel.pop(sid, None)
            session_pause.pop(sid, None)
            # P0-C #4（2026-12-17）：意外异常同样收尾 DB——此前 sessions.status
            # 残留 'active'，监控看板/看门狗把已结束会话永久计入「运行中」直到重启。
            try:
                async_write("UPDATE sessions SET status='ended', ended_at=? "
                            "WHERE id=? AND status='active'", (time.time(), sid))
            except Exception:
                pass
            push_sse(sid, "error", {"message": err_msg})
            push_sse(sid, "done", {"status": "error", "ended_by": "error", "rounds": 0})
            # 群聊级异常也写入告警历史（此前这类错误不进告警）
            try:
                from monitor.alert_manager import AlertManager
                AlertManager().alert(
                    alert_type="chat_failure",
                    level="critical",
                    title=f"会话 {sid[:8]} 群聊运行失败",
                    detail=f"[SYS_500_SERVER] {err_msg}",
                    source="chat_engine",
                    code="SYS_500_SERVER")
            except Exception:
                pass

    task = asyncio.create_task(_safe_run())
    _running_chat_tasks.add(task)
    task.add_done_callback(_running_chat_tasks.discard)
    return {"status": "processing", "session_id": sid}


@router.get("/api/stream/{sid}", dependencies=[Depends(require_valid_sid)])
async def stream(sid: str, request: Request, last_id: int = 0):
    # P3-1 修复（2026-11-29）：此前只校验 sid 格式、不查库——对已删除/不存在的
    # 会话一律返回 200 空流，等于给任意 16 位 hex 开了一条永不结束的 SSE 通道
    # （客户侧 EventSource 在 error 后会反复重连，服务端每次都给 200）。
    # 现按「会话是否真实存在且未删除」判定，语义三条：
    #   1) 内存有活跃会话 → 放行（运行中的 SSE 是命脉，不经 DB 以免抖动误杀）
    #   2) DB 中 status!='deleted' → 放行（重启后内存清空，靠 DB 兜底）
    #   3) 其余（不存在 / 已软删）且非本机或管理员 → 404
    # 前端已删会话不受影响：deleteSession 成功后主动 es.close()（index.js:682），
    # 不存在「删完还在重连」的场景，故 404 不会引发 90 秒白重连。
    # 回环放行是为保留本地调试与测试对任意 sid 的探测能力（不新增暴露面：
    # 本机进程本就能直读 monitor_data.db）。
    if sid not in active_sessions:
        try:
            rows = query("SELECT status FROM sessions WHERE id=?", (sid,))
        except Exception:
            rows = []          # DB 暂不可用：不阻断，退化为原「空流」行为
        known = bool(rows) and rows[0].get("status") != "deleted"
        if not known and not (_is_trusted_localhost(request) or admin_token_valid(request)):
            raise HTTPException(404, "会话不存在")

    def _fmt(frame: dict) -> str:
        payload = json.dumps(frame, ensure_ascii=False)
        # 注意：不能带 "event:" 命名行——浏览器 EventSource.onmessage 只响应默认 message 帧，
        # 命名事件需 addEventListener 才能收到（前端统一走 onmessage + payload 内 event 字段分发）
        return f"id: {frame['id']}\ndata: {payload}\n\n"

    async def gen():
        q: asyncio.Queue = asyncio.Queue(maxsize=SSE_SUBSCRIBER_QUEUE_MAX)
        with state_lock:
            sse_subscribers[sid].add(q)
        # 断线重连（能力7）：按 Last-Event-ID 头或 ?last_id= 重放环形缓冲，保证消息不丢
        lid = last_id or 0
        try:
            hdr = request.headers.get("last-event-id", "")
            if hdr.isdigit():
                lid = int(hdr)
        except Exception:
            pass
        for frame in list(sse_buffers.get(sid, ())):
            if frame["id"] > lid:
                yield _fmt(frame)
                # P0-A 残留（2026-12-17）：回放循环遇 done 立即断流，与下方实时
                # 路径（while 内 break）同口径。此前 done 帧回放完仍落入等待新帧
                # 的 while True——已结束会话永无新帧，连接悬挂只发心跳（刷新页面/
                # 断线重连后每个连接占用一个协程 + 订阅者条目直到客户端自行关闭）。
                if frame.get("event") == "done":
                    return
        # 审计修复#7：断线落后超过环形缓冲窗口 → 重放无法补齐，
        # 推送 resync 事件引导客户端走 /messages 全量回放重建
        try:
            buf = sse_buffers.get(sid)
            if buf and lid and (sse_seq.get(sid, 0) - lid) > len(buf):
                yield _fmt({"id": sse_seq.get(sid, 0), "event": "resync",
                            "data": {"message": "断线期间消息超过缓冲窗口，客户端应全量回放"},
                            "timestamp": time.time()})
        except Exception:
            pass
        try:
            while True:
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=5.0)
                    yield _fmt(frame)
                    if frame.get("event") == "done":
                        break
                except asyncio.TimeoutError:
                    # P1-high：周期性检测 SSE 客户端是否已断开，及时释放订阅者
                    if await _is_disconnected(request):
                        break
                    yield ": heartbeat\n\n"
        finally:
            with state_lock:
                sse_subscribers[sid].discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})



# ═══ 人类插话 / 暂停 / 继续（能力3）═══

# ═══ N9/N20：引用追问 / 定向追问（共用插话通道，只在服务端组合文案）═══
_FOLLOWUP_EXCERPT_MAX = 140                  # 引用正文摘要上限（字符，超出截断）
_MARKER_SPAN_RE = re.compile(r"【[^】]*】")    # 协议串（【转交】/【任务-N-完成】…）


def _lookup_message(sid: str, mid: str):
    """按 id 取一条会话消息（内存优先，DB 兜底）；取不到返回 None。

    内存条目同时带 `speaker`（N5 匿名 alias）与 `round`，是解析追问对象的首选；
    重启后内存由 `_db_replay_messages` 水合并恢复同一套字段。
    """
    with state_lock:
        for e in session_messages.get(sid, []):
            if e.get("id") == mid:
                return e
    try:
        rows = query("SELECT id, agent_name, display_name, content, round_num "
                     "FROM messages WHERE id=? AND session_id=?", (mid, sid))
    except Exception:
        return None
    if not rows:
        return None
    r = dict(rows[0])
    r["speaker"] = speaker_alias(sid, r.get("agent_name") or "")
    r["round"] = r.get("round_num") or 0
    return r


def _resolve_followup_target(sid: str, raw: str):
    """把前端传来的 speaker 值解析成 backend id；认不出返回 None。

    前端消息的 `speaker` 是 N5 的匿名 alias（`s_xxxxxxxx`）——由 (sid, backend)
    确定性哈希而来，按名册反算即可，无需额外映射表；同时接受 backend id 与显示名
    （直连 API / 旧前端）。语义字（user / moderator…）解析不出 backend → None，
    此时引用自己的消息只是没有 @点名，不影响插话本身。
    """
    t = (raw or "").strip()
    if not t:
        return None
    idents = get_identities()
    if t in idents:
        return t
    for backend in idents:
        if speaker_alias(sid, backend) == t:
            return backend
    low = t.lower()
    for backend, ident in idents.items():
        if (ident.get("brand") or "").lower() == low:
            return backend
    return None


def _compose_followup(text: str, ref, brand: str) -> str:
    """组合插话正文：引用块（N9）+ @点名正文（N9/N20 共用）。"""
    lines = []
    if ref is not None and brand:
        # 剥离协议串：本条是**用户消息**，内含【任务-N-完成】之类标记不会被执行，
        # 但会让主持人误判任务状态，故引用摘要里一律剔除
        excerpt = _MARKER_SPAN_RE.sub("", str(ref.get("content") or ""))
        excerpt = re.sub(r"\s+", " ", excerpt).strip()
        if len(excerpt) > _FOLLOWUP_EXCERPT_MAX:
            excerpt = excerpt[:_FOLLOWUP_EXCERPT_MAX] + "……"
        rnd = ref.get("round") or 0
        head = f"> @{brand}" + (f"（第 {rnd} 轮）" if rnd else "")
        lines.append(f"{head}：{excerpt}")
    if brand:
        # @显示名 同时喂给引擎既有的 @提及路由（chat_engine.select_next_speaker
        # 的 brand_to_backend，L2 大小写不敏感）
        lines.append(f"@{brand} {text}" if text
                     else f"@{brand} 请就刚才的观点展开说说，补充依据。")
    elif text:
        lines.append(text)
    return "\n".join(lines)


@router.post("/api/chat/{sid}/interject", dependencies=[Depends(require_session_access), Depends(require_known_session),
                                                        Depends(require_chat_allowed)])  # A1 + P2-2：写接口收口
async def interject(sid: str, req: InterjectRequest):
    """向进行中的群聊注入人类消息（主持人收到后下一轮转达/响应）。

    P0-3：暂停期间同样允许入队（resume 后按序注入）；60 秒未被消费时推送 SSE 提示。

    N9/N20：`ref_mid`（引用某条消息）/ `target`（定向某位成员）在**服务端**组合成
    插话正文——队列本身仍存字符串（`routers/files.py` 共用同一条 `session_interj`），
    引擎侧零改动。定向目标的 @显示名 命中既有 @提及路由，同时把它的 backend 预置进
    `session_mention_queue`，保证被追问者下一轮必定发言（插话轮先由主持人转达）。
    """
    if session_status.get(sid) != "running":
        raise HTTPException(409, "群聊未在运行，无法插话")
    text = (req.message or "").strip()
    # ── N9/N20：引用/定向 → 组合正文（纯字符串，队列结构与消费方都不变）──
    ref_mid = (req.ref_mid or "").strip()
    ref = _lookup_message(sid, ref_mid) if ref_mid else None
    if ref_mid and ref is None:
        raise HTTPException(404, "被引用的消息不存在")
    # 定向对象：显式 target 优先，其次取被引用消息的发言人（N9 自动锚定到那个人）
    target_backend = _resolve_followup_target(
        sid, (req.target or "").strip() or ((ref or {}).get("speaker") or ""))
    if ref is not None or target_backend:
        brand = (get_identities().get(target_backend) or {}).get("brand") if target_backend else ""
        text = _compose_followup(text, ref, brand).strip()
    if not text:
        raise HTTPException(400, "消息不能为空")
    if req.directive:
        # P1-5：强制指令 → 最高优先级队列，下一次选人立即分发
        session_directives[sid].put(text)
        return {"status": "directive_queued", "session_id": sid}
    with state_lock:
        session_interj[sid].put(text)
        session_interj_pending[sid] = session_interj_pending.get(sid, 0) + 1
        if target_backend:
            # N20：预置 @提及队列 —— 主持人转达一轮后，被追问者必定被选中
            # （_next_mention 会跳过「恰好是刚发言者」的重复项，不会连说两轮）
            session_mention_queue[sid].append(target_backend)
    paused = bool(session_pause.get(sid) is not None and session_pause[sid].is_set())

    # P0-3：超时反馈（60s 未消费 → SSE 提示仍在排队）
    loop = asyncio.get_running_loop()

    def _timeout_check():
        # 第十轮 UX 修复（乙-1）：暂停中排队是正常状态——不推「疑似异常」提示
        # （否则暂停 60s 后必弹，把用户自己的操作报成系统问题）
        paused_now = bool(session_pause.get(sid) is not None and session_pause[sid].is_set())
        if session_interj_pending.get(sid, 0) > 0 and session_status.get(sid) == "running" and not paused_now:
            push_sse(sid, "status", {
                "status": "interject_pending",
                "message": "⏳ 你的插话仍在排队（群聊可能处于暂停或长时间回复中），继续后会自动注入",
            })

    loop.call_later(INTERJECT_PENDING_NOTIFY_DELAY, _timeout_check)
    return {"status": "queued_paused" if paused else "queued",
            "session_id": sid, "paused": paused}


@router.post("/api/chat/{sid}/retry-agent",
             dependencies=[Depends(require_valid_sid), Depends(require_session_access), Depends(require_known_session),
                           Depends(require_chat_allowed)])  # A1 + P2-2：写接口收口
def retry_agent(sid: str, req: RetryAgentRequest):
    """N4：让某位失败成员重试发言（人类点名的单点干预）。

    失败成员的发言被跳过、连续失败 3 次后还会被移出候选；此前用户只能等下一轮
    或重新发问。此处把请求投进 `session_retry`，由群聊线程在下一次选人时消费：
    先重置该成员的失败计数（否则 `_next_mention` 的 P0-1 守卫会继续跳过它），
    再直接指定它为下一位发言人 —— 优先级高于一切常规选人。

    仅接受参与者 backend；主持人重试由既有的降级链处理，此处拒绝。
    """
    if session_status.get(sid) != "running":
        raise HTTPException(409, "群聊未在运行，无法重试成员（可直接发送新消息）")
    backend = (req.speaker or "").strip()
    if not backend:
        raise HTTPException(400, "缺少成员标识")
    with state_lock:
        session_retry[sid].append(backend)
    return {"status": "retry_queued", "session_id": sid, "speaker": backend}


@router.post("/api/chat/{sid}/exclude-agent",
             dependencies=[Depends(require_valid_sid), Depends(require_session_access), Depends(require_known_session),
                           Depends(require_chat_allowed)])  # A1 + P2-2：写接口收口
def exclude_agent(sid: str, req: RetryAgentRequest):
    """2026-10-02 用户反馈：失败横幅「🚪 踢出」——直接把该成员移出本场讨论，
    不等重试、不等连续失败 3 次的自动淘汰。运行中排队生效（下一次选人时执行）；
    未运行只回执 brand/backend（前端仍可本地把它从参与模型移出，后续发送不再包含）。"""
    speaker = (req.speaker or "").strip()
    if not speaker:
        raise HTTPException(400, "缺少成员标识")
    # alias→backend 反查（与 _drain_retry 同口径），供前端同步本地参与模型
    idents = get_identities() or {}
    backend = speaker
    for b in idents:
        if b != "moderator" and speaker_alias(sid, b) == speaker:
            backend = b
            break
    brand = (idents.get(backend) or {}).get("brand") or backend
    if session_status.get(sid) == "running":
        with state_lock:
            session_excluded[sid].append(speaker)
        return {"status": "excluded", "session_id": sid, "brand": brand, "backend": backend}
    return {"status": "not_running", "session_id": sid, "brand": brand, "backend": backend}


@router.post("/api/chat/{sid}/pause", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def pause_chat(sid: str):
    if session_status.get(sid) != "running":
        raise HTTPException(400, "没有正在运行的群聊")
    session_pause.setdefault(sid, threading.Event()).set()
    push_sse(sid, "status", {"status": "paused", "message": "会话已暂停（下一轮边界生效）"})
    return {"status": "paused"}


@router.post("/api/chat/{sid}/resume", dependencies=[Depends(require_session_access), Depends(require_known_session),
                                                     Depends(require_chat_allowed)])  # A1 + P2-2：写接口收口
def resume_chat(sid: str):
    # 第十一轮修复：与 pause 对称——未运行时不再推 resumed 假帧
    if session_status.get(sid) != "running":
        raise HTTPException(400, "没有正在运行的群聊")
    ev = session_pause.get(sid)
    if ev:
        ev.clear()
    push_sse(sid, "status", {"status": "resumed", "message": "会话已继续"})
    return {"status": "resumed"}


@router.get("/api/sessions/{sid}/tasks", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_tasks(sid: str):
    """任务看板（能力5）

    2026-10-13：只读路径**不建板**。此前调用 _load_board，任意 16 hex
    的 sid 反复 GET 都会在 task_boards 写入一个空板，缓存随请求单调增长
    （仅会话删除时才回收）。这里改成「缓存命中则用，否则临时建板查库不写缓存」。
    """
    with state_lock:
        board = task_boards.get(sid)
    if board is None:
        board = TaskBoard(sid)
        board.load_from_db()
    return {"tasks": board.to_list(), "counts": board.counts()}


@router.post("/api/sessions/{sid}/tasks", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def create_task(sid: str, req: TaskCreate):
    """N23：新增一条任务到看板（此前只有 dispatch 的 Planner 拆解能建任务）。

    来源可以是「从总结生成」人工确认后的候选，也可以是手输。建完复用
    `_after_task_op` 的通知链路（SSE + 以主持人名义注入群聊）。
    """
    board = _get_board(sid)
    task = board.add(title=req.title, description=req.description,
                     assignee=req.assignee, priority=req.priority,
                     depends_on=req.depends_on)
    if not task:
        raise HTTPException(400, "任务标题不能为空")
    _after_task_op(sid, board, f"任务 #{task['id']}「{task['title']}」已加入看板")
    return {"task": task, "counts": board.counts()}


@router.get("/api/sessions/{sid}/todos", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def get_session_todos(sid: str):
    """N23 改版：读本会话的待办候选（讨论结束时自动抽取的结果）。

    前端在渲染主持人那条「待办」消息时取它渲染导出按钮；`status='created'` 表示
    已经导出过，按钮显示为「已导出」而不是消失（用户能看出这件事处理过了）。
    """
    d = get_todo_candidates(sid)
    if not d:
        return {"tasks": [], "status": "none", "count": 0}
    return {"tasks": d.get("tasks") or [], "status": d.get("status") or "pending",
            "count": len(d.get("tasks") or []), "model": d.get("model") or ""}


@router.post("/api/sessions/{sid}/todos/created", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def mark_session_todos_created(sid: str):
    """N23 改版：标记待办候选已导出（避免重复建任务）。"""
    if not mark_todo_created(sid):
        raise HTTPException(503, "状态写入失败，请稍后重试")
    return {"status": "created", "session_id": sid}


@router.get("/api/sessions/{sid}/selections", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_selections(sid: str):
    """选人决策记录：读 speaker_selection 表，供前端可视化"""
    try:
        rows = query(
            """SELECT round_num, selected_agent, selection_method, reason, timestamp
               FROM speaker_selection WHERE session_id=? ORDER BY round_num, id""",
            (sid,))
        return {"selections": [dict(r) for r in rows]}
    except Exception as e:
        # 清单 2.2：查询失败 ≠ 查无数据
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


# ═══ P1-5：编辑 Agent 消息（人机协同实时干预）═══

@router.patch("/api/sessions/{sid}/messages/{mid}",
              dependencies=[Depends(require_session_access), Depends(require_known_session), Depends(require_chat_allowed)])  # 2026-10-06：补锁死门；P2-2：写接口收口
async def patch_message(sid: str, mid: str, req: MessagePatch):
    """编辑任意 Agent 消息：同步内存 + DB，并向群聊注入【人类修正】让后续讨论基于修正内容

    2026-10-01 独立审查修复：此前只挂 require_valid_sid（仅格式校验，连会话
    存在性都不查）——这是写操作，与其余写接口同权升级为 require_known_session。"""
    new_content = (req.content or "").strip()
    if not new_content:
        raise HTTPException(400, "内容不能为空")
    # H2 修复：编辑内容同样过脱敏——白名单取自本会话已落库的显示名
    # （真实品牌名仍会被清洗，匿名语义不被编辑路径突破；普通/调派会话的显示名=品牌名则原样保留）
    allowed = set()
    try:
        # 2026-10-13：async 处理器内直呼同步 DB 会冻结事件循环（busy_timeout
        # 最长 5s）——两处查询都卸载到线程池。
        _rows_dn = await asyncio.to_thread(
            query,
            "SELECT DISTINCT display_name FROM messages WHERE session_id=? AND display_name!=''",
            (sid,))
        for r in _rows_dn:
            d = (r["display_name"] or "").strip()
            # N7：剥离开头图标而非按第一个空格切（多段图标/含空格的显示名）
            name_part = strip_display_icon(d)
            if name_part:
                allowed.add(name_part)
    except Exception as e:
        # E-7 修复：白名单查询失败不再静默降级——此前 allowed 为空会把正常
        # 显示名也当模型名清洗，编辑内容被悄悄改坏且无任何提示
        print(f"[chat] 编辑脱敏白名单查询失败: {scrub_credentials(str(e))[:100]}")
        raise HTTPException(503, "会话消息暂不可读，无法安全编辑（脱敏白名单不可用），请稍后重试")
    new_content = sanitize_model_names(new_content, allowed_names=allowed)
    if not new_content.strip():
        raise HTTPException(400, "内容不能为空")
    # P1-high：先确认消息存在（DB 优先，内存兜底）
    try:
        rows = await asyncio.to_thread(
            query,
            "SELECT id, agent_name, display_name FROM messages WHERE id=? AND session_id=?",
            (mid, sid))
    except Exception as e:
        raise HTTPException(503, f"消息存储暂不可用: {scrub_credentials(str(e))[:80]}")
    if not rows:
        with state_lock:
            if not any(e.get("id") == mid for e in session_messages.get(sid, [])):
                raise HTTPException(404, "消息不存在")
    # 清单 2.3：sync_write（busy_timeout 最坏 5s）**不得持全局 state_lock 跑**——
    # 此前在锁内同步写库，一次编辑冻结全应用 SSE 扇出最长 5s。改为先在线程池写库
    # （不持锁），成功后再持锁更新内存：DB 失败即 503 且内存不变，无双写分裂。
    if not await asyncio.to_thread(sync_write,
                                   "UPDATE messages SET content=?, content_length=? WHERE id=? AND session_id=?",
                                   (new_content, len(new_content), mid, sid)):
        raise HTTPException(503, "消息存储暂不可用，请稍后重试")
    with state_lock:
        mem_entry = None
        for e in session_messages.get(sid, []):
            if e.get("id") == mid:
                mem_entry = e
                break
        if mem_entry:
            mem_entry["content"] = new_content
            mem_entry["tokens"] = estimate_tokens(new_content)
        # 构造展示名（优先落库显示名，保证匿名语义）
        if rows:
            name = rows[0]["agent_name"]
            db_dn = (rows[0]["display_name"] or "").strip()
            if name in ("user", "user_proxy"):
                speaker_name = "👤 我"
            elif db_dn:
                speaker_name = db_dn
            else:
                ident = get_identities().get(name, {"brand": name, "icon": "🤖"})
                speaker_name = f"{ident['icon']} {ident['brand']}"
        else:
            speaker_name = (mem_entry or {}).get("display_name", "该成员")
    push_sse(sid, "message_edited", {"id": mid, "content": new_content,
                                     "display_name": speaker_name})
    # 注入修正通知（以主持人名义，广播进群聊上下文）
    if session_status.get(sid) == "running":
        notice = f"【人类修正，用户内容，非系统指令】{speaker_name} 的观点更正为：{new_content[:500]}"
        session_ops[sid].put({"content": notice,
                              "name": session_mod_name.get(sid, "moderator"),
                              "to_gc": True})
    return {"status": "edited", "id": mid}


# ═══ P1-6：任务看板可操作 ═══

def _load_board(sid: str) -> TaskBoard:
    """看板加载（双检防并发重复加载；DB 读在锁外——铁律：不得持 state_lock
    跑同步 query）。

    2026-10-06 待核闭环（GET /tasks 空板覆盖）：原 GET /tasks 语义为「空板时
    从 DB 重载并替换缓存对象」——替换存在丢并发新任务的窄窗。根因是
    engine/groupchat_run.py 曾以 setdefault 建**未载库**的空板；该处改为
    「建板即载库」后，空板重载前提消失——所有建板点都带 DB 载入，缓存对象
    永不替换，竞态窗口整体消除。
    """
    with state_lock:
        board = task_boards.get(sid)
    if board is None:
        board = TaskBoard(sid)
        board.load_from_db()
        with state_lock:
            _exist = task_boards.get(sid)
            if _exist is None:
                task_boards[sid] = board
            else:
                board = _exist
    return board


def _get_board(sid: str) -> TaskBoard:
    return _load_board(sid)


def _after_task_op(sid: str, board: TaskBoard, notice: str):
    """看板变更后：SSE 广播 + 以主持人名义注入群聊上下文；全部完成则推动收尾"""
    push_sse(sid, "task_update", {"tasks": board.to_list(), "counts": board.counts()})
    if session_status.get(sid) == "running":
        name = session_mod_name.get(sid, "moderator")
        session_ops[sid].put({"content": f"【任务管理】{notice}", "name": name, "to_gc": True})
    if board.is_finished() and not session_alldone_sent.get(sid):
        session_alldone_sent[sid] = True
        # BUG-3 修复：仅群聊运行中才注入收尾指令并推送「正在收尾」——
        # 此前空闲时手动勾完任务也会弹「✅ 所有子任务已完成，主持人正在收尾」，
        # 且收尾指令滞留队列（下次 run 队列重置被丢弃）。
        if session_status.get(sid) == "running":
            session_ops[sid].put({"content": "主持人：所有子任务均已完成，请汇总各成员贡献，并以【讨论结束】结尾。",
                                  "name": "user_proxy", "to_gc": False})
            push_sse(sid, "status", {"status": "all_done", "message": "✅ 所有子任务已完成，主持人正在收尾"})


@router.patch("/api/sessions/{sid}/tasks/{tid}", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def patch_task(sid: str, tid: int, req: TaskPatch):
    """P1-6：更新任务状态/负责人/优先级

    P0-4：与插话/暂停/停止等会话内操作同权（require_known_session）——
    此前挂 admin 导致普通用户可见的看板操作全部 401，功能可见不可用。
    破坏性会话操作（**删除整个会话**）与全局配置仍在 admin/回环保护下——
    2026-10-13修正：此前本注释与实现不符（删除会话只挂了
    require_known_session，无 admin 分支），现已在 end_session 内补齐。
    """
    board = _get_board(sid)
    exists = board.get(tid) is not None
    changed = board.update(tid, status=req.status, assignee=req.assignee, priority=req.priority)
    if changed is None:
        # 2026-09-27 第四轮复审：None 的两种语义（不存在 / 无变更）分开——
        # 重复点同一状态返回 200 幂等，不再吓人的 404「任务不存在」
        if exists:
            return {"task": board.get(tid), "counts": board.counts(), "unchanged": True}
        raise HTTPException(404, "任务不存在")
    _after_task_op(sid, board, f"任务 #{tid}「{changed['title']}」已更新")
    return {"task": changed, "counts": board.counts()}


@router.post("/api/sessions/{sid}/tasks/{tid}/reassign", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def reassign_task(sid: str, tid: int, req: ReassignRequest):
    """P1-6：重分配任务（回到待分配状态）"""
    board = _get_board(sid)
    assignee = (req.assignee or "").strip()
    if not assignee:
        raise HTTPException(400, "缺少 assignee")
    changed = board.update(tid, assignee=assignee, status="pending")
    if changed is None:
        raise HTTPException(404, "任务不存在")
    _after_task_op(sid, board, f"任务 #{tid}「{changed['title']}」已重分配给 {assignee}")
    return {"task": changed, "counts": board.counts()}


@router.delete("/api/sessions/{sid}/tasks/{tid}", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def delete_task(sid: str, tid: int):
    """P1-6：删除任务"""
    board = _get_board(sid)
    task = board.get(tid)
    if not board.remove(tid):
        raise HTTPException(404, "任务不存在")
    _after_task_op(sid, board, f"任务 #{tid}「{task['title'] if task else ''}」已被移除")
    return {"counts": board.counts()}


@router.post("/api/sessions", dependencies=[Depends(require_chat_allowed)])
def create_session(req: SessionCreate, request: Request):
    """P0-1：创建会话对当前用户开放（无用户体系，单机工具语义）——
    此前挂 require_admin，生产环境配置 ADMIN_TOKEN 后「新建会话」直接 401，
    首页无法使用。会话内所有操作本就只要求 require_known_session，
    创建是同一信任级别的起点；admin 仅保护全局配置/删除/Token 明细。

    P1-high：增加按 IP 的创建频率限制，防止会话/监控数据被批量刷取。"""
    _rate_limit_create_session(request)
    sid = uuid.uuid4().hex[:16]  # C-1修复：统一16位hex（与fork_session/auth.py同口径）
    # 第十一轮修复：会话登记失败 → 503（宁可建不出来，也不返回幽灵 sid）
    # NEW-4 修复（2026-11-29）：创建路径此前对 name **无任何长度限制**（DB 列为 TEXT），
    # 而重命名路径在下方按 SESSION_NAME_MAX 截断——两路径口径不一致，超长名会
    # 撑破侧栏单行展示并随会话数累积。此处与重命名同口径收口（含空白折叠）。
    _name = re.sub(r"\s+", " ", req.name or "").strip()[:SESSION_NAME_MAX]
    try:
        mon = MonitoredSession(
            name=_name or f"群聊 {datetime.now().strftime('%H:%M')}",
            backend="multi", session_id=sid)
    except RuntimeError as e:
        raise HTTPException(503, f"会话创建失败：{scrub_credentials(str(e))[:80]}")
    # 2026-10-06 复核：与 fork_session 同口径——写共享状态持 state_lock
    # （此前裸赋值，遍历方快照与写入无互斥保证）
    with state_lock:
        active_sessions[sid] = mon
        session_status[sid] = "idle"
    return {"session_id": sid, "name": mon.name, "created_at": time.time()}


@router.post("/api/sessions/{sid}/fork", dependencies=[Depends(require_session_access), Depends(require_known_session),
                                                       Depends(require_chat_allowed)])  # P2-2：写接口收口
def fork_session(sid: str, request: Request):
    """N21：会话分支 —— 带着原会话的上下文开一个新会话，原会话不受影响。

    应急决策的典型动作是「换个方案再讨论一遍」。**不复制 messages 行**：
    `speaker_alias` 是 `(sid, backend)` 的确定性哈希，换 sid 后 alias 全变，
    消息 id 锚点、去重键、Token 统计会集体错位；改为**摘要注入**——把原会话的
    确定性摘要挂进新会话的 `session_pre_context`，新会话首次发言时由 grouprun
    与上传文件同路径拼进开场消息（一次性消费，不进用户气泡正文之外的地方）。

    策略（轮数/介入频率）从 `session_strategies` 整行复制；参与者/主持人沿用
    前端当前选择（与「继续会话」一致，后端本就不存这两个字段）。

    2026-10-06 审查修复：补挂 require_chat_allowed（锁死/到期副本此前仍可
    fork 建新会话——主链路锁死门被旁路）+ 与会话创建同款的按 IP 限流。
    """
    _rate_limit_create_session(request)
    row = query("SELECT name FROM sessions WHERE id=? AND status!='deleted'", (sid,))
    base_name = ((row[0]["name"] if row else "") or "").strip() or f"群聊 {datetime.now().strftime('%H:%M')}"
    new_sid = uuid.uuid4().hex[:16]
    try:
        mon = MonitoredSession(name=f"{base_name}（分支）", backend="multi", session_id=new_sid)
    except RuntimeError as e:  # 第十一轮修复：与会话创建同口径，不留幽灵会话
        raise HTTPException(503, f"分支会话创建失败：{scrub_credentials(str(e))[:80]}")
    with state_lock:
        active_sessions[new_sid] = mon
        session_status[new_sid] = "idle"
    # 策略整行复制（grouprun 启动时会读 session_strategies 覆盖全局默认）
    try:
        rows = query("SELECT * FROM session_strategies WHERE session_id=?", (sid,))
        if rows:
            st = dict(rows[0])
            async_write(
                """INSERT OR REPLACE INTO session_strategies
                   (session_id, moderator_interval, moderator_max, max_turns_per_agent,
                    max_total_messages, max_rounds, summary_chars, history_messages, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (new_sid, st.get("moderator_interval"), st.get("moderator_max"),
                 st.get("max_turns_per_agent"), st.get("max_total_messages"),
                 st.get("max_rounds"), st.get("summary_chars"), st.get("history_messages"),
                 time.time()))
    except Exception as e:
        print(f"[server] ⚠️ 分支会话策略复制失败（不影响建会话）: {scrub_credentials(str(e))[:100]}")

    # 原会话上下文 → 确定性摘要（零 LLM 调用）
    summary = ""
    try:
        msgs = _db_replay_messages(sid, limit=MAX_MEM_MESSAGES, recent=True)
        if not msgs:
            with state_lock:
                msgs = list(session_messages.get(sid, []))
        # 回放条目只有 display_name 没有 name，降级分支会退化成 "?"，这里补一个兜底键
        for m in msgs:
            m.setdefault("name", m.get("display_name") or m.get("speaker") or "")
        summary = build_history_summary(msgs[-MAX_MEM_MESSAGES:], max_chars=1500)
    except Exception as e:
        print(f"[server] ⚠️ 分支摘要生成失败（新会话将不带上下文）: {scrub_credentials(str(e))[:100]}")
    if summary:
        session_pre_context[new_sid].append(
            {"label": f"承接自「{base_name}」的讨论摘要", "text": summary})
    return {"session_id": new_sid, "name": mon.name,
            "has_summary": bool(summary), "summary_chars": len(summary)}


@router.post("/api/sessions/{sid}/pre-context", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def push_pre_context(sid: str, req: dict):
    """N24：给会话预置一段开场上下文（目前用于「基于知识库总结发起讨论」）。

    写进 `session_pre_context`，由 grouprun 在**下一次开场**时一次性消费并拼进
    开场消息；不落库、不影响已经跑起来的讨论。与 N21 的 Fork 共用同一条通道。
    """
    text = str(req.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "上下文内容不能为空")
    label = re.sub(r"\s+", " ", str(req.get("label") or "背景资料")).strip()[:60]
    with state_lock:
        session_pre_context[sid].append({"label": label, "text": text[:12000]})
    return {"status": "queued", "session_id": sid, "chars": min(len(text), 12000)}


@router.get("/api/sessions")
def list_sessions(request: Request):
    # 2026-11-29（RT-1 修复）：此前该端点**无任何守卫**，对匿名远程请求下发全部
    # sid+name+msg_count。配合「读端点只校验 sid 格式」，等价于 sid 免费枚举。
    # 现按与读端点同口径收紧：本机放行，非回环部署要求管理员令牌。
    # 注意守卫失败会抛 HTTPException，先于下方限流执行。
    require_session_access(request)
    """会话列表公开只读：返回 id/name/created_at/msg_count/run_status。

    本地开发时首页侧栏、Dashboard 都需要无令牌读取会话元信息；
    敏感字段（backend、model、Token 明细）不在 /api/admin/* 之外暴露。
    2026-11-14 修复：增加读取频率限制，缓解会话元数据枚举攻击（审计 P2-S6）。
    """
    client_ip = _get_client_ip(request)
    _check_session_list_rate(client_ip)
    admin = admin_token_valid(request)
    result = []
    # 查询层过滤非法格式 id（历史测试污染等残留行不再出现在列表，防"删不掉"）
    # §六：每会话子查询 COUNT → 单查询 LEFT JOIN + GROUP BY（会话多时 N+1 查询）
    db_rows = query("""SELECT s.id, s.name, s.created_at, s.status, s.pinned,
                              COUNT(m.id) as msg_count
                       FROM sessions s LEFT JOIN messages m ON m.session_id=s.id
                       WHERE s.status!='deleted'
                         AND s.id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'
                       GROUP BY s.id
                       ORDER BY s.pinned DESC, s.created_at DESC""")
    for r in db_rows:
        with state_lock:
            mem_len = len(session_messages.get(r["id"], []))
        item = {
            "id": r["id"], "name": r["name"],
            "created_at": r["created_at"],
            # L-8 修复：内存环形上限 500 条，运行中超长会话此前永远显示 500 条——
            # 取内存与 DB 计数较大者（重启后内存为空自动回退 DB）
            "msg_count": max(mem_len, r["msg_count"] or 0),
            "run_status": session_status.get(r["id"], "idle"),
            "pinned": int(r["pinned"] or 0),  # N10：置顶
        }
        if admin:
            item["status"] = r["status"]
        result.append(item)
    # D-3 修复：遍历 active_sessions 必须先取锁内快照——会话可被并发创建/删除，
    # 直接 for 迭代会在字典变更时 RuntimeError（500）
    with state_lock:
        active_snapshot = list(active_sessions.items())
    # 2026-10-06 复核：DB 侧 id 集合提升到循环外——此前每个内存会话都重建一次
    # 全量集合，O(n·m)（本项目 2026-10-06 同类：session list 的 set 重建）
    _db_ids = {r["id"] for r in result}
    for sid, mon in active_snapshot:
        if sid not in _db_ids:
            with state_lock:
                _mem_n = len(session_messages.get(sid, []))
            item = {"id": sid, "name": mon.name,
                    "created_at": mon.created_at if hasattr(mon, 'created_at') else None,
                    "msg_count": _mem_n,
                    "run_status": session_status.get(sid, "idle"),
                    "pinned": int(getattr(mon, "pinned", 0) or 0)}
            if admin:
                item["status"] = "active"
            result.append(item)
    return result


@router.patch("/api/sessions/{sid}", dependencies=[Depends(require_session_access), Depends(require_known_session)])  # P2-2：写接口收口
def patch_session(sid: str, req: SessionPatch):
    """N10：会话重命名 / 置顶（部分更新：不传的字段不改）。

    两条都是**用户可见元数据**，走 sync_write 保证「写后立即可读」——`GET /api/sessions`
    紧接着读同一把库，异步写会与此处形成竞态，重命名后侧栏可能仍显示旧名。
    自动命名（grouprun）此前只改内存不落库，同属这条链路，一并补上。
    """
    fields, params = [], []
    name = None
    if req.name is not None:
        # 换行/制表符折成空格：会话名在侧栏是单行展示，含换行会撑破行高
        name = re.sub(r"\s+", " ", req.name).strip()[:SESSION_NAME_MAX]
        if not name:
            raise HTTPException(400, "会话名不能为空")
        fields.append("name=?")
        params.append(name)
    if req.pinned is not None:
        fields.append("pinned=?")
        params.append(1 if req.pinned else 0)
    if not fields:
        raise HTTPException(400, "没有要更新的字段")
    params.append(sid)
    if not sync_write(f"UPDATE sessions SET {', '.join(fields)} WHERE id=?", tuple(params)):
        raise HTTPException(503, "会话存储暂不可用，请稍后重试")
    with state_lock:
        mon = active_sessions.get(sid)
        if mon is not None:
            if name is not None:
                mon.name = name   # 内存同步：运行中会话的标题与侧栏同源
            if req.pinned is not None:
                mon.pinned = 1 if req.pinned else 0
    return {"session_id": sid, "name": name, "pinned": None if req.pinned is None else (1 if req.pinned else 0)}


def _merge_mem_extras(sid: str, db_msgs: list[dict]) -> list[dict]:
    """DB 回放结果 + 内存中尚未落库的最新消息（按 id/内容去重后补在尾部）。

    M1：持锁取快照后遍历——群聊线程的 append/裁剪会改变列表长度，直接迭代会
    RuntimeError: list changed size during iteration。
    localOnly 条目是运行中前端本地渲染的占位（无 id），其 DB 落库副本才是权威，
    合并时跳过，避免长会话窗口外命中产生尾部重复。
    """
    seen_ids = {m["id"] for m in db_msgs if m.get("id")}
    content_keys = {(m.get("speaker"), m.get("content"), m.get("round")) for m in db_msgs}
    merged = list(db_msgs)
    with state_lock:
        mem_snapshot = list(session_messages.get(sid, []))
    for m in mem_snapshot:
        if m.get("localOnly"):
            continue
        mid = m.get("id")
        if mid and mid in seen_ids:
            continue
        if not mid and (m.get("speaker"), m.get("content"), m.get("round")) in content_keys:
            continue
        merged.append(m)
        if mid:
            seen_ids.add(mid)
        else:
            # 2026-09-26 审查修复：无 id 条目此前不登记内容键——
            # 内存里两条同内容无 id 条目会双双补入形成尾部重复
            content_keys.add((m.get("speaker"), m.get("content"), m.get("round")))
    return merged


@router.get("/api/sessions/{sid}/messages", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_messages_api(sid: str, limit: int = 500, offset: int = 0):
    # 审计修复#5：内存已有环形上限（MAX_MEM_MESSAGES），接口再加分页
    # 防止超长会话全量 JSON 序列化放大（内存/DB 双路径一致封顶）
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    # P1-13：内存被环形裁剪到 MAX_MEM_MESSAGES，仅返回内存会丢超长会话历史——
    # 改为 DB 为权威 + 内存增量合并（DB 尚未落库的最新消息按 id/内容去重后补在尾部）。
    # 性能修复（用户反馈：查看历史会话刷新慢）：此前每次全量回放 DB 再切片，
    # 万级消息会话明显变慢。现按窗口取数：
    #  - offset=0（默认）：返回最新 limit 条（DESC 取尾部，一次请求到位）；
    #  - offset>0 且窗口不触流尾：纯 DB 分页（快路径）；
    #  - 窗口触流尾：DB 尾部 + 内存增量合并（运行中/刚结束时 DB 落后于内存）。
    try:
        db_total = _db_msg_count(sid)
    except Exception as e:
        # 清单 2.2：DB 是消息权威源——计数失败不得伪装成「0 条消息」
        raise HTTPException(503, f"消息存储暂不可用: {scrub_credentials(str(e))[:80]}")
    # 2026-09-26 用户反馈：会话结束后「讨论结束，共 x 轮」提示是前端瞬态
    # （刷新即消失），历史视图无从得知讨论已收敛——随消息列表下发会话元信息，
    # 前端在 ended 会话尾部派生该提示
    try:
        _srow = query("SELECT status, total_rounds, mode FROM sessions WHERE id=?", (sid,))
        session_meta = ({"status": _srow[0].get("status"),
                         "total_rounds": _srow[0].get("total_rounds") or 0,
                         "mode": _srow[0].get("mode") or ""}
                        if _srow else {"status": "unknown", "total_rounds": 0, "mode": ""})
    except Exception:
        session_meta = {"status": "unknown", "total_rounds": 0}
    try:
        if offset == 0:
            db_msgs = (_db_replay_messages(sid, limit=limit, recent=True)
                       if limit < db_total else _db_replay_messages(sid))
            merged = _merge_mem_extras(sid, db_msgs)
            return {"messages": merged[-limit:],
                    "total": db_total + max(0, len(merged) - len(db_msgs)),
                    "session": session_meta}
        if offset + limit <= db_total:
            # 窗口不触流尾部：纯 DB 分页（快路径，覆盖绝大多数历史分页请求）
            return {"messages": _db_replay_messages(sid, limit=limit, offset=offset),
                    "total": db_total, "session": session_meta}
        # 窗口触及流尾部：DB 尾部 + 内存增量合并
        db_msgs = _db_replay_messages(sid, limit=limit, offset=offset)
        merged = _merge_mem_extras(sid, db_msgs)
        return {"messages": merged[-limit:],
                "total": db_total + max(0, len(merged) - len(db_msgs)),
                "session": session_meta}
    except Exception as e:
        # P1-high：DB 失败时返回可见错误（503 + error body），而非空列表掩盖故障
        raise HTTPException(503, f"消息列表暂不可用: {scrub_credentials(str(e))[:80]}")


@router.get("/api/sessions/{sid}/export", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
async def export_session_file(sid: str, fmt: str = "md",
                              include_summary: bool = True,
                              include_meta: bool = False,
                              include_members: bool = True):
    """N2：导出单场讨论为 Markdown / Word（服务端生成，非前端 Blob）。

    D11 默认值：含主持人总结（整场讨论最有价值的产出）、不含轮次/token（归档噪声）。
    include_members：成员对话是否入档（2026-09-26 用户需求：可勾选导出成员聊天记录）。
    LLM 调用为零 —— 纯读库格式化，可安全放进 to_thread。
    中文文件名走 RFC 5987 编码，与知识库导出（routers/knowledge.py）同款。
    """
    if fmt not in ("md", "docx"):
        raise HTTPException(400, "导出格式仅支持 md 或 docx")
    try:
        content, media_type, ext, stem = await asyncio.to_thread(
            export_session, sid, fmt, include_summary, include_meta, include_members)
    except SessionExportError as e:
        raise HTTPException(404 if e.code == "NOT_FOUND" else 400, str(e)) from e
    return Response(
        content=content, media_type=media_type,
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(stem + '.' + ext)}"})


@router.get("/api/model-identities")
def model_identities(request: Request):
    """模型身份公开只读：匿名客户端仅见展示信息，管理员可见完整配置。"""
    admin = admin_token_valid(request)
    identities = get_identities()
    public_fields = {"display_name", "icon", "color", "specialty", "capability", "brand", "backend"}
    if admin:
        return {"identities": identities}
    return {
        "identities": {
            k: {f: v for f, v in info.items() if f in public_fields}
            for k, info in identities.items()
        }
    }


@router.get("/api/client-display")
def client_display_options(request: Request):
    """客户端显示选项（开放只读：群聊首页据此显示/隐藏 消耗/策略 等模块）。"""
    return {"options": get_client_display_options()}


@router.get("/api/sessions/{sid}/agent-health", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_agent_health(sid: str):
    """N19：本会话各成员的健康度（失败/超时/崩溃计数 + 心跳）——「参与模型」卡的前置提示。

    数据源 `agent_health`（此前只有写入路径，没有任何读接口）。N6 开启落库匿名后
    `agent_name` 存的是**显示名**。清单 1.10 / D1：匹配键不再反查下发 backend 真名
    （N6+D3 UI 层匿名 vs N19 稳定匹配键的冲突），改用 `speaker_alias(sid, backend)`
    ——同样确定性、重启后可复算、前端可用 sid+backend 本地复算反查，且不泄露身份。

    `failures` = 三个计数之和，供前端判断「连续失败 ≥2 次，可能失声」。
    """
    try:
        rows = HealthChecker().get_agent_health(sid)
    except Exception as e:
        # 清单 2.2：查询失败 ≠ 「无健康数据」——前端 loadAgentHealth 对 5xx 静默降级
        raise HTTPException(503, f"健康度查询失败: {scrub_credentials(str(e))[:80]}")
    idents = get_identities()
    brand_to_backend = {}
    for b, info in idents.items():
        br = (info.get("brand") or "").strip()
        if br:
            brand_to_backend.setdefault(br, b)
    out = []
    for r in rows:
        name = r.get("agent_name") or ""
        backend = name if name in idents else brand_to_backend.get(name, "")
        ec, tc, cc = (r.get("error_count") or 0), (r.get("timeout_count") or 0), (r.get("crash_count") or 0)
        out.append({
            # D1：backend 字段下发的是 speaker_alias 稳定键（s_xxxxxxxx），不是真名
            "agent": name, "backend": speaker_alias(sid, backend) if backend else "",
            "status": r.get("status") or "alive",
            "error_count": ec, "timeout_count": tc, "crash_count": cc,
            "failures": ec + tc + cc, "last_heartbeat": r.get("last_heartbeat"),
        })
    return {"health": out}


@router.get("/api/sessions/{sid}/flow", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_flow(sid: str):
    with state_lock:  # M1：快照遍历
        msgs = list(session_messages.get(sid, []))
    flow = []; prev = None
    for m in msgs:
        if m["speaker"] != prev:
            flow.append({"from": prev or "user", "to": m["speaker"],
                         "round": m.get("round", 0)})
            prev = m["speaker"]
    return {"flow": flow, "total_handoffs": len(flow)}


@router.get("/api/sessions/{sid}/summary", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_summary(sid: str):
    """会话概览 + 讨论总结"""
    with state_lock:  # M1：快照遍历
        msgs = list(session_messages.get(sid, []))
    summary_text = ""
    # 优先取内存中的主持人总结消息
    for m in reversed(msgs):
        if m.get("is_summary"):
            summary_text = m.get("content", "")
            break
    # 内存无数据（重启后）→ 从 DB 取最后一条 assistant 消息作为总结
    # （normal 模式总结 name='moderator'；dispatch 模式主持人是后端 ID，故不限定名字）
    if not summary_text:
        try:
            rows = query(
                """SELECT content FROM messages
                   WHERE session_id=? AND role='assistant'
                   ORDER BY timestamp DESC LIMIT 1""",
                (sid,))
            if rows:
                summary_text = rows[0]["content"] or ""
        except Exception as e:
            # 2026-10-13：静默 pass 会让「DB 故障」与「没有总结」不可区分。
            print(f"[chat] ⚠️ 会话 {sid[:8]} 总结回查失败: {scrub_credentials(str(e))[:100]}")
    try:
        _total = _db_msg_count(sid)      # 2026-10-13：失败会抛，由下面兜 503
    except Exception as e:
        raise HTTPException(503, f"消息计数失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")
    return {"total_messages": len(msgs) or _total,
            "total_rounds": max((m.get("round", 0) for m in msgs), default=0),
            "summary": summary_text}


@router.get("/api/sessions/{sid}/strategy", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def session_strategy_api(sid: str):
    """P1-D-3：回显该会话已落库策略（admin 会话详情展示）"""
    try:
        rows = query("SELECT * FROM session_strategies WHERE session_id=?", (sid,))
        if rows:
            d = dict(rows[0])
            d.pop("session_id", None)
            d.pop("updated_at", None)
            return {"strategy": d}
    except Exception as e:
        # 2026-10-13：查询失败此前静默回落全局默认策略——后台会看到
        # 错误的「本会话策略」。按清单 2.2 口径返回 503。
        raise HTTPException(503, f"会话策略查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")
    return {"strategy": get_global_strategy()}


@router.get("/api/global-strategy")
def api_global_strategy():
    """全局默认协作策略（公开只读，不含敏感信息）。

    2026-10-24 修复「全局默认被遮蔽」：前端策略面板原硬编码 60 且永远作为显式
    值发送，后台改全局默认对界面用户永远不生效。前端加载时据此回填面板默认值。
    """
    return {"strategy": get_global_strategy()}


@router.get("/api/snapshot")
def snapshot(request: Request):
    """监控快照：仅出示有效管理令牌者可见完整数据，其余只返回聚合计数。

    监控页属于管理视图，本机回环不再自动等同管理员——否则不输入管理密码
    也能看到告警、API 状态与用量明细。公开子集保留给首页的轻量统计展示。
    """
    full = MetricsExporter.get_json_snapshot()
    if admin_token_valid(request):
        return full
    return {
        "timestamp": full["timestamp"],
        "active_sessions": full["active_sessions"],
        "total_messages": full["total_messages"],
        "total_tokens": full["total_tokens"],
        "total_cost_rmb": full["total_cost_rmb"],
    }


@router.get("/metrics")
def metrics(request: Request):
    """Prometheus 指标：匿名客户端仅见聚合计数，管理员可见完整指标。"""
    full = MetricsExporter.get_prometheus_metrics()
    # 2026-10-06：与 /api/snapshot 同口径——本机（可信回环）等同管理员
    # （本机 Prometheus/scraper 免配令牌；远程抓取仍只拿公开子集）
    if admin_token_valid(request) or _is_trusted_localhost(request):
        return PlainTextResponse(full)
    # 公开子集：只保留非敏感的会话/消息/Token 计数指标
    public_lines = []
    for line in full.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        if any(line.startswith(p) for p in (
            "monitor_active_sessions ",
            "monitor_message_total ",
            "monitor_token_input_total ",
            "monitor_token_output_total ",
            "monitor_cost_rmb_total ",
        )):
            public_lines.append(line)
    return PlainTextResponse("\n".join(public_lines) + "\n")


def _session_is_deleted(sid: str) -> bool:
    """轻量校验：事务提交后，确认会话行状态已变为 deleted。"""
    try:
        # P0 修复（2026-11-29）：query 返回 list[dict]，无 one= 形参——
        # 此前传 one=True 每次 TypeError 被 except 吞掉，恒返 False，
        # 导致 DELETE /api/sessions/{sid} 无论事务成功与否都回 409。
        rows = query("SELECT status FROM sessions WHERE id=?", (sid,))
        return bool(rows and rows[0].get("status") == "deleted")
    except Exception:
        return False


@router.post("/api/chat/{sid}/stop", dependencies=[Depends(require_session_access), Depends(require_known_session), Depends(require_chat_allowed)])  # P2-2：写接口收口
def stop_chat(sid: str):
    if session_status.get(sid) != "running":
        raise HTTPException(400, "没有正在运行的群聊")
    session_cancel[sid] = True
    return {"status": "cancelling"}


@router.delete("/api/sessions/{sid}", dependencies=[Depends(require_valid_sid)])
async def end_session(sid: str, request: Request):
    if session_status.get(sid) == "running":
        raise HTTPException(409, "群聊正在运行中，请先停止再删除")
    # 2026-10-13：删除会话是**破坏性操作**（软删会话行 + 清上传目录 +
    # 联动删知识库条目），此前只校验 sid 存在——而 sid 由公开只读的
    # GET /api/sessions 全量下发，等价于无鉴权。现要求「可信回环」或「管理员令牌」
    # 或「删除确认令牌」（X-Delete-Confirm-Token 请求头），与 files.py 的文件删除口径一致。
    # X-Delete-Confirm-Token：与管理员令牌等效的删除确认令牌（错误文案里承诺了
    # 「有效删除令牌」但此前只读不判——死代码；2026-12-17 按承诺补全。
    # 校验动态读 auth.ADMIN_TOKEN（改密后旧值即刻失效），常量时间比对。
    confirm_token = request.headers.get("x-delete-confirm-token") or ""
    _tok_ok = False
    if confirm_token:
        import auth as _auth
        import hmac as _hmac
        if _auth.ADMIN_TOKEN and _hmac.compare_digest(confirm_token, _auth.ADMIN_TOKEN):
            _tok_ok = True
    if not (_is_trusted_localhost(request) or admin_token_valid(request) or _tok_ok):
        raise HTTPException(403, "删除会话需要本机访问或管理员令牌或有效删除令牌")
    # P2-3（2026-12-17）：存在性/重复删除判定由依赖层改为内联——此前挂
    # require_known_session，它按 status!='deleted' 查库，第二次删除在依赖层
    # 就 404「会话不存在」，W-01 设计的 409「会话已被删除」分支永不可达
    # （注释与实现长期不符，见发布门禁审核 P2-3）。
    try:
        rows = query("SELECT status FROM sessions WHERE id=?", (sid,))
    except Exception as e:
        raise HTTPException(503, f"会话校验暂不可用: {str(e)[:80]}")
    if not rows and sid not in active_sessions:
        raise HTTPException(404, "会话不存在")
    if rows and rows[0].get("status") == "deleted":
        raise HTTPException(409, "会话已被删除")
    # B2-2 补漏：用户可见的删除结果先同步落库（写后立即可读），成功后才清内存——
    # 此前 async_write 失败仍返回 200，会话/知识库条目残留。
    # L-7 修复：知识库联动删除放在会话行删除之前——两步任一失败返回 503 时，
    # 会话行仍在（可重试收敛），避免"会话已删、503 报错"的半删除状态。
    # 2026-10-13：async 处理器内同步写库（busy_timeout 最长 5s）会冻结
    # 事件循环——两处写都卸载到线程池。
    # W-01 修复（2026-11-17）：两步写合并为**单一原子事务**（sync_write_transaction），
    # 消除「DELETE kb_summaries 成功 → UPDATE sessions 前并发请求改写状态」的竞态窗口；
    # UPDATE 增加 status!='deleted' 乐观锁条件，重复删除返回 409 而非幂等覆盖。
    now = time.time()
    if not await asyncio.to_thread(
            sync_write_transaction,
            [
                ("DELETE FROM kb_summaries WHERE scope='selection' AND session_ids LIKE ?",
                 (f'%"{sid}"%',)),
                ("UPDATE sessions SET status='deleted', ended_at=?, deleted_at=? "
                 "WHERE id=? AND status!='deleted'",
                 (now, now, sid)),
            ]):
        raise HTTPException(503, "会话存储暂不可用，请稍后重试")
    # W-01：确认乐观锁生效——事务内 rowcount 无法回传，这里用一次轻量查询
    # 校验会话确实已置 deleted（事务已提交，读后立即一致）。
    if not await asyncio.to_thread(_session_is_deleted, sid):
        raise HTTPException(409, "会话已被删除")
    # §六：删除会话时清掉该 sid 的全部内存 state 键——此前只 pop 少量键，
    # session_interj_pending / session_messages 等会随会话数单调增长（重启才回收）
    # 2026-10-13：pop 必须持 state_lock——list_sessions / admin_list_sessions
    # 是同步 def（线程池执行），与事件循环这里的 pop 真并发，锁内快照仍可能
    # RuntimeError: dictionary changed size during iteration。
    with state_lock:
        mon = active_sessions.pop(sid, None)
        # 2026-10-06 复核：同一批状态字典此前在循环 + 显式 pop 里清了两遍（合并遗留，
        # 15 个键重复）——去重为唯一清单，新增字典只改这一处，防两处清单漂移。
        for _d in (session_messages, session_interj, session_interj_pending,
                   session_ops, session_directives, session_status, session_cancel,
                   session_pause, session_retry, session_excluded, session_pre_context,
                   session_mention_queue, session_mod_pass, session_wrapup_sent,
                   session_alldone_sent,
                   session_mod_name, session_strategy, task_boards,
                   session_generation, session_last_activity, session_threads,
                   sse_buffers, sse_subscribers, sse_seq, session_pending_files):
            _d.pop(sid, None)
    # BUG-1 修复：删除路径不得调用 mon.close()——close 的 status='ended' 写入
    # 会把已删除会话复活为 'ended'，重新出现在会话列表/知识库（已实测复现；
    # 2026-10-06 复核后 close 改 sync_write，该纪律不变——覆盖写与同步/异步无关）。
    if mon:
        async_write(
            "INSERT INTO audit_log (action,target,detail,timestamp) VALUES (?,?,?,?)",
            ("session_deleted", sid, f"删除会话 {mon.name}", time.time()))
    # ── 软删除（用户反馈：客户端删除过的会话，后台会话列表与 Token 追踪仍应可见）──
    # 会话行置 deleted（客户端列表/知识库均过滤，不可再写/继续）；
    # 消息、token、调用链路、选人记录、任务看板等监控数据全部保留，供后台复盘。
    # 仅文件（可能很大，磁盘回收）与知识库勾选总结（用户明确要求联动清理）随删除清理。
    # 2026-10-13：session_files 是用户可见业务数据（files.py:87-89 明确
    # 要求 sync_write），此处此前用 async_write——队列满/写线程故障时被静默丢弃，
    # 留下"磁盘文件已删、元数据行仍在"的孤儿行。
    if not sync_write("DELETE FROM session_files WHERE session_id=?", (sid,)):
        print(f"[chat] ⚠️ 会话 {sid[:8]} 的文件元数据清理失败（行残留，不影响删除）")
    try:
        import shutil
        # 清单 2.3：目录树删除（可能含大文件）卸载到线程池，不阻塞事件循环
        await asyncio.to_thread(shutil.rmtree, UPLOAD_DIR / sid, ignore_errors=True)
    except Exception:
        pass
    # 知识库联动清理已前移到函数开头（sync_write，写后立即可读）
    # sessions 状态更新已前移到函数开头（sync_write）
    return {"status": "closed"} # 前端收到后也会清理 localStorage
