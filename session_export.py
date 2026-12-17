"""
会话导出内核（N2）—— 单场讨论 → Markdown / Word

与 knowledge.py 的分工：知识库导出的是「AI 生成的总结条目」，
此处导出的是「一场讨论的完整记录」。

D11 默认值：
  - include_summary=True  包含主持人总结（它是整场讨论最有价值的产出）
  - include_meta=False    包含轮次/token（归档给人看时属于噪声）

匿名性：姓名一律优先取 `messages.display_name`（与界面所见一致）；仅当历史行
缺 display_name 时回退 `agent_name` 列——N6 落库脱敏模式下该列本身存的就是
显示名（不含真名），非脱敏模式下与界面口径本就一致。
（2026-10-06 复核修正：原 docstring 写「不碰 agent_name」，与 _collect 的回退
实现相矛盾。）

只读：不写任何表、不碰 SSE、不依赖 state，可安全放进 asyncio.to_thread。
"""
import io
import re
import time

from config.constants import FAIL_PREFIX, MARKER_PASS
from chat_engine import strip_display_icon  # N7：剥显示名开头图标（共享实现）
from knowledge import _escape_xml          # 与知识库导出同源的 XML 非法字符过滤
from monitor.db import query

_SUMMARY_MARK = "主持人总结"                 # 与 grouprun 落库时的 display_name 同源
_USER_AGENTS = ("user", "user_proxy")
_MOD_AGENTS = ("moderator", "moderator_summary")

# 文件名非法字符（含控制字符）
_BAD_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
MAX_TITLE_CHARS = 60

DOCX_MEDIA = ("application/vnd.openxmlformats-officedocument"
              ".wordprocessingml.document")


