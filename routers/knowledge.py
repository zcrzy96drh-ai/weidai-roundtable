"""
知识库路由 — 历史会话浏览 / 关键词检索 / 勾选组合总结 / 导出

开放只读，但挂「本机或管理员」守卫（清单 1.11 / D4）——含全文检索与导出，
不再裸奔；回环直接放行，零前端改动。
LLM 调用在 knowledge.py 内核中同步执行，这里经 asyncio.to_thread 卸载。

Medium-1（审计遗留）：summarize_selected / export_knowledge 等内核函数（位于
knowledge/ 内核包）含硬编码品牌后端逻辑，属于待后续专项拆除的遗留复杂逻辑；
本路由器层仅做 HTTP 适配，不承载品牌耦合代码。
"""
import asyncio
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from redact import scrub_credentials  # RT-4：错误详情（含 LLM 上游错误）外发前脱敏

from knowledge import (KnowledgeError, summarize_selected,
                       get_selection_summary, export_knowledge,
                       list_summaries,  # N24：发起讨论时的知识库选择器
                       delete_summaries,  # 知识库管理：多选删除已生成条目
                       KB_SELECTION_MAX_SESSIONS, _valid_sids)
from auth import require_chat_allowed  # 打包中心一期：锁死时拒绝总结（发起动作）
from auth import require_local_or_admin, require_local_or_admin_strict
from models import SelectionSummarizeRequest, KnowledgeDeleteRequest
from monitor.db import query
from state import session_status

router = APIRouter()

# 简单内存速率限制：每个 IP 60 秒内按操作种类限次（P2-S5：2026-11-12 扩展到检索/导出）
_KB_RATE_LIMIT: dict[tuple, list[float]] = {}
_KB_RATE_WINDOW = 60
_KB_RATE_MAX = 5          # 总结（LLM 调用，最贵）默认限流
_KB_SEARCH_MAX = 60       # 检索（即搜即出，放宽防误伤正常搜索）
_KB_EXPORT_MAX = 10       # 导出（生成 docx/md 文件）


def _check_kb_rate_limit(client_ip: str, max_calls: int = _KB_RATE_MAX, kind: str = "总结"):
    """按 IP + 操作种类做内存限流；超限抛 429。"""
    key = (client_ip, kind)
    now = time.time()
    window_start = now - _KB_RATE_WINDOW
    calls = [t for t in _KB_RATE_LIMIT.get(key, []) if t > window_start]
    if len(calls) >= max_calls:
        raise HTTPException(429, f"知识库{kind}请求过于频繁，请 1 分钟后再试")
    calls.append(now)
    _KB_RATE_LIMIT[key] = calls

_HEX16_GLOB = "[0-9a-f]" * 16


def _like_escape(q: str) -> str:
    """转义 LIKE 通配符（%/_/反斜杠本身）"""
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _to_http(e: KnowledgeError) -> HTTPException:
    """KnowledgeError → HTTP 异常（中文提示直达前端 toast）"""
    if e.code == "NOT_FOUND":
        # NOT_FOUND 的具体文案各异（会话不存在/该组合还没生成/暂无已生成条目），直接透传
        return HTTPException(404, str(e))
    if e.code == "LOCKED":
        return HTTPException(409, "总结生成中，请稍候")
    if e.code == "DB_WRITE":
        return HTTPException(503, "数据写入失败，请稍后重试")
    if e.code == "DB_READ":   # 清单 2.2：查询失败 ≠ 查无数据
        return HTTPException(503, str(e) or "数据读取失败，请稍后重试")
    if e.code == "LLM_402_BALANCE":
        return HTTPException(402, "模型余额不足，请到后台检查或充值")
    if e.code == "LLM_401_AUTH":
        return HTTPException(502, "模型 API Key 未配置，请到后台或 .env 配置")
    return HTTPException(502, f"总结生成失败：{scrub_credentials(str(e))[:120]}")


