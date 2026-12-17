"""
文件上传与查看路由（审计修复#23：从 server.py 拆出）
"""
import asyncio
import re
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from auth import (admin_token_valid, require_known_session, require_valid_sid,
                  require_chat_allowed, require_session_access)
from file_utils import parse_file_text, clip_for_injection, ALLOWED_EXTS
from monitor.db import async_write, query, sync_write  # P4：上传元数据走同步写
from redact import scrub_credentials  # RT-4：错误详情外发前脱敏
from state import (session_interj, session_interj_pending, session_pending_files,
                   session_status, _locked_incr, push_sse, push_sse_threadsafe, UPLOAD_DIR)
from config.constants import UPLOAD_MAX_BYTES

router = APIRouter()
# 2026-10-06 复核（同类路径扫描）：list/download/file_text/file_view/delete 五个
# 处理器原 async def 却在体内直呼同步 DB——已改同步 def（FastAPI 线程池执行），
# 防 sqlite 锁等待冻结事件循环（上传处理器因有 await file.read 保持 async）。

# ═══ P1-high：文件名清洗 ═══
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HTML_TAG_RE = re.compile(r"<[^>]*>")


def _sanitize_filename(name: str) -> str:
    """清洗上传文件名：控制字符、HTML 标签、异常空白、路径分隔符。"""
    if not name:
        return ""
    # NFKC 归一化 + 去掉控制字符/HTML 标签
    name = unicodedata.normalize("NFKC", name)
    name = _CONTROL_RE.sub("", name)
    name = _HTML_TAG_RE.sub("", name)
    # 归并空白并去除首尾
    name = re.sub(r"\s+", " ", name).strip()
    # P2-1（2026-12-17）：路径分隔符清洗——此前 '../../evil.txt'、'a/b.txt'、
    # '..'、'.' 均原样落库。磁盘存储名本就用 f"{fid}{ext}" 不存在穿越，但
    # 「落库存路径穿越串」本身是隐患：任何未来新增的「按 filename 重建路径」
    # 「导出打包用原文件名归档」代码都会立刻变成真实漏洞（发布门禁审核 P2-1）。
    name = name.replace("\\", "/").split("/")[-1].strip()
    if name in (".", ".."):
        return ""
    # 避免只剩扩展名或空名导致后续路径构造异常
    return name


# ═══ P0-3：文件上传与查看 ═══

@router.post("/api/sessions/{sid}/files",
             dependencies=[Depends(require_session_access), Depends(require_known_session), Depends(require_chat_allowed)])  # P2-2：写接口收口