class SessionExportError(Exception):
    """code: NOT_FOUND（会话不存在/无内容）| BAD_FORMAT（格式不支持）"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _clean_name(display_name: str, fallback: str = "成员") -> str:
    # N7：复用 chat_engine 的共享实现，避免同一段剥图标逻辑散落三处
    return strip_display_icon(display_name) or fallback


def _is_user(m: dict) -> bool:
    return (m.get("agent_name") in _USER_AGENTS) or (m.get("role") == "user")


def _is_summary(m: dict) -> bool:
    return _SUMMARY_MARK in (m.get("display_name") or "")


def _is_moderator(m: dict) -> bool:
    return (m.get("agent_name") or "") in _MOD_AGENTS


def _is_noise(m: dict) -> bool:
    """过程噪声：调用失败占位、主持人让位标记、空内容。"""
    c = (m.get("content") or "").strip()
    return (not c) or c.startswith(FAIL_PREFIX) or c == MARKER_PASS


def _load(sid: str) -> tuple:
    """返回 (会话名, 消息行列表)。会话不存在抛 NOT_FOUND。"""
    rows = query("SELECT name FROM sessions WHERE id=?", (sid,))
    if not rows:
        raise SessionExportError("NOT_FOUND", "会话不存在")
    session_name = (rows[0].get("name") or "").strip() or f"会话 {sid[:8]}"

    msgs = query(
        "SELECT agent_name, role, content, display_name, round_num, "
        "input_tokens, output_tokens, timestamp "
        "FROM messages WHERE session_id=? ORDER BY timestamp", (sid,))
    return session_name, list(msgs)


def _collect(sid: str, include_summary: bool, include_members: bool = True) -> tuple:
    """按「用户输入 + 各模型输出（+ 可选主持人总结）」收集展示条目。

    include_members=False 时只导出用户发言 + 主持人总结（给客户/老板看的归档版）。
    """
    session_name, msgs = _load(sid)
    entries = []
    for m in msgs:
        if _is_noise(m):
            continue
        if _is_summary(m):
            # 摘要优先匹配：它的 agent_name 是 moderator，必须先于主持人分支判断
            if not include_summary:
                continue
            entries.append({
                "kind": "summary",
                "name": _clean_name(m.get("display_name"), "主持人总结"),
                "content": (m.get("content") or "").strip(),
                "round": m.get("round_num") or 0,
                "in_tok": m.get("input_tokens") or 0,
                "out_tok": m.get("output_tokens") or 0,
            })
            continue
        if _is_moderator(m):
            continue          # 主持人过程发言（转交/验收）属噪声，不导出
        if _is_user(m):
            entries.append({
                "kind": "user", "name": "我",
                "content": (m.get("content") or "").strip(),
                "round": m.get("round_num") or 0,
                "in_tok": m.get("input_tokens") or 0, "out_tok": m.get("output_tokens") or 0,
            })
            continue
        if not include_members:
            continue          # 成员对话可选导出（2026-09-26 用户需求）
        entries.append({
            "kind": "agent",
            "name": _clean_name(m.get("display_name"), m.get("agent_name") or "成员"),
            "content": (m.get("content") or "").strip(),
            "round": m.get("round_num") or 0,
            "in_tok": m.get("input_tokens") or 0, "out_tok": m.get("output_tokens") or 0,
        })

    if not entries:
        raise SessionExportError("NOT_FOUND", "该会话没有可导出的消息")
    return session_name, entries


def _meta_suffix(e: dict, include_meta: bool) -> str:
    if not include_meta:
        return ""
    parts = []
    if e.get("round"):
        parts.append(f"第{e['round']}轮")
    tok = (e.get("in_tok") or 0) + (e.get("out_tok") or 0)
    if tok:
        parts.append(f"{tok} tokens")
    return (" · " + " · ".join(parts)) if parts else ""


def _md_escape_heading(text: str) -> str:
    """2026-10-13（附带）Markdown 导出最小转义：标题用文本。

    改前会话名/成员名直接拼进 `#`/`##` 行：名字里带换行或 `#` 可伪造标题层级，
    带 `<img onerror=...>` 会被 Markdown 渲染器当 HTML 执行。此处折叠换行、
    去掉前导 `#`、把尖括号转义。
    """
    t = (text or "").replace("\r", " ").replace("\n", " ")
    return t.lstrip("#").strip().replace("<", "&lt;").replace(">", "&gt;")


def _md_escape_body(text: str) -> str:
    """2026-10-13（附带）Markdown 正文最小转义：保留原有换行，只中和 HTML 标签。

    改前正文原样写入 `.md`，导出文件在浏览器/编辑器预览时其中 `<script>` /
    `<img onerror>` 等会被当 HTML 执行。此处只把 `<` 转成 `&lt;`（`\\r\\n`
    维持原样，Markdown 结构不受影响）。
    """
    return (text or "").replace("<", "&lt;")


def _render_md(session_name: str, entries: list, sid: str,
               include_meta: bool, stamp: str) -> str:
    lines = [f"# {_md_escape_heading(session_name)}", "",
             f"> 会话 ID：{sid}",
             f"> 导出时间：{stamp}",
             f"> 消息条数：{len(entries)}",
             "", "---", ""]
    for e in entries:
        prefix = "👤 " if e["kind"] == "user" else ("📋 " if e["kind"] == "summary" else "")
        # 2026-10-13（附带）：标题行与正文分别做最小转义（见上面两个函数）
        lines += [f"## {prefix}{_md_escape_heading(e['name'])}{_meta_suffix(e, include_meta)}",
                  "", _md_escape_body(e["content"]), ""]
    lines += ["---", "", "_由 weidai-roundtable 导出_"]
    return "\n".join(lines)


def _render_docx(session_name: str, entries: list, sid: str,
                 include_meta: bool, stamp: str) -> bytes:
    from docx import Document

    doc = Document()
    # 2026-11-29（MON-5 修复）：标题此前不过 _escape_xml —— 正文过滤了 XML 非法
    # 控制字符（[\x00-\x08\x0b\x0c\x0e-\x1f]）而标题没有。会话名/成员显示名里
    # 带粘贴进来的控制字符时 lxml 会报「not well-formed」，doc.save 直接失败，
    # 导出 500。现标题与正文同口径转义。
    doc.add_heading(_escape_xml(session_name), level=0)
    doc.add_paragraph(f"会话 ID：{sid}")
    doc.add_paragraph(f"导出时间：{stamp} · 消息条数：{len(entries)}")
    for e in entries:
        # 2026-09-26 用户反馈：👤/📋 emoji 在 Word 里乱码（默认字体无字形）——
        # docx 改用纯文本前缀（名称本身已说明身份），md 保留 emoji 无碍
        prefix = "【用户】" if e["kind"] == "user" else ("【总结】" if e["kind"] == "summary" else "【成员】")
        doc.add_heading(_escape_xml(f"{prefix} {e['name']}{_meta_suffix(e, include_meta)}"), level=1)
        doc.add_paragraph(_escape_xml(e["content"]))
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_session(sid: str, fmt: str = "md", include_summary: bool = True,
                   include_meta: bool = False, include_members: bool = True) -> tuple:
    """导出单个会话，返回 (content, media_type, ext, filename_stem)。

    fmt: 'md'（Markdown）| 'docx'（Word）；include_members 控制成员对话是否入档。
    """
    if fmt not in ("md", "docx"):
        raise SessionExportError("BAD_FORMAT", f"不支持的导出格式: {fmt}")

    session_name, entries = _collect(sid, include_summary, include_members)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    stem = _BAD_FILENAME_RE.sub("_", session_name)[:MAX_TITLE_CHARS].strip() or "会话"
    stem = f"{stem}_{time.strftime('%Y%m%d_%H%M%S', time.localtime())}"

    if fmt == "md":
        return (_render_md(session_name, entries, sid, include_meta, stamp),
                "text/markdown; charset=utf-8", "md", stem)
    return (_render_docx(session_name, entries, sid, include_meta, stamp),
            DOCX_MEDIA, "docx", stem)