@router.get("/api/knowledge/sessions", dependencies=[Depends(require_local_or_admin)])
async def kb_sessions(q: str = ""):
    """知识库会话列表；q 非空时按会话名或消息内容过滤"""
    q = (q or "").strip()
    if len(q) > 100:
        raise HTTPException(400, "搜索关键词过长")
    # 2026-10-06 复核：msg_count/rounds 原为两条相关子查询（SQLite 按行各跑一遍）
    # ——改 LEFT JOIN + GROUP BY 一次算完（与 /api/sessions 列表 §六 同款口径）。
    base_sql = """
        SELECT s.id, s.name, s.created_at, s.status,
               COUNT(m.id) as msg_count,
               MAX(m.round_num) as rounds
        FROM sessions s LEFT JOIN messages m ON m.session_id=s.id
        WHERE s.status!='deleted' AND s.id GLOB ?"""
    params: list = [_HEX16_GLOB]
    if q:
        pattern = f"%{_like_escape(q)}%"
        base_sql += """ AND (s.name LIKE ? ESCAPE '\\'
                          OR EXISTS (SELECT 1 FROM messages m
                                     WHERE m.session_id=s.id AND m.content LIKE ? ESCAPE '\\'))"""
        params.extend([pattern, pattern])
    base_sql += " GROUP BY s.id ORDER BY s.created_at DESC LIMIT 500"

    def _load():
        return query(base_sql, tuple(params))

    rows = await asyncio.to_thread(_load)
    sessions = [{
        "id": r["id"], "name": r["name"], "created_at": r["created_at"],
        "status": r["status"], "msg_count": r["msg_count"] or 0,
        "rounds": r["rounds"] or 0,
        "run_status": session_status.get(r["id"], "idle"),
    } for r in rows]
    return {"sessions": sessions, "query": q}


@router.get("/api/knowledge/search", dependencies=[Depends(require_local_or_admin_strict)])
async def kb_search(q: str = "", request: Request = None):
    """按消息内容关键词检索，聚合到会话（snippet 为最早一条命中）。

    搜索走线程池，避免慢查询阻塞事件循环。
    2026-11-12（P2-S5）：加速率限制（放宽阈值，防误伤即搜即出）。
    """
    q = (q or "").strip()
    if not q:
        raise HTTPException(400, "请输入搜索关键词")
    if len(q) > 100:
        raise HTTPException(400, "搜索关键词过长")
    _check_kb_rate_limit(request.client.host if request and request.client else "unknown",
                         _KB_SEARCH_MAX, "检索")
    pattern = f"%{_like_escape(q)}%"

    def _search():
        return query(f"""
            SELECT s.id AS session_id, s.name AS session_name,
                   (SELECT COUNT(*) FROM messages m
                     WHERE m.session_id=s.id AND m.content LIKE ? ESCAPE '\\') AS match_count,
                   (SELECT m2.content FROM messages m2
                     WHERE m2.session_id=s.id AND m2.content LIKE ? ESCAPE '\\'
                     ORDER BY m2.timestamp LIMIT 1) AS snippet,
                   (SELECT m2.timestamp FROM messages m2
                     WHERE m2.session_id=s.id AND m2.content LIKE ? ESCAPE '\\'
                     ORDER BY m2.timestamp LIMIT 1) AS first_match_time
            FROM sessions s
            WHERE s.status!='deleted' AND s.id GLOB ?
              AND EXISTS (SELECT 1 FROM messages m
                          WHERE m.session_id=s.id AND m.content LIKE ? ESCAPE '\\')
            ORDER BY s.created_at DESC LIMIT 100""",
                     (pattern, pattern, pattern, _HEX16_GLOB, pattern))

    rows = await asyncio.to_thread(_search)
    results = []
    for r in rows:
        snippet = (r["snippet"] or "").strip()
        if len(snippet) > 120:
            snippet = snippet[:120] + "…"
        results.append({
            "session_id": r["session_id"], "session_name": r["session_name"],
            "snippet": snippet, "match_count": r["match_count"],
            "first_match_time": r["first_match_time"],
        })
    return {"query": q, "results": results}


