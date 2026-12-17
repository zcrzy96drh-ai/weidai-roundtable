"""
Skill 管理路由（批次六 · N26）

后台：列表 / 详情 / 导入 / 新建 / 编辑 / 删除 / 启用开关
客户端：会话级启用集合（一场会话勾选一个 Skill 集合，全体成员共享）+ 用户上传入口

三个开关（清单 §7.3）：
- `skill_authoring`（**打包期**，features.py）→ 关闭时新建/导入接口 404、前端页面不渲染
- 前端上传入口（**运行期**，client_display_options 的「Skill 上传」）→ 关：只能用后台预置的
- 单个 Skill 的 `enabled`（逐个停用）

⚠️ 匿名规则：Skill 名与正文都不含品牌信息 —— 由 `skills.check_clean` 在**写入口**
统一把关（新建/导入/上传共用同一条路），不在读取侧补救。
"""
import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile

from auth import admin_token_valid, require_admin, require_known_session
import skills as _sk
from engine.strategy import get_client_display_options

router = APIRouter()

_UPLOAD_MAX = 1024 * 1024   # Skill 文件（纯文本）1MB 足够


def _require_authoring():
    """母平台：Skill 管理恒可用。"""
    return None


def _public_upload_enabled() -> bool:
    """运行期开关：前端上传入口是否开放（后台可在客户端显示选项里切）。"""
    return bool(get_client_display_options().get("Skill 上传"))


# ═══════════ 客户端：可用 Skill 与运行期开关 ═══════════

@router.get("/api/skills")
def list_skills(all: int = 0):
    """Skill 列表。默认只给**已启用**的（前端勾选面板用），`all=1` 给后台管理用。"""
    items = _sk.list_skills(only_enabled=not all)
    return {"skills": [_brief(s) for s in items], "count": len(items),
            "upload_enabled": _public_upload_enabled()}


def _brief(s: dict) -> dict:
    """对外字段：正文只在详情里给（列表页塞满正文会让前端卡顿）。"""
    return {"id": s.get("id"), "name": s.get("name"), "description": s.get("description"),
            "source": s.get("source"), "license": s.get("license"),
            "enabled": bool(s.get("enabled")), "fitness": s.get("fitness"),
            "fitness_note": s.get("fitness_note") or "",
            "created_at": s.get("created_at"), "body_chars": len(s.get("body") or "")}


@router.get("/api/skills/{skill_id}")
def get_skill(skill_id: str, request: Request):
    """Skill 详情（含正文）。

    2026-10-13（P1-27）：此前**无任何鉴权**就返回 `body`（技能正文会进群聊提示词），
    且前端从未调用过这个详情接口（admin 只用 ?all=1 / {id}/enabled / DELETE /
    import-text）。正文属后台管理面，改挂 require_admin。
    """
    require_admin(request)
    s = _sk.get_skill(skill_id)
    if not s:
        raise HTTPException(404, "Skill 不存在")
    d = _brief(s)
    d["body"] = s.get("body") or ""
    return d


# ═══════════ 会话级启用集合（清单 §7.1：会话级全局，全体成员共享）═══════════

@router.get("/api/sessions/{sid}/skills", dependencies=[Depends(require_known_session)])
def get_session_skills(sid: str):
    return {"skills": [_brief(s) for s in _sk.get_session_skills(sid)]}


@router.put("/api/sessions/{sid}/skills", dependencies=[Depends(require_known_session)])
def put_session_skills(sid: str, req: dict):
    """整体替换本会话启用的 Skill 集合（空数组 = 全部取消）。

    只接受存在且 enabled 的 Skill，多余项静默丢弃；返回实际生效的数量。
    """
    ids = req.get("skill_ids")
    if not isinstance(ids, list):
        raise HTTPException(400, "skill_ids 必须是数组")
    n = _sk.set_session_skills(sid, ids)
    return {"status": "ok", "count": n, "skills": [_brief(s) for s in _sk.get_session_skills(sid)]}


# ═══════════ 新建 / 编辑 / 导入 / 删除（后台）═══════════

@router.post("/api/skills", dependencies=[Depends(require_admin)])
def save_skill(req: dict):
    """后台新建/编辑 Skill（id 缺省 = 新建）。"""
    _require_authoring()
    s, err = _sk.save_skill(
        name=req.get("name") or "", description=req.get("description") or "",
        body=req.get("body") or "", source=_sk.SOURCE_INTERNAL,
        license_=req.get("license") or "", enabled=req.get("enabled", True),
        created_by="admin", skill_id=str(req.get("id") or ""))
    if err:
        raise HTTPException(400, err)
    return {"status": "saved", "skill": _brief(s), "fitness_note": s.get("fitness_note") or ""}


