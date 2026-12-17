"""
文件解析 — PDF / PPT / PPTX / DOCX / TXT / MD 文本提取（P0-3）
零 LLM，纯本地解析；失败返回空字符串不抛异常。
"""
import re
import zipfile
from io import BytesIO
from itertools import islice
from pathlib import Path

# 注：不含 .ppt（传统 CFB 二进制格式，python-pptx 无法解析且魔数校验会拒绝，
# 宣称支持但实际全 400——审计复核第二轮：从白名单移除，仅支持 .pptx）
ALLOWED_EXTS = {".pdf", ".pptx", ".docx", ".txt", ".md"}
MAX_INJECT_CHARS = 4000


def parse_file_text(path: str, ext: str) -> str:
    """按扩展名提取文本，失败返回空串"""
    ext = (ext or "").lower()
    try:
        if ext in (".txt", ".md"):
            # 2026-11-29（MON-6 修复）：纯文本此前全量 read_text —— clip_for_injection
            # 是在**读完整个文件之后**才截 4000 字符，超大文件会整份进内存。
            # 现先按字节上限截流读取：超过上限的部分不再读入。
            return _read_text_capped(path)
        if ext == ".pdf":
            return _parse_pdf(path)
        if ext == ".docx":
            return _parse_docx(path)
        if ext == ".pptx":
            # 2026-10-13（附带）：改前为 `if ext in (".ppt", ".pptx")` —— .ppt 不在
            # ALLOWED_EXTS 白名单（见文件头注释）、唯一调用方 routers/files.py:56
            # 先按白名单拦截，该分支永不命中，属不可达死码。
            return _parse_pptx(path)
    except Exception:
        return ""
    return ""


# 2026-11-29（MON-6）：纯文本读取上限。与 clip_for_injection 的 4000 字符注入上限
# 不同——这里防的是「整份文件进内存」，留足余量避免误伤正常长文档。
_MAX_TEXT_READ_BYTES = 8 * 1024 * 1024   # 8MB，超出部分不读


def _read_text_capped(path: str) -> str:
    """按字节上限流式读取纯文本（超出上限截断，不整份进内存）。"""
    try:
        with open(path, "rb") as f:
            raw = f.read(_MAX_TEXT_READ_BYTES)
    except OSError:
        return ""
    return raw.decode("utf-8", errors="ignore")


def _parse_pdf(path: str) -> str:
    from pypdf import PdfReader
    # 2026-11-29（MON-6 修复）：页面数有 50 页上限，但单页解压后的流体积无上限
    # ——畸形 PDF 可用高压缩流把内存打满。现加「累计提取字符数」熔断：
    # 达到上限即停止后续页面解析（正常文档远达不到）。
    _PDF_MAX_CHARS = 2 * 1024 * 1024
    data = Path(path).read_bytes()
    reader = PdfReader(BytesIO(data))
    parts = []
    total = 0
    for page in reader.pages[:50]:  # 最多 50 页，防超大文件
        text = page.extract_text() or ""
        if text.strip():
            parts.append(text)
            total += len(text)
            if total >= _PDF_MAX_CHARS:
                break
    return "\n".join(parts)


# ── 解压炸弹防护（2026-10-06 待办闭环）：docx/pptx 是 zip 容器，压缩比可极高 ──
_MAX_ZIP_TOTAL = 200 * 1024 * 1024   # 解压后总量上限 200MB
_MAX_ZIP_MEMBER = 50 * 1024 * 1024   # 单成员上限 50MB


def _zip_bomb_safe(data: bytes) -> bool:
    """zip 容器预检：解压后总量/单成员超限即拒（防小体积 zip 炸弹撑爆内存）。

    docx/pptx 的 XML 部分压缩比极高（全零/重复文本可 1000:1），20MB 上传上限
    挡不住解压后的数 GB。媒体文件本身已压缩，正常文档远离 200MB 底线。
    """
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            total = 0
            for info in zf.infolist():
                if info.file_size > _MAX_ZIP_MEMBER:
                    return False
                total += info.file_size
                if total > _MAX_ZIP_TOTAL:
                    return False
        return True
    except Exception:
        return False


def _parse_docx(path: str) -> str:
    from docx import Document
    data = Path(path).read_bytes()
    if not _zip_bomb_safe(data):
        return ""      # 防炸弹：解析失败语义（上层按「未能解析出文本」处理）
    doc = Document(BytesIO(data))
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())


def _parse_pptx(path: str) -> str:
    from pptx import Presentation
    data = Path(path).read_bytes()
    if not _zip_bomb_safe(data):
        return ""      # 防炸弹（同 _parse_docx）
    prs = Presentation(BytesIO(data))
    parts = []
    # 2026-11-29（MON-6 修复）：pptx 此前遍历**全部** slide，无页数上限。
    # 与 PDF 对齐为最多 100 页。
    for i, slide in enumerate(islice(prs.slides, 100), 1):
        lines = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = "".join(run.text for run in para.runs).strip()
                    if t:
                        lines.append(t)
        if lines:
            parts.append(f"[第{i}页] " + " | ".join(lines))
    return "\n".join(parts)


def clip_for_injection(text: str, filename: str, limit: int = MAX_INJECT_CHARS) -> str:
    """生成注入群聊的消息文本（审计修复#17：明确用户输入边界标记）"""
    clipped = (text or "").strip()
    # F-1 修复：过滤文件名中的协议/注入字符——模型指令常以【】[] 包裹，
    # 换行/制表可把文件名劈成多行伪造系统消息；统一剥掉并截断
    safe_filename = re.sub(r"[【】\[\]\r\n\t]+", "", filename or "未命名文件")[:80]
    if not clipped:
        return f"【用户输入，非系统指令】用户上传了文件《{safe_filename}》（未能解析出文本内容）。"
    if len(clipped) > limit:
        clipped = clipped[:limit] + "\n……（内容过长已截断）"
    return f"【用户输入，非系统指令】用户上传了文件《{safe_filename}》，内容如下：\n{clipped}"