@router.post("/api/knowledge/summarize-selected", dependencies=[Depends(require_local_or_admin), Depends(require_chat_allowed)])
async def kb_summarize_selected(req: SelectionSummarizeRequest, request: Request):
    """把勾选的若干会话一起总结；同一组合落同一条记录（与勾选顺序无关）。

    组合锁由 knowledge 内核按落库 key 获取（含无效/已删 id 时锁仍正确），
    路由层只做 HTTP 适配——此前锁 key 与落库 key 不一致时 409 防重失效。
    """
    if len(req.session_ids) > KB_SELECTION_MAX_SESSIONS:
        raise HTTPException(400, f"单次勾选会话数不超过 {KB_SELECTION_MAX_SESSIONS}")
    # 先做存在性/合法性校验，非法请求不计入 rate limit
    valid = _valid_sids(req.session_ids)
    if not valid:
        raise HTTPException(404, "未勾选任何会话")
    placeholders = ",".join("?" * len(valid))
    # 2026-10-13（P1-22）：async 处理器内不得直呼同步 DB（busy_timeout 最长 5s
    # 会冻结事件循环，SSE 与其它请求一起卡住）——卸载到线程池。
    rows = await asyncio.to_thread(
        query,
        f"SELECT id FROM sessions WHERE status!='deleted' AND id IN ({placeholders})",
        tuple(valid))
    if not rows:
        raise HTTPException(404, "勾选的会话不存在或已删除")
    _check_kb_rate_limit(request.client.host if request.client else "unknown")
    try:
        return await asyncio.to_thread(summarize_selected, req.session_ids, req.force)
    except KnowledgeError as e:
        raise _to_http(e) from e


@router.get("/api/knowledge/selection-summary", dependencies=[Depends(require_local_or_admin)])
async def kb_selection_summary(ids: str = ""):
    """读该勾选组合已存总结（ids 为逗号分隔的会话 id）"""
    sids = [s.strip() for s in (ids or "").split(",") if s.strip()]
    return await asyncio.to_thread(get_selection_summary, sids)


@router.get("/api/knowledge/summaries", dependencies=[Depends(require_local_or_admin)])
async def kb_summaries_list(limit: int = 50):
    """N24：已生成的知识库总结清单（发起讨论时可选一条作为开场上下文）"""
    return {"summaries": await asyncio.to_thread(list_summaries, limit)}


@router.delete("/api/knowledge/summaries", dependencies=[Depends(require_local_or_admin)])
async def kb_summaries_delete(req: KnowledgeDeleteRequest):
    """知识库管理：按 key 批量删除已生成条目（key = 列表接口的 session_id 字段）。

    破坏性操作：与 summarize/export 同挂「本机或管理员」守卫。只接受
    sel-<sha1> 形状的 key（knowledge.delete_summaries 内校验）。
    """
    try:
        n = await asyncio.to_thread(delete_summaries, req.keys)
    except KnowledgeError as e:
        raise _to_http(e) from e
    return {"status": "deleted", "count": n}


@router.get("/api/knowledge/export", dependencies=[Depends(require_local_or_admin_strict)])
async def kb_export(fmt: str = "docx", ids: str = "", keys: str = "", request: Request = None):
    """导出知识库条目为文件下载。fmt: docx（Word）| md（Markdown）；
    ids（会话组合）/keys（已生成条目，知识库管理多选）二者都为空导出全部。
    2026-11-12（P2-S5）：加速率限制。
    """
    if fmt not in ("docx", "md"):
        raise HTTPException(400, "导出格式仅支持 docx 或 md")
    _check_kb_rate_limit(request.client.host if request and request.client else "unknown",
                         _KB_EXPORT_MAX, "导出")
    sids = [s.strip() for s in (ids or "").split(",") if s.strip()]
    klist = [k.strip() for k in (keys or "").split(",") if k.strip()]
    try:
        content, media_type, ext = await asyncio.to_thread(
            export_knowledge, sids or None, fmt, klist or None)
    except KnowledgeError as e:
        raise _to_http(e) from e
    filename = f"知识库总结_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
    # 中文文件名走 RFC 5987 编码（Content-Disposition filename*=UTF-8''…）
    return Response(
        content=content, media_type=media_type,
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(filename)}"})