async def upload_session_file(sid: str, file: UploadFile = File(...)):
    """上传 PDF/PPT/PPTX/DOCX/TXT/MD（≤20MB），解析文本后注入群聊"""
    # P1-high：先清洗原始文件名，避免控制字符/HTML/异常空白进入存储与前端渲染
    raw_filename = file.filename or ""
    filename = _sanitize_filename(raw_filename)
    ext = Path(raw_filename).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(400, f"不支持的文件类型 {ext}，仅支持: {', '.join(sorted(ALLOWED_EXTS))}")
    # M5 修复：按上限+1 读取——超出直接 413，超限内容不再整体驻留内存
    data = await file.read(UPLOAD_MAX_BYTES + 1)
    if len(data) > UPLOAD_MAX_BYTES:
        raise HTTPException(413, "文件超过 20MB 限制")
    # P0-4 修复：魔数校验（扩展名白名单之外的兜底）
    head = data[:8]
    if ext == ".pdf" and not head.startswith(b"%PDF"):
        raise HTTPException(400, "文件内容不是合法 PDF")
    if ext in (".pptx", ".docx") and not head.startswith(b"PK"):
        raise HTTPException(400, "文件内容不是合法 Office 文档（zip 结构）")
    if ext in (".txt", ".md"):
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(400, "文本文件必须是 UTF-8 编码")
    fid = uuid.uuid4().hex[:12]
    # 若文件名被清洗为空，回退到 fid 作为显示名
    safe_name = filename or fid
    subdir = UPLOAD_DIR / sid
    subdir.mkdir(parents=True, exist_ok=True)
    stored = subdir / f"{fid}{ext}"
    # 清单 2.3：最大 20MB 的磁盘写不在事件循环里跑（P1 阻塞项）
    await asyncio.to_thread(stored.write_bytes, data)
    text = await asyncio.to_thread(parse_file_text, str(stored), ext)  # E3：不阻塞事件循环
    preview = (text or "").strip()[:20000]
    clip = clip_for_injection(text, safe_name)
    now = time.time()
    # B2-2 补漏：文件元数据落库失败（写队列满）→ 503 并回收已落盘文件，
    # 否则前端显示"已上传"但重启后列表/下载 404
    # P4 修复：改 sync_write —— 紧随其后的 push_sse("file_added") 会让前端立刻
    # GET 文件列表，而 async_write 走后台队列有毫秒级延迟 → 偶发「上传了但没显示」。
    # 文件元数据是用户可见业务数据，符合项目对 sync_write 的使用约定。
    # 2026-10-13（P1-22）：async 处理器内同步写库（busy_timeout 最长 5s）会冻结
    # 事件循环——卸载到线程池。
    if not await asyncio.to_thread(
        sync_write,
        """INSERT INTO session_files (id, session_id, filename, ext, size_bytes, stored_path, text_preview, uploaded_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (fid, sid, safe_name, ext, len(data), str(stored), preview, now)):
        try:
            stored.unlink(missing_ok=True)
        except Exception:
            pass
        raise HTTPException(503, "文件存储暂不可用，请稍后重试")
    push_sse(sid, "file_added", {
        "file": {"id": fid, "session_id": sid, "filename": safe_name, "ext": ext,
                 "size_bytes": len(data), "uploaded_at": now},
        "injected": session_status.get(sid) == "running",
    })
    # 注入群聊：运行中走插话队列（主持人转达）；空闲期排队，下次群聊开场注入
    if session_status.get(sid) == "running":
        session_interj[sid].put(clip)
        _locked_incr(session_interj_pending, sid)  # C3：统一走锁
    else:
        session_pending_files[sid].append(clip)
    return {"status": "uploaded", "file": {"id": fid, "filename": safe_name, "ext": ext},
            "text_chars": len(text), "injected": session_status.get(sid) == "running"}


@router.get("/api/sessions/{sid}/files", dependencies=[Depends(require_valid_sid), Depends(require_session_access)])
def list_session_files(sid: str):
    """会话文件列表（客户端文件卡片）"""
    try:
        rows = query("""SELECT id, session_id, filename, ext, size_bytes, uploaded_at
                        FROM session_files WHERE session_id=? ORDER BY uploaded_at DESC""", (sid,))
        return {"files": [dict(r) for r in rows]}
    except Exception as e:
        # 清单 2.2：查询失败 ≠ 查无数据
        raise HTTPException(503, f"查询失败（数据库暂不可用）: {scrub_credentials(str(e))[:80]}")


def _load_file_row(file_id: str) -> dict:
    """文件行加载（download / text / view 三处共用前导）。

    2026-10-06 复核：三处逐字重复「query → 503 → 404」前导；各自差异（download
    额外校验磁盘文件存在、view 的错误走 HTML 页）留在调用点。
    """
    try:
        rows = query("SELECT * FROM session_files WHERE id=?", (file_id,))
    except Exception as e:
        # 清单 2.2：查询失败不得伪装成 404「文件不存在」
        raise HTTPException(503, f"文件存储暂不可用: {scrub_credentials(str(e))[:80]}")
    if not rows:
        raise HTTPException(404, "文件不存在")
    return dict(rows[0])


@router.get("/api/files/{file_id}")
def download_file(file_id: str, request: Request):
    """下载/预览原始文件（PDF 浏览器原生预览）"""
    r = _load_file_row(file_id)
    if not Path(r["stored_path"]).is_file():
        raise HTTPException(404, "文件不存在")
    # 路径穿越修复：确保文件路径在 UPLOAD_DIR 内
    resolved = Path(r["stored_path"]).resolve()
    if not resolved.is_relative_to(UPLOAD_DIR.resolve()):
        raise HTTPException(403, "文件路径越权")
    # D#7：URL 无 sid 参数——按文件所属会话校验仍存在（已删除会话的文件不可取）
    if not _file_session_alive(r):
        raise HTTPException(404, "文件所属会话不存在或已删除")
    _require_file_access(request, r)
    from urllib.parse import quote
    return FileResponse(
        r["stored_path"],
        media_type="application/octet-stream" if r["ext"] != ".pdf" else "application/pdf",
        headers={"Content-Disposition": f'inline; filename*=UTF-8\'\'{quote(r["filename"])}'})


@router.get("/api/files/{file_id}/text")
def file_text(file_id: str, request: Request):
    """解析文本（PPT/DOCX 预览页数据源）"""
    r = _load_file_row(file_id)
    if not _file_session_alive(r):
        raise HTTPException(404, "文件所属会话不存在或已删除")
    _require_file_access(request, r)
    # 路径穿越修复：确保文件路径在 UPLOAD_DIR 内
    resolved = Path(r["stored_path"]).resolve()
    if not resolved.is_relative_to(UPLOAD_DIR.resolve()):
        raise HTTPException(403, "文件路径越权")
    return {"filename": r["filename"], "ext": r["ext"], "text": r["text_preview"] or ""}


@router.get("/files/{file_id}/view", response_class=HTMLResponse)
def file_view_page(file_id: str, request: Request):
    """新标签页预览：PDF 内嵌 iframe；PPT/DOCX/TXT 显示解析文本 + 下载"""
    try:
        r = _load_file_row(file_id)
        if not _file_session_alive(r):
            raise HTTPException(404, "文件所属会话不存在或已删除")
        _require_file_access(request, r)
    except HTTPException as e:
        # 浏览器直开页面：错误也以 HTML 呈现（含 DB 503 与 401/404）
        # 2026-11-12 安全审查（P1-S3）：e.detail 拼进 HTML 前必须转义（防御纵深）
        # P0-2 修复：转义前先经 scrub_credentials 脱敏，防厂商错误响应泄露密钥
        from html import escape as _escape
        from redact import scrub_credentials as _scrub
        return HTMLResponse(f"<body style='font-family:sans-serif;padding:24px'>{_escape(str(_scrub(str(e.detail))))}</body>",
                            status_code=e.status_code)
    from html import escape
    name = escape(r["filename"])
    # 2026-10-03 用户反馈「确保可以在平台内直接浏览」：本页内的 iframe / 下载链接
    # 必须带上 ?sid= 回传——_require_file_access 仅认 admin 令牌或 ?sid 证明的会话
    # 成员身份，裸链一律 401（此前 PDF 预览 iframe 与「下载原文件」都没带 sid，
    # 非管理员打开就是一个 401 白页 = 看不了）。
    sid_q = (request.query_params.get("sid") or "").strip()
    sid_suffix = f"?sid={quote(sid_q)}" if sid_q else ""
    if r["ext"] == ".pdf":
        body = (f"<body style='margin:0'><iframe src='/api/files/{file_id}{sid_suffix}' "
                f"style='width:100vw;height:100vh;border:none'></iframe></body>")
    else:
        text = escape(r["text_preview"] or "（未能解析出文本内容，可下载原文件查看）")
        body = f"""
<body style="margin:0;font-family:-apple-system,'PingFang SC',sans-serif;background:#F5F6F8">
  <div style="max-width:860px;margin:0 auto;padding:24px">
    <div style="display:flex;align-items:center;gap:12px;margin-bottom:16px">
      <h2 style="font-size:16px;margin:0;color:#16181D">📄 {name}</h2>
      <a href="/api/files/{file_id}{sid_suffix}" style="font-size:12px;color:#4F46E5">⬇ 下载原文件</a>
    </div>
    <pre style="white-space:pre-wrap;background:#fff;border:1px solid #E4E6EA;border-radius:12px;
                padding:20px;font-size:13px;line-height:1.7;color:#16181D">{text}</pre>
  </div>
</body>"""
    return HTMLResponse(f"<html><head><meta charset='utf-8'><title>{name}</title></head>{body}</html>")


@router.delete("/api/sessions/{sid}/files/{file_id}")
def delete_session_file(sid: str, file_id: str, request: Request):
    """删除文件（P1-high：管理员或会话成员均可删除自己会话的文件）"""
    require_valid_sid(sid)
    try:
        rows = query("SELECT * FROM session_files WHERE id=? AND session_id=?", (file_id, sid))
    except Exception as e:
        raise HTTPException(503, f"文件存储暂不可用: {scrub_credentials(str(e))[:80]}")
    if not rows:
        raise HTTPException(404, "文件不存在")
    r = dict(rows[0])
    if r.get("session_id") != sid:
        raise HTTPException(400, "路径与会话不一致")
    # P1-high：鉴权——管理员令牌，或证明自己是该会话成员
    if not admin_token_valid(request):
        require_known_session(sid)
    # H-4修复：路径穿越检查
    _up = UPLOAD_DIR.resolve()
    _fp = Path(r["stored_path"]).resolve()
    if not _fp.is_relative_to(_up):
        raise HTTPException(400, "文件路径不在上传目录内")
    try:
        _fp.unlink(missing_ok=True)
    except Exception:
        pass
    # B2-2 补漏：落库失败返回 503（磁盘文件已删，前端重试可收敛）。
    # E-1 修复：async_write 只保证入队——队列/写线程失败时磁盘已删、DB 行
    # 永久残留（前端已收到 file_removed，不会重试）。删除是低频用户操作，
    # 改 sync_write 写后确认（与上传元数据 P4 同一约定）。
    if not sync_write("DELETE FROM session_files WHERE id=?", (file_id,)):
        raise HTTPException(503, "文件存储暂不可用，请稍后重试")
    # 2026-10-13（P1-16）：本处理器是同步 def（线程池执行），而 SSE 订阅者队列是
    # 事件循环里的 asyncio.Queue——直接 push_sse 属跨线程操作（唤醒可能丢失、
    # future 状态可能被破坏）。改走 call_soon_threadsafe 的安全入口。
    push_sse_threadsafe(sid, "file_removed", {"file_id": file_id})
    return {"status": "deleted"}


def _file_session_alive(r: dict) -> bool:
    """文件所属会话仍存在（未删除）——下载/预览/文本接口的归属校验。

    2026-10-06 复核：DB 异常此前 catch 后返回 False，被上层统一译成 404
    「会话不存在」——DB 故障伪装成用户数据消失（清单 2.2 同口径问题）。
    改为：DB 异常抛 503；「查无此行」才返回 False。
    """
    try:
        rows = query("SELECT id FROM sessions WHERE id=? AND status!='deleted'",
                     ((r or {}).get("session_id") or "",))
        return bool(rows)
    except Exception as e:
        raise HTTPException(503, f"文件校验暂不可用: {scrub_credentials(str(e))[:80]}")


def _require_file_access(request: Request, r: dict):
    """文件访问鉴权（P1-high）：必须提供有效管理员令牌，或证明自己是该文件所属会话的成员。

    不再因为本地回环就匿名放行文件下载/预览。

    2026-10-06 审查复核（sid 公开可列举 → 「证明成员」强度有限）：威胁模型为
    同机恶意网页——会话列表接口即使可列举，浏览器跨源**读取**仍被 CORS 拦住
    （无 CORS 中间件），<img> 类触发读不到内容；同机恶意进程则本可直读 SQLite
    与 .env，sid 是否为凭据不影响其能力。判定：接受现状（单机单用户语义），
    若未来加多用户/远程访问需重新设计（见审查报告同名条目）。"""
    # 1) 管理员令牌优先
    if admin_token_valid(request):
        return True
    # 2) 会话成员：通过 URL 参数 ?sid= 或请求头 X-Session-Id 证明拥有某会话
    sid = (request.query_params.get("sid") or request.headers.get("x-session-id") or "").strip()
    if sid:
        require_valid_sid(sid)
        if r.get("session_id") != sid:
            raise HTTPException(403, "文件不属于该会话")
        require_known_session(sid)
        return True
    raise HTTPException(401, "需要管理员令牌或会话访问权限")