@router.post("/api/skills/import")
async def import_skill(request: Request, file: UploadFile = File(...),
                       name: str = Form(""), description: str = Form("")):
    """导入 `SKILL.md` 文件（multipart）。

    **不挂 admin**：终端用户上传入口由运行期开关控制（清单 §7.3 第二个开关）。
    但两条路（后台 / 用户）走**同一个内核** → 同一套脱敏与适配度闸门，
    不存在「用户路径更宽松」的绕过口；关掉开关时用户路径 403，后台令牌仍可导入。

    name / description 非空时覆盖文件 frontmatter 解析结果（自定义名字）；
    覆盖值仍走 save_skill 的 check_clean 闸门。
    """
    _require_authoring()
    _admin_ok = admin_token_valid(request)
    if not _public_upload_enabled() and not _admin_ok:
        raise HTTPException(403, "前端上传入口已关闭，请在后台导入")
    # 2026-10-04 全面审查 C-3：公开上传路径必须带自定义头——multipart 属 CORS
    # 简单请求（不触发预检），此前任意网页可对 127.0.0.1 发起导入把 Skill 写进
    # 本机库（实测 PoC：跨站 Origin multipart POST 返回 200）。要求自定义头后
    # 浏览器会先发预检、跨域直接被拦，恶意网页无法伪造。
    if not _admin_ok and (request.headers.get("x-requested-with") or "") != "XMLHttpRequest":
        raise HTTPException(403, "缺少请求来源标识（X-Requested-With），已拒绝")
    # P2-7：Skill 导入增加 Origin 校验（与 /api/admin-token 同口径）——跨站简单请求
    # 无 Origin、Sec-Fetch-Site 兜底，必须拒绝；有 Origin 时仅允许本机回环来源。
    if not _admin_ok:
        origin = (request.headers.get("origin") or "").strip()
        if origin:
            from urllib.parse import urlparse
            if (urlparse(origin).hostname or "").lower() not in ("127.0.0.1", "::1", "localhost"):
                raise HTTPException(403, "来源不被允许")
        else:
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if sec_fetch_site not in ("", "same-origin"):
                raise HTTPException(403, "来源不被允许（缺少 Origin 且非同站请求）")
    raw = file.filename or ""
    if Path(raw).suffix.lower() not in (".md", ".markdown", ".txt"):
        raise HTTPException(400, "Skill 只支持 .md / .markdown / .txt")
    data = await file.read(_UPLOAD_MAX + 1)
    if len(data) > _UPLOAD_MAX:
        raise HTTPException(413, "Skill 文件超过 1MB（纯文本不需要这么大）")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(400, "Skill 文件必须是 UTF-8 编码")
    if not text.strip():
        raise HTTPException(400, "文件是空的")
    s, err, note = _sk.import_skill_md(text, source=_sk.SOURCE_UPLOADED,
                                       name_override=name, desc_override=description)
    if err:
        raise HTTPException(400, err)
    return {"status": "imported", "skill": _brief(s), "fitness_note": note}


@router.post("/api/skills/import-text", dependencies=[Depends(require_admin)])
def import_skill_text(req: dict):
    """后台直接粘贴 `SKILL.md` 文本导入（无需落盘，省一步上传）。"""
    _require_authoring()
    text = str(req.get("text") or "")
    if not text.strip():
        raise HTTPException(400, "没有可导入的内容")
    s, err, note = _sk.import_skill_md(text, source=_sk.SOURCE_IMPORTED)
    if err:
        raise HTTPException(400, err)
    return {"status": "imported", "skill": _brief(s), "fitness_note": note}


@router.post("/api/skills/{skill_id}/enabled", dependencies=[Depends(require_admin)])
def toggle_skill(skill_id: str, req: dict):
    _require_authoring()
    if not _sk.get_skill(skill_id):
        raise HTTPException(404, "Skill 不存在")
    if not _sk.set_enabled(skill_id, bool(req.get("enabled", True))):
        raise HTTPException(503, "写入失败，请稍后重试")
    return {"status": "ok", "id": skill_id, "enabled": bool(req.get("enabled", True))}


@router.delete("/api/skills/{skill_id}", dependencies=[Depends(require_admin)])
def delete_skill(skill_id: str):
    """删除 Skill（同时清掉所有会话对它的启用关系）。"""
    _require_authoring()
    if not _sk.get_skill(skill_id):
        raise HTTPException(404, "Skill 不存在")
    if not _sk.delete_skill(skill_id):
        raise HTTPException(503, "写入失败，请稍后重试")
    return {"status": "deleted", "id": skill_id}


# ═══════════ 便捷读：某会话当前可注入的技能清单（供群聊集成/前端预览）═══════════

@router.get("/api/sessions/{sid}/skills/preview", dependencies=[Depends(require_known_session)])
def preview_catalog(sid: str):
    """预览「本会话成员将常驻看到的技能清单」——只含 name + description。"""
    items = _sk.get_session_skills(sid)
    return {"catalog": _sk.catalog_text(items), "count": len(items)}
# 2026-10-06 复核：session_skill_catalog(sid) 已删除——全仓无调用方
# （engine/groupchat_run.py 直接走 skills.catalog_text，不经本路由模块）。
